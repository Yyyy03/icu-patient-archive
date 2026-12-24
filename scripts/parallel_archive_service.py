"""Continuous archive service. A single dispatcher owns the publication ledger."""
import datetime as dt
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import run_deepseek_reviews as worker

job = worker.p.settings
out = worker.OUT / "parallel"
request = out / "daily.json"


def cutoff(now):
    return now.date() - dt.timedelta(days=1 if now.hour >= 8 else 2)


def daily_signal(now):
    worker.write(request, dict(through=str(cutoff(now)), requested_at=now.isoformat()))


def plan(end):
    c = job.db.connect_database()
    try:
        current, history, groups, stats = job.planned_work(c, job.DAILY_START, end, True)
        archived = job.archive_dates(c)
        with c.cursor() as cur:
            cur.execute("SELECT DISTINCT patient_id FROM patient_info WHERE date >= %s AND date < %s",
                        (end-dt.timedelta(days=6),end+dt.timedelta(days=1)))
            recent = {row["patient_id"] for row in cur.fetchall()}
        return groups, recent, archived, stats
    finally:
        c.close()


def partition(groups, recent, archived, held, busy, rotation):
    queues = {"daily": [], "history": [], "first": []}
    for pid, days in groups.items():
        ref = job.sync.patient_log_reference(pid)
        if ref in held or ref in busy or not days:
            continue
        lane = "daily" if pid in recent else ("history" if pid in archived else "first")
        day = min(days)
        queues[lane].append((rotation.get(ref,0), day in archived.get(pid,()),
                             len(days), -day.toordinal(), ref, pid, day))
    return {name:sorted(rows,reverse=True) for name,rows in queues.items()}


def packet_for(pid, ref, day, cfg, ledger):
    root = worker.ROOT / 'output/gpt_review_queue'
    for path in sorted(root.glob(ref+'_*.json'), key=lambda f:f.stat().st_mtime, reverse=True):
        try:
            packet = json.loads(path.read_text('utf8'))
        except (ValueError,FileNotFoundError):
            continue
        if not isinstance(packet,dict):
            continue
        ctx = packet.get('publication_context',{})
        if (packet.get('patient_ref')!=ref or packet.get('status')!='pending_current_chatgpt'
                or ctx.get('kind') not in ('bootstrap','daily') or ctx.get('target_date')!=str(day)
                or ctx.get('review_scope')!=worker.p.gate.INCREMENTAL_SCOPE
                or packet.get('version')!=worker.p.gate.VERSION):
            continue
        if ctx['kind']=='daily' and (ctx.get('source_contract')!=job.sync.DAILY_SOURCE_CONTRACT or
                ctx.get('generation_configuration_sha256')!=cfg['generator_settings_sha256']):
            continue
        c = job.db.connect_database()
        try:
            if not worker.fresh(c,packet,pid):
                continue
        finally:
            c.close()
        key=worker.p.gate.source_hash(packet)
        return (None,path,packet,key)
    return None


def process(pid,ref,day,model,cfg,generator,ledger):
    item=packet_for(pid,ref,day,cfg,ledger)
    if not item:
        _,failed=job.run_patient(pid,[day],generator,out/'generation.jsonl')
        if failed:
            return dict(status='generation_failed')
        item=packet_for(pid,ref,day,cfg,ledger)
    if not item:
        return dict(status='replan')
    last = ledger.get(item[3])
    # A fixed snapshot above the input budget cannot be retried unchanged.
    if (last and last.get('size_block') == review_budget()
            and last.get('error_type') == 'ReviewRejected'):
        return dict(status='oversize_deferred')
    if not worker.policy.eligible(last,worker.policy.now(),3):
        return dict(status='deferred')
    if item[2]['publication_context']['kind']!='bootstrap':
        model=cfg['model']
    event = worker.review_slot(item,{ref:pid},cfg,model)
    if event.get('reason','').startswith(('完整审核请求含引用定位信息超限','完整审核证据超限')):
        event['size_block'] = review_budget()
    return event


def review_budget():
    return 'compact-v1:' + os.environ.get('PATIENT_ARCHIVE_REVIEW_MAX_INPUT_CHARS','180000')


def serve():
    cfg=worker.p.gate.review_config()
    if cfg.get('backend')!='deepseek_api':
        raise RuntimeError('Independent review is required')
    generator=job.sync.load_model_config()
    cfg['generator_settings_sha256']=job.sync.daily_generation_configuration(generator)
    c=job.db.connect_database()
    try:
        worker.p.gate.install_database_guard(c)
    finally:
        c.close()
    ledger_path=worker.OUT/'attempts.json'
    ledger=json.loads(ledger_path.read_text('utf8')) if ledger_path.exists() else {}
    rotation_path=out/'rotation.json'
    rotation=json.loads(rotation_path.read_text('utf8')) if rotation_path.exists() else {}
    active={}
    counts={}
    slots=[('daily',cfg['model'])]*6+[('history',cfg['model'])]*4
    if os.getenv('PATIENT_ARCHIVE_MULTI_BOOTSTRAP')=='1' and cfg['base_url'].rstrip('/')=='https://openapi.seu.edu.cn/v1':
        slots += [('first','glm5.3-flash')]*6+[('first','qwen4-35b-a3b')]*1
    else:
        slots += [('first',cfg['model'])]*2
    next_plan=0
    end=None
    signal=None
    fatal=False
    started=worker.policy.now().isoformat()
    queues={lane:[] for lane,_ in slots}
    stats={}
    planning=None
    since_scan=set()
    cooldown={}
    with ThreadPoolExecutor(max_workers=len(slots)+1) as pool:
        while True:
            now=worker.policy.now().astimezone(worker.policy.TZ)
            stamp=request.stat().st_mtime_ns if request.exists() else 0
            if planning is not None and planning.done():
                try:
                    groups,recent,archived,stats=planning.result()
                except Exception as exc:
                    worker.write(out/'planning_error.json',dict(at=str(now),error=type(exc).__name__))
                    next_plan=time.monotonic()+60
                else:
                    end=proposed
                    held=worker.source_holds(ledger)|worker.readback_holds(ledger)
                    queues=partition(groups,recent,archived,held,set(active)|since_scan,rotation)
                    next_plan=time.monotonic()+600
                    worker.write(rotation_path,rotation)
                planning=None
            if not fatal and planning is None and (time.monotonic()>=next_plan or stamp!=signal
                    or (end is not None and end!=cutoff(now) and proposed!=cutoff(now))):
                proposed=cutoff(now)
                signal=stamp
                since_scan=set(active)
                planning=pool.submit(plan,proposed)
            for ref,(future,slot) in list(active.items()):
                if not future.done():
                    continue
                try:
                    event=future.result()
                except Exception as exc:
                    event=dict(status='error',error_type=type(exc).__name__)
                event.update(patient_ref=ref,lane=slot[0],at=str(now))
                if event.get('packet_sha256'):
                    worker.save_review_event(ledger,event['packet_sha256'],event,60)
                job.audit(out/('events_'+str(now.date())+'.jsonl'),{k:event[k] for k in
                    ('patient_ref','lane','at','status','reviewer_model','error_type','packet_sha256') if k in event})
                lane_counts=counts.setdefault(slot[0],{})
                status=event['status']
                lane_counts[status]=lane_counts.get(status,0)+1
                fatal |= bool(event.get('fatal_configuration'))
                if event.get('error_type')=='RateLimitError':
                    cooldown[slot[1]]=time.monotonic()+60
                del active[ref]
                slots.append(slot)
            if fatal and not active:
                raise RuntimeError('Review configuration failed')
            if (out/'drain.flag').exists():
                if not active:
                    return
                time.sleep(1)
                continue
            for slot in list(slots):
                lane,model=slot
                if fatal or not queues[lane] or cooldown.get(model,0)>time.monotonic():
                    continue
                *_,ref,pid,day=queues[lane].pop()
                if ref in active:
                    continue
                if planning is not None:
                    since_scan.add(ref)
                rotation[ref]=time.time()
                active[ref]=(pool.submit(process,pid,ref,day,model,cfg,generator,ledger),slot)
                slots.remove(slot)
            worker.write(out/'latest.json',dict(started=started,heartbeat=str(now),through=str(end),planning=planning is not None,
                active={name:sum(s[0]==name for f,s in active.values()) for name in queues},
                queued={k:len(v) for k,v in queues.items()},counts=counts,corrections=stats))
            time.sleep(1)


def main():
    job.configure()
    out.mkdir(parents=True,exist_ok=True)
    if '--daily-signal' in sys.argv:
        daily_signal(worker.policy.now().astimezone(worker.policy.TZ))
        return
    while True:
        try:
            with worker.job_lock(),job.acquire_lock():
                serve()
                if (out/'drain.flag').exists():
                    return
        except Exception as exc:
            worker.write(out/'service_error.json',dict(at=str(worker.policy.now()),error=type(exc).__name__))
            time.sleep(60)


if __name__=='__main__':
    main()

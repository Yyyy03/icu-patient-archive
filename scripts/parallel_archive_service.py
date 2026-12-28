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


def recent_cohort(groups, latest, end):
    start = end - dt.timedelta(days=29)
    return {pid: sorted(set(day for day in days if day <= end))
            for pid, days in groups.items() if pid in latest and start <= latest[pid] <= end}


def plan(end):
    c = job.db.connect_database()
    try:
        current, history, groups, stats = job.planned_work(c, job.DAILY_START, end, True)
        archived = job.archive_dates(c)
        with c.cursor() as cur:
            cur.execute("SELECT patient_id, MAX(DATE(date)) AS latest FROM patient_info "
                        "WHERE date < %s GROUP BY patient_id", (end+dt.timedelta(days=1),))
            latest = {row["patient_id"]:row["latest"] for row in cur.fetchall()}
            recent = {pid for pid,day in latest.items() if day >= end-dt.timedelta(days=6)}
        groups = recent_cohort(groups, latest, end)
        stats = dict(stats, cohort_patients=sum(d >= end-dt.timedelta(days=29) for d in latest.values()),
                     cohort_pending=len(groups), cohort_work_days=sum(map(len, groups.values())))
        return groups, recent.intersection(archived), archived, stats, latest
    finally:
        c.close()


def partition(groups, recent, archived, held, busy, rotation, latest=None):
    queues = {"daily": [], "history": [], "first": []}
    for pid, days in groups.items():
        ref = job.sync.patient_log_reference(pid)
        if ref in held or ref in busy or not days:
            continue
        lane = "daily" if pid in recent else ("history" if pid in archived else "first")
        day = min(days)
        # Newest source day determines chart priority, never reverse clinical chronology.
        newest = (latest or {}).get(pid) or max(days)
        queues[lane].append((-newest.toordinal(),rotation.get(ref,0), day in archived.get(pid,()),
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
                ctx.get('generation_configuration_sha256') not in cfg['reusable_generation_hashes']):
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


def defer_reason(last, now):
    if worker.policy.source_blocked(last):
        return 'source_hold'
    if last.get('status') in ('published_verified','readback_failed'):
        return 'publication_guard'
    if worker.policy.attempts_today(last, now) >= attempt_limit(last):
        return 'daily_limit'
    return 'retry_timer'


def pause_seconds(event, now, failures):
    # Short cache only. Revalidate the packet and source after expiry.
    if event['status']=='generation_failed':
        return min(3600, 600 * 2**min(3, failures-1))
    if event['status']=='oversize_deferred' or event.get('defer_reason')=='daily_limit':
        local=now.astimezone(worker.policy.TZ)
        midnight=local.replace(hour=0,minute=0,second=0,microsecond=0)+dt.timedelta(days=1)
        return min(3600, (midnight-local).total_seconds())
    return 0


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
    if not worker.policy.eligible(last,worker.policy.now(),attempt_limit(last)):
        return dict(status='deferred',defer_reason=defer_reason(last,worker.policy.now()))
    if item[2]['publication_context']['kind']!='bootstrap':
        model=cfg['model']
    # Preserve the full first review. Bound repeats on the same rejected snapshot.
    repeat = bool(last and last.get('error_type')=='ReviewRejected'
                  and worker.policy.attempts_today(last,worker.policy.now()))
    token=worker.p.gate.repeat_review.set(repeat)
    try:
        event = worker.review_slot(item,{ref:pid},cfg,model)
    finally:
        worker.p.gate.repeat_review.reset(token)
    if event.get('reason','').startswith(('完整审核请求含引用定位信息超限','完整审核证据超限')):
        event['size_block'] = review_budget()
    return event


def review_budget():
    return 'incremental-v4:' + str(worker.p.gate.review_char_limit())


def attempt_limit(last):
    # Only failed gateway calls can get two additional attempts. All holds still apply.
    if last and last.get('stage')=='model_review' and last.get('error_type')=='InternalServerError':
        return 5
    return 3


def enqueue_followup(queues, work, end, status, rotation=None):
    pid, ref, newest, remaining, was_new = work
    if status != 'published_verified' or not remaining or not end:
        return
    if not end - dt.timedelta(days=29) <= newest <= end:
        return
    # A first import still needs the daily model pass before the next day.
    tail = remaining if was_new else remaining[1:]
    if not tail:
        return
    lane = 'daily' if newest >= end-dt.timedelta(days=6) else 'history'
    # Preserve the in-progress chart's tie-break across a queue refresh.
    # The next dispatch consumes this marker by recording the dispatch time.
    if rotation is not None:
        rotation[ref]=-1
    queues[lane].append((-newest.toordinal(), -1, False, len(tail),
                         -tail[0].toordinal(), ref, pid, tail[0]))
    queues[lane].sort(reverse=True)
    return tail


def choose_lane(preferred, queues):
    # Keep bootstrap-only reviewers isolated from daily clinical reviews.
    # Both daily and historical slots use the same reviewer. Compare the
    # newest eligible head before falling back to the preferred lane.
    if preferred != 'first' and queues['daily'] and queues['history']:
        return min((preferred, 'history' if preferred=='daily' else 'daily'),
                   key=lambda lane: queues[lane][-1][0])
    if queues[preferred]:
        return preferred
    if preferred != 'first':
        other = 'history' if preferred == 'daily' else 'daily'
        if queues[other]:
            return other
    return None


def dispatch_lane(preferred,queues,assigned):
    if (preferred!='first' and queues['history']
            and not any(lane=='history' for lane,_ in assigned.values())):
        return 'history'
    return choose_lane(preferred,queues)


def adjust_limit(limit, ceiling, error, status, now, last_change):
    if error=='SlowGateway' and now-last_change>=120:
        return max(4,limit-2),now
    if error in ('InternalServerError','APITimeoutError') and now-last_change >= 120 and limit>6:
        return max(6,limit-2),now
    if error == 'RateLimitError' and now-last_change >= 30:
        return max(4, limit-3), now
    if status == 'published_verified' and now-last_change >= 120 and limit < ceiling:
        return min(ceiling,max(6,limit+1)), now
    return limit, last_change


def initial_limit(ledger, now, ceiling):
    """Avoid a full burst immediately after a gateway outage."""
    recent=[]
    for entry in ledger.values():
        if entry.get('lane') not in ('daily','history'):
            continue
        try:
            stamp=dt.datetime.fromisoformat(entry['last_attempt_at'])
            if 0 <= (now-stamp).total_seconds() <= 3600:
                recent.append((stamp,entry.get('error_type')))
        except (KeyError,TypeError,ValueError):
            continue
    sample=sorted(recent,key=lambda pair:pair[0],reverse=True)[:16]
    errors=sum(err in ('InternalServerError','APITimeoutError','RateLimitError') for _,err in sample)
    return min(ceiling,6 if errors>=4 and errors*2>=len(sample) else 8)


def serve():
    cfg=worker.p.gate.review_config()
    if cfg.get('backend')!='deepseek_api':
        raise RuntimeError('Independent review is required')
    generator=job.sync.load_model_config()
    cfg['reusable_generation_hashes']=job.sync.reusable_generation_hashes(generator)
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
    ceiling=max(4,min(8,int(os.getenv('PATIENT_ARCHIVE_DAY_SLOTS','16'))))
    limit=initial_limit(ledger,worker.policy.now(),ceiling)
    last_change=time.monotonic()-120
    slots=[('daily' if i%2==0 else 'history',cfg['model']) for i in range(ceiling)]
    assigned={}
    working={}
    tails={}
    if os.getenv('PATIENT_ARCHIVE_MULTI_BOOTSTRAP')=='1' and cfg['base_url'].rstrip('/')=='https://openapi.seu.edu.cn/v1':
        slots += [('first','glm5.3-flash')]*6+[('first','qwen4-35b-a3b')]*1
    else:
        slots += [('first',cfg['model'])]*2
    review_models=sorted({model for _,model in slots})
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
    next_dispatch={}
    paused={}
    failures={}
    with ThreadPoolExecutor(max_workers=len(slots)+1) as pool:
        while True:
            now=worker.policy.now().astimezone(worker.policy.TZ)
            stamp=request.stat().st_mtime_ns if request.exists() else 0
            if planning is not None and planning.done():
                try:
                    groups,recent,archived,stats,latest=planning.result()
                except Exception as exc:
                    worker.write(out/'planning_error.json',dict(at=str(now),error=type(exc).__name__))
                    next_plan=time.monotonic()+60
                else:
                    end=proposed
                    held=worker.source_holds(ledger)|worker.readback_holds(ledger)
                    # A verified continuation queued during this scan must not be
                    # discarded when the older planning snapshot replaces queues.
                    continuations = [row for queue in queues.values() for row in queue
                                     if row[1] == -1 and row[-2] in groups
                                     and row[-3] not in active and row[-3] not in held]
                    old_tails=tails
                    tails=dict(groups)
                    paused={key:until for key,until in paused.items() if until>time.monotonic()}
                    waiting={job.sync.patient_log_reference(pid) for pid,days in groups.items()
                             if days and (job.sync.patient_log_reference(pid),days[0]) in paused}
                    queues=partition(groups,recent,archived,held,set(active)|since_scan|waiting,rotation,latest)
                    for row in continuations:
                        pid=row[-2]
                        if row[-3] not in since_scan:
                            continue
                        tails[pid]=old_tails[pid]
                        archived.setdefault(pid,set())
                        lane='daily' if pid in recent else 'history'
                        queues[lane].append((-latest[pid].toordinal(),*row[1:]))
                    for queue in queues.values():
                        queue.sort(reverse=True)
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
                lane,started_at=assigned.pop(ref)
                event.update(patient_ref=ref,lane=lane,at=str(now),elapsed_s=round(time.monotonic()-started_at,1))
                if event.get('packet_sha256'):
                    backoff=300 if event.get('error_type')=='InternalServerError' else 60
                    worker.save_review_event(ledger,event['packet_sha256'],event,max(backoff,event.get('retry_after_s',0)))
                job.audit(out/('events_'+str(now.date())+'.jsonl'),{k:event[k] for k in
                    ('patient_ref','lane','at','elapsed_s','status','defer_reason','http_status','retry_after_s','gateway_elapsed_s','reviewer_model','error_type','packet_sha256') if k in event})
                lane_counts=counts.setdefault(lane,{})
                status=event['status']
                lane_counts[status]=lane_counts.get(status,0)+1
                fatal |= bool(event.get('fatal_configuration'))
                if lane != 'first':
                    error=event.get('error_type')
                    if event.get('http_status')==502 and event.get('gateway_elapsed_s',0)>=240:
                        error='SlowGateway'
                    limit,last_change=adjust_limit(limit,ceiling,error,status,time.monotonic(),last_change)
                if event.get('error_type')=='RateLimitError' or event.get('retry_after_s'):
                    until=time.monotonic()+max(60,event.get('retry_after_s',0))
                    cooldown[slot[1]]=max(cooldown.get(slot[1],0),until)
                work=working.pop(ref)
                key=(ref,work[3][0])
                if status=='generation_failed':
                    failures[key]=failures.get(key,0)+1
                else:
                    failures.pop(key,None)
                delay=pause_seconds(event,now,failures.get(key,1))
                if delay:
                    paused[key]=time.monotonic()+delay
                tail=enqueue_followup(queues,work,end,status,rotation)
                if tail:
                    tails[work[0]]=tail
                    archived.setdefault(work[0],set()).add(work[3][0])
                del active[ref]
                slots.append(slot)
            if fatal and not active:
                raise RuntimeError('Review configuration failed')
            if (out/'drain.flag').exists():
                if not active:
                    worker.write(rotation_path,rotation)
                    return
                worker.write(out/'latest.json',dict(started=started,heartbeat=str(now),through=str(end),
                    draining=True,active={name:sum(v[0]==name for v in assigned.values()) for name in queues},
                    queued={k:len(v) for k,v in queues.items()},counts=counts))
                time.sleep(1)
                continue
            # Alternate reserved slots so recovery from throttling cannot starve either queue.
            slots.sort(key=lambda slot: (sum(v[0]==slot[0] for v in assigned.values()) /
                ((ceiling+1)//2 if slot[0]=='daily' else ceiling//2)) if slot[0]!='first' else 0)
            for slot in list(slots):
                preferred,model=slot
                lane=dispatch_lane(preferred,queues,assigned)
                if lane != 'first' and sum(v[0]!='first' for v in assigned.values())>=limit:
                    continue
                if fatal or not lane or max(cooldown.get(model,0),next_dispatch.get(model,0))>time.monotonic():
                    continue
                *_,ref,pid,day=queues[lane].pop()
                if ref in active:
                    continue
                if planning is not None:
                    since_scan.add(ref)
                if end != cutoff(now):
                    break
                working[ref]=(pid,ref,latest[pid],tails[pid],pid not in archived)
                assigned[ref]=(lane,time.monotonic())
                next_dispatch[model]=time.monotonic()+1.5
                rotation[ref]=time.time()
                active[ref]=(pool.submit(process,pid,ref,day,model,cfg,generator,ledger),slot)
                slots.remove(slot)
            worker.write(out/'latest.json',dict(started=started,heartbeat=str(now),through=str(end),planning=planning is not None,paused=len(paused),
                review_models=review_models,output_tokens=dict(daily=generator.daily_max_tokens,
                    chapter=generator.summary_max_tokens,review=worker.p.gate.review_request_parameters(cfg)['max_tokens']),
                review_chars=worker.p.gate.review_char_limit(),day_limit=limit,day_ceiling=ceiling,priority='recent_30d_full_chart',
                cohort_start=str(end-dt.timedelta(days=29)) if end else None,
                next_source={k:str(dt.date.fromordinal(-v[-1][0])) if v else None for k,v in queues.items()},
                active={name:sum(s[0]==name for s in assigned.values()) for name in queues},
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

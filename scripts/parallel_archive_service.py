"""Continuous archive service. A single dispatcher owns the publication ledger."""
import datetime as dt
import json
import os
import sys
import time
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import run_deepseek_reviews as worker

job = worker.p.settings
out = worker.OUT / "parallel"
request = out / "daily.json"


def cutoff(now):
    return now.date() - dt.timedelta(days=1 if now.hour >= 8 else 2)


def daily_signal(now):
    signal=dict(through=str(cutoff(now)), requested_at=now.isoformat())
    worker.write(request,signal)
    job.audit(out/'daily_signals.jsonl',signal)


def recent_cohort(groups, latest, end):
    start = end - dt.timedelta(days=29)
    return {pid: sorted(set(day for day in days if day <= end))
            for pid, days in groups.items() if pid in latest and start <= latest[pid] <= end}


def plan(end):
    c = job.db.connect_database()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT patient_id, MAX(DATE(date)) AS latest FROM patient_info "
                        "WHERE date >= %s AND date < %s AND TRIM(patient_id)<>'' GROUP BY patient_id",
                        (end-dt.timedelta(days=29),end+dt.timedelta(days=1)))
            latest = {row["patient_id"]:row["latest"] for row in cur.fetchall()}
            recent = {pid for pid,day in latest.items() if day >= end-dt.timedelta(days=6)}
        _, _, groups, stats = job.planned_work(c, job.DAILY_START, end, True, patient_scope=set(latest))
        archived = job.archive_dates(c)
        groups = recent_cohort(groups, latest, end)
        stats = dict(stats, cohort_patients=sum(d >= end-dt.timedelta(days=29) for d in latest.values()),
                     cohort_pending=len(groups), cohort_work_days=sum(map(len, groups.values())))
        return groups, recent.intersection(archived), archived, stats, latest
    finally:
        c.close()


def chart_row(pid, ref, newest, days, last, existing):
    # A started chart owns its place through verified days and plan refreshes.
    # Among new choices, latest source date wins, then fewest remaining days.
    day=min(days)
    return (0 if last==-1 else 1, -newest.toordinal(), len(days),
            last, day in existing, -day.toordinal(), ref, pid, day)


def partition(groups, recent, archived, held, busy, rotation, latest=None):
    queues = {"daily": [], "history": [], "first": []}
    for pid, days in groups.items():
        ref = job.sync.patient_log_reference(pid)
        if ref in held or ref in busy or not days:
            continue
        lane = "daily" if pid in recent else ("history" if pid in archived else "first")
        newest = (latest or {}).get(pid) or max(days)
        queues[lane].append(chart_row(pid,ref,newest,days,rotation.get(ref,0),archived.get(pid,())))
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
        if ctx['kind']=='daily' and job.sync.display_daily(ctx.get('daily_draft',{}))!=ctx.get('daily_draft',{}):
            continue
        if ctx['kind']=='daily' and 'generator_hashes' in cfg and (
                ctx['generation_configuration_sha256'] not in
                cfg['generator_hashes'].get(ctx.get('daily_generator_model'),())):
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


def generator_pool(cfg, primary):
    gate=worker.p.gate
    pool=[primary]
    if (os.getenv('PATIENT_ARCHIVE_MULTI_BOOTSTRAP')=='1'
            and cfg['model']==primary.model==gate.SEU_PRIMARY
            and cfg['base_url'].rstrip('/')==primary.base_url.rstrip('/')==gate.SEU_ENDPOINT):
        pool.extend(replace(primary,model=name,reasoning_effort='low' if 'qwen' in name else 'none')
                    for name in gate.BOOTSTRAP_MODELS)
    return pool


def official_pool(generators):
    """An opt-in Windows user secret enables a separate historical worker pool."""
    secret=Path.home()/'.icu-word-sync'/'official-backfill.dpapi'
    if len(generators)<2 or not secret.is_file():
        return [],'disabled'
    try:
        import win32crypt
        key=win32crypt.CryptUnprotectData(secret.read_bytes(),None,None,None,1)[1].decode('ascii').strip()
        if not key:
            raise ValueError()
    except Exception:
        return [],'secret_unavailable'
    return [replace(generators[0],base_url=worker.p.gate.OFFICIAL_ENDPOINT,
                    api_key=key,model='deepseek-flash',reasoning_effort='none')],'ready'


def official_gap(queues,end,archived):
    # A same-day update waiting for the school gateway cannot block older gaps.
    options=[]
    for lane in ('daily','history'):
        queue=queues[lane]
        for index in range(len(queue)-1,-1,-1):
            row=queue[index]
            pid,day=row[-2:]
            if pid in archived and day<end and day not in archived[pid]:
                options.append((row,lane,index))
                break
    return min(options)[1:] if options else (None,None)


def route(pool, turn, end, day, is_update, cooldown, now, previous_failure=None):
    """The lane describes patient recency. Only an older absent day is backfill."""
    primary=pool[0]
    if day>=end or is_update or len(pool)==1:
        return primary,primary.model
    order=[pool[(turn+i)%len(pool)] for i in range(len(pool))]
    # A retry may use another generator, never a different model for a
    # previously revised draft or the fixed daily update.
    if previous_failure:
        order.sort(key=lambda g:g.model==previous_failure)
    for generator in order:
        reviewer=(primary.model if generator.model==worker.p.gate.BACKFILL_REVIEWER
                  else worker.p.gate.BACKFILL_REVIEWER)
        if max(cooldown.get(generator.model,0),cooldown.get(reviewer,0))<=now:
            return generator,reviewer
    # A temporary outage must not stall every other model.
    if cooldown.get(primary.model,0)<=now:
        return primary,primary.model
    return None,None


def process(pid,ref,day,model,cfg,generator,ledger):
    item=packet_for(pid,ref,day,cfg,ledger)
    reused=bool(item)
    if not item:
        diagnostics=dict(generator_model=generator.model,stage='generation')
        _,failed=job.run_patient(pid,[day],generator,out/'generation.jsonl',
                                 diagnostics=diagnostics,single_model=bool(cfg.get('backfill_cutoff')))
        if failed:
            return dict(status='generation_failed',**diagnostics)
        item=packet_for(pid,ref,day,cfg,ledger)
    if not item:
        return dict(status='replan')
    last = ledger.get(item[3])
    if not worker.policy.eligible(last,worker.policy.now(),attempt_limit(last)):
        return dict(status='deferred',defer_reason=defer_reason(last,worker.policy.now()),
                    previous_error=(last or {}).get('error_type'))
    context=item[2]['publication_context']
    # Keep the reviewer for a clinical revision. A failed transport may
    # switch providers, but cannot reuse a different provider's edits.
    if (not cfg.get('official_reviewer') and cfg.get('backfill_cutoff') and last and last.get('error_type')=='ReviewRejected'
            and last.get('reviewer_model') in (cfg['model'],worker.p.gate.BACKFILL_REVIEWER)):
        model=last['reviewer_model']
    if context['kind']!='bootstrap' and not worker.p.gate.permitted_backfill_review(
            context,model,cfg.get('backfill_cutoff')):
        model=cfg['model']
    if model in cfg.get('cooling_models',()):
        return dict(status='deferred',defer_reason='reviewer_cooldown')
    # Only the same packet within the existing daily attempt budget qualifies.
    # A slow 502 can be a gateway timeout even if no response body was captured.
    repeat=bool(last and worker.policy.attempts_today(last,worker.policy.now())
                and (last.get('error_type')=='ReviewRejected' or
                     (context['kind']=='daily' and last.get('stage')=='model_review'
                      and last.get('http_status')==502 and pressure_signal(last)=='SlowGateway')))
    # A different, lossless wire layout can fit where v1 did not. Never
    # keep submitting the same oversize snapshot under the same budget.
    layout=worker.p.gate.daily_layout(model,retry=repeat) if context['kind']=='daily' else None
    budget=review_budget(layout)
    if last and last.get('size_block')==budget and last.get('error_type')=='ReviewRejected':
        return dict(status='oversize_deferred')
    token=worker.p.gate.repeat_review.set(repeat)
    try:
        event = worker.review_slot(item,{ref:pid},cfg,model)
    finally:
        worker.p.gate.repeat_review.reset(token)
    event.update(generator_model=context.get('daily_generator_model'),reused_draft=reused,
                 requested_review_layout=layout or 'default')
    if event.get('reason','').startswith(('完整审核请求含引用定位信息超限','完整审核证据超限')):
        event['size_block'] = budget
    return event


def review_budget(layout=None):
    return (layout or 'incremental-v4')+':'+str(worker.p.gate.review_char_limit())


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
    # Persist until this chart finishes or the current day is blocked.
    if rotation is not None:
        rotation[ref]=-1
    queues[lane].append(chart_row(pid,ref,newest,tail,-1,()))
    queues[lane].sort(reverse=True)
    return tail


def choose_lane(preferred, queues):
    # Only bootstrap slots can process a first admission. Every other slot
    # takes the newest eligible chart irrespective of the lane it last served.
    lanes=('first',) if preferred=='first' else ('daily','history')
    return min((lane for lane in lanes if queues[lane]),
               key=lambda lane:queues[lane][-1], default=None)


def dispatch_order(slots,queues):
    """Let newer source dates go first when free slots share a model cooldown."""
    def head(slot):
        lane=choose_lane(slot[0],queues)
        return queues[lane][-1] if lane else (float('inf'),)
    return sorted(slots,key=head)


def can_start(lane, queues, active_count, limit):
    # Bootstrap is also a whole-chart commitment: it needs a regular slot
    # immediately afterwards. Never open more charts on top of that limit.
    if not lane or active_count>=limit:
        return False
    if lane=='first':
        other=choose_lane('daily',queues)
        if other and queues[other][-1][:3]<queues[lane][-1][:3]:
            return False
    return True


def active_source_dates(working):
    counts={}
    for _,_,newest,_,_ in working.values():
        label=newest.isoformat()
        counts[label]=counts.get(label,0)+1
    return dict(sorted(counts.items(),reverse=True))


def adjust_limit(limit, ceiling, error, status, now, last_change):
    if ceiling<=5:
        if error in ('RateLimitError','SlowGateway','APITimeoutError','InternalServerError') and now-last_change>=60:
            return max(2,limit-1),now
        if status=='published_verified' and now-last_change>=300 and limit<ceiling:
            return limit+1,now
        return limit,last_change
    if error=='SlowGateway' and now-last_change>=120:
        return max(4,limit-2),now
    if error in ('InternalServerError','APITimeoutError') and now-last_change >= 120 and limit>6:
        return max(6,limit-2),now
    if error == 'RateLimitError' and now-last_change >= 30:
        return max(4, limit-3), now
    if status == 'published_verified' and now-last_change >= 120 and limit < ceiling:
        return min(ceiling,max(6,limit+1)), now
    return limit, last_change


def day_ceiling():
    return max(3,min(5,int(os.getenv('PATIENT_ARCHIVE_DAY_SLOTS','5'))))


def parallel_gap_index(queue, end, archived):
    """Only backfill within the head chart's source date, never skip a continuation."""
    for i in range(len(queue)-1,-1,-1):
        row=queue[i]
        if row[:2]!=queue[-1][:2]:
            break
        pid,day=row[-2:]
        if day<end and day not in archived.get(pid,()):
            return i
        if row[0]==0:
            break
    return None


def glm_outages(streak, event):
    # A reused packet does not exercise the generator. A downstream review
    # failure following fresh generation is still evidence of recovery.
    if event.get('generator_model')!='glm5.3-flash' or event.get('reused_draft'):
        return streak
    if event.get('stage')=='generation' and event.get('http_status')==503:
        return min(3,streak+1)
    if event.get('stage') not in (None,'generation'):
        return 0
    return streak


def auxiliary_pause(event, is_extra, streak=1):
    if (event.get('http_status')==503 and
            (event.get('reviewer_model') or event.get('generator_model'))=='glm5.3-flash'):
        return max(900 * 2**max(0,min(streak,3)-1),event.get('retry_after_s') or 0)
    error=pressure_signal(event)
    if error=='RateLimitError' or event.get('retry_after_s'):
        return max(120,event.get('retry_after_s') or 0)
    if is_extra and error in ('SlowGateway','InternalServerError','APITimeoutError'):
        return 120
    return 0


def pressure_signal(event):
    http=event.get('http_status')
    if http==429:
        return 'RateLimitError'
    if http in (502,503,504):
        return 'SlowGateway' if (event.get('gateway_elapsed_s') or 0)>=240 else 'InternalServerError'
    return event.get('error_type')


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


def should_plan(now, end, proposed, stamp, signal, next_plan, *, fatal, planning, draining):
    if draining or fatal or planning is not None:
        return False
    return (time.monotonic()>=next_plan or stamp!=signal
            or (end is not None and end!=cutoff(now) and proposed!=cutoff(now)))


def serve():
    os.environ.setdefault('PATIENT_ARCHIVE_CONCISE_REVIEW','modular_retry')
    cfg=worker.p.gate.review_config()
    if cfg.get('backend')!='deepseek_api':
        raise RuntimeError('Independent review is required')
    generator=job.sync.load_model_config()
    cfg['reusable_generation_hashes']=job.sync.reusable_generation_hashes(generator)
    generators=generator_pool(cfg,generator)
    official,official_state=official_pool(generators)
    direct_generators={g.model:g for g in official}
    hashes={g.model:job.sync.reusable_generation_hashes(g) for g in generators+official}
    history_cfg=dict(cfg,generator_hashes=hashes,reusable_generation_hashes=frozenset().union(*hashes.values()))
    turn=0
    c=job.db.connect_database()
    try:
        worker.p.gate.install_database_guard(c)
    finally:
        c.close()
    ledger_path=worker.OUT/'attempts.json'
    ledger=json.loads(ledger_path.read_text('utf8')) if ledger_path.exists() else {}
    rotation_path=out/'rotation.json'
    rotation=json.loads(rotation_path.read_text('utf8')) if rotation_path.exists() else {}
    rotation_dirty=False
    active={}
    counts={}
    ceiling=day_ceiling()
    primary_ceiling=ceiling-1 if len(generators)>1 else ceiling
    limit=min(3,initial_limit(ledger,worker.policy.now(),primary_ceiling))
    auxiliary=next((g for g in generators if g.model=='glm5.3-flash'),None)
    extra=set()
    direct=set()
    last_change=time.monotonic()-120
    slots=[('daily' if i%2==0 else 'history',cfg['model']) for i in range(ceiling)]
    assigned={}
    routes={}
    working={}
    tails={}
    if len(generators)>1:
        slots += [('first',cfg['model']),('first',worker.p.gate.BACKFILL_REVIEWER)]
    else:
        slots += [('first',cfg['model'])]*2
    direct_slots=[('official',g.model) for g in official for _ in range(2)]
    slots=direct_slots+slots
    review_models=sorted({model for _,model in slots})
    next_plan=0
    end=None
    signal=None
    fatal=False
    started=worker.policy.now().isoformat()
    queues={lane:[] for lane,_ in slots if lane!='official'}
    stats={}
    planning=None
    proposed=None
    since_scan=set()
    cooldown={}
    next_dispatch={}
    paused={}
    failures={}
    glm_streak=0
    failed_generators={}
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
                    # Refresh the ranking date even for reviews spanning a scan.
                    # Their bound clinical day and evidence must not change.
                    for ref,work in working.items():
                        if work[0] in latest:
                            working[ref]=(*work[:2],latest[work[0]],*work[3:])
                    # A verified continuation queued during this scan must not be
                    # discarded when the older planning snapshot replaces queues.
                    continuations = [row for queue in queues.values() for row in queue
                                     if row[0] == 0 and row[-2] in groups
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
                        lane='daily' if latest[pid]>=end-dt.timedelta(days=6) else 'history'
                        queues[lane].append(chart_row(pid,row[-3],latest[pid],tails[pid],-1,archived[pid]))
                    for queue in queues.values():
                        queue.sort(reverse=True)
                    next_plan=time.monotonic()+600
                    worker.write(rotation_path,rotation)
                planning=None
            if should_plan(now,end,proposed,stamp,signal,next_plan,fatal=fatal,planning=planning,
                           draining=(out/'drain.flag').exists()):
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
                routes.pop(ref)
                event.update(patient_ref=ref,lane=lane,at=str(now),elapsed_s=round(time.monotonic()-started_at,1))
                if event.get('packet_sha256'):
                    backoff=300 if event.get('error_type')=='InternalServerError' else 60
                    worker.save_review_event(ledger,event['packet_sha256'],event,max(backoff,event.get('retry_after_s',0)))
                job.audit(out/('events_'+str(now.date())+'.jsonl'),{k:event[k] for k in
                    ('patient_ref','lane','at','elapsed_s','status','defer_reason','http_status','retry_after_s','gateway_elapsed_s','reviewer_model','error_type','packet_sha256',
                     'stage','category','validation_code','generator_model','reused_draft','previous_error','requested_review_layout') if k in event})
                lane_counts=counts.setdefault(lane,{})
                status=event['status']
                lane_counts[status]=lane_counts.get(status,0)+1
                was_direct=ref in direct
                direct.discard(ref)
                fatal |= bool(event.get('fatal_configuration')) and not was_direct
                glm_streak=glm_outages(glm_streak,event)
                pause=0 if was_direct else auxiliary_pause(event,ref in extra,glm_streak)
                if auxiliary and pause:
                    cooldown[auxiliary.model]=max(cooldown.get(auxiliary.model,0),time.monotonic()+pause)
                if ref in extra:
                    extra.remove(ref)
                elif not was_direct and lane != 'first':
                    error=pressure_signal(event)
                    limit,last_change=adjust_limit(limit,primary_ceiling,error,status,time.monotonic(),last_change)
                failed_model=event.get('reviewer_model') or event.get('generator_model') or slot[1]
                if was_direct:
                    failed_model=slot[1]
                    if event.get('fatal_configuration') or event.get('http_status') in (401,402,403):
                        cooldown[failed_model]=time.monotonic()+3600
                    elif (pressure_signal(event) in ('APITimeoutError','APIConnectionError','InternalServerError')
                          or event.get('http_status') in (500,503,504)):
                        cooldown[failed_model]=time.monotonic()+90
                if event.get('error_type')=='RateLimitError' or event.get('retry_after_s') or event.get('http_status') in (429,502,503,504):
                    until=time.monotonic()+max(60,event.get('retry_after_s',0))
                    cooldown[failed_model]=max(cooldown.get(failed_model,0),until)
                work=working.pop(ref)
                key=(ref,work[3][0])
                if status=='generation_failed':
                    failures[key]=failures.get(key,0)+1
                    failed_generators[key]=event.get('generator_model')
                else:
                    failures.pop(key,None)
                    failed_generators.pop(key,None)
                delay=pause_seconds(event,now,failures.get(key,1))
                if delay:
                    paused[key]=time.monotonic()+delay
                tail=enqueue_followup(queues,work,end,status,rotation)
                if tail:
                    tails[work[0]]=tail
                    archived.setdefault(work[0],set()).add(work[3][0])
                else:
                    rotation[ref]=time.time()
                    rotation_dirty=True
                del active[ref]
                slots.append(slot)
            if fatal and not active:
                raise RuntimeError('Review configuration failed')
            if (out/'drain.flag').exists():
                # Keep the heartbeat alive until the read-only scan has exited.
                if not active and planning is None:
                    worker.write(rotation_path,rotation)
                    return
                worker.write(out/'latest.json',dict(started=started,heartbeat=str(now),through=str(end),
                    draining=True,planning=planning is not None,active={name:sum(v[0]==name for v in assigned.values()) for name in queues},
                    queued={k:len(v) for k,v in queues.items()},counts=counts))
                time.sleep(1)
                continue
            for slot in dispatch_order(slots,queues):
                preferred,model=slot
                is_direct=preferred=='official'
                if is_direct and end is None:
                    continue
                lane,index=official_gap(queues,end,archived) if is_direct else (choose_lane(preferred,queues),-1)
                regular=len(active)-len(extra)-len(direct)
                use_extra=not is_direct and regular>=limit
                if fatal or (not is_direct and len(active)-len(direct)>=ceiling) or not lane:
                    continue
                if use_extra:
                    if not auxiliary or lane=='first' or len(extra)>=1:
                        continue
                    index=parallel_gap_index(queues[lane],end,archived)
                    if index is None:
                        continue
                elif not is_direct and not can_start(lane,queues,regular,limit):
                    continue
                ref,pid,day=queues[lane][index][-3:]
                older=day<end and day not in archived.get(pid,())
                if is_direct:
                    selected,reviewer=direct_generators[model],model
                elif use_extra:
                    selected,reviewer=auxiliary,worker.p.gate.BACKFILL_REVIEWER
                    if cooldown.get(selected.model,0)>time.monotonic() or failed_generators.get((ref,day))==selected.model:
                        continue
                else:
                    selected,reviewer=route(generators,turn,end,day,not older,cooldown,time.monotonic(),
                                            failed_generators.get((ref,day)))
                if not selected:
                    continue
                if lane=='first' and older:
                    reviewer=model
                if max(cooldown.get(reviewer,0),next_dispatch.get(selected.model,0),
                       next_dispatch.get(reviewer,0))>time.monotonic():
                    continue
                *_,ref,pid,day=queues[lane].pop(index)
                if ref in active:
                    continue
                if planning is not None:
                    since_scan.add(ref)
                if end != cutoff(now):
                    break
                working[ref]=(pid,ref,latest[pid],tails[pid],pid not in archived)
                assigned[ref]=(lane,time.monotonic())
                task_cfg=cfg
                if older and lane!='first' and len(generators)>1:
                    task_cfg=dict(history_cfg,backfill_cutoff=end,
                                  cooling_models=tuple(k for k,v in cooldown.items() if v>time.monotonic()))
                    if is_direct:
                        task_cfg.update(model=reviewer,base_url=selected.base_url,
                                        api_key=selected.api_key,official_reviewer=True)
                        direct.add(ref)
                    elif use_extra:
                        extra.add(ref)
                    else:
                        turn+=1
                next_dispatch[selected.model]=next_dispatch[reviewer]=time.monotonic()+(1 if is_direct else 5)
                routes[ref]=(selected.model,reviewer)
                if rotation.get(ref)!=-1:
                    rotation[ref]=-1
                    rotation_dirty=True
                active[ref]=(pool.submit(process,pid,ref,day,reviewer,task_cfg,selected,ledger),slot)
                slots.remove(slot)
            if rotation_dirty:
                worker.write(rotation_path,rotation)
                rotation_dirty=False
            worker.write(out/'latest.json',dict(started=started,heartbeat=str(now),through=str(end),planning=planning is not None,paused=len(paused),
                review_models=review_models,backfill_generators=list(hashes),daily_model=generator.model,
                daily_review_mode=worker.p.gate.daily_review_mode(),daily_prompt=job.sync.DAILY_PROMPT_VERSION,
                review_retry_version='per-round-v3',
                glm_503_streak=glm_streak,glm_cooldown_s=max(0,int(cooldown.get('glm5.3-flash',0)-time.monotonic())),
                official_state=official_state,official_active=len(direct),official_limit=len(direct_slots),
                official_cooldown_s={m:max(0,int(cooldown.get(m,0)-time.monotonic())) for m in direct_generators},
                planned_routes=[dict(generator=g,reviewer=r) for g,r in routes.values()],
                output_tokens=dict(daily=generator.daily_max_tokens,
                    chapter=generator.summary_max_tokens,review=worker.p.gate.review_request_parameters(cfg)['max_tokens']),
                review_chars=worker.p.gate.review_char_limit(),day_limit=limit,day_ceiling=ceiling,parallel_gaps=len(extra),priority='whole_chart_latest_source_30d',
                active_source_dates=active_source_dates(working),
                active_days_remaining=sorted(len(work[3]) for work in working.values()),
                cohort_start=str(end-dt.timedelta(days=29)) if end else None,
                next_source={k:str(dt.date.fromordinal(-v[-1][1])) if v else None for k,v in queues.items()},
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

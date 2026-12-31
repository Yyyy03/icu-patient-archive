"""Direct DeepSeek queue worker; no Codex/GPT inference or automatic approvals."""
import argparse
import copy
import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED

import publish_gpt_review as p
import daily_deepseek_policy as policy

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'output/deepseek_review'
STATE = ROOT / 'output/incremental_full_audit_20261027/next_packets_1104_1436_followup.json'

class SharedLockBusy(RuntimeError):
    pass


def write(path, value):
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
    # Windows readers may briefly deny delete-sharing during an atomic rename.
    for attempt in range(9):
        try:
            temp.replace(path)
            return
        except PermissionError:
            if attempt == 8:
                raise
            time.sleep(min(0.01 * 2**attempt, 0.25))


def fresh(c, q, pid):
    ct = q['publication_context']
    su = p.db.fetch_disease_summary(c, pid)
    if (su or {}).get('content_sha256', '') != ct.get('previous_summary_hash'):
        return False
    rows = p.db.fetch_patient_daily_archives(c, pid)
    if p.db.daily_set_sha256(rows) != ct['previous_daily_set_sha256']:
        return False
    raw = p.sync.fetch_patient_history_rows(c, [pid])
    if ct['kind'] == 'bootstrap':
        raw = [r for r in raw if str(r.get('date', ''))[:10] <= ct['target_date']]
    return p.sync.source_rows_sha256(raw) == ct['source_rows_sha256']


def readback(c, pid, q, decision, before, *, require_correction_baseline=False):
    su = p.db.fetch_disease_summary(c, pid)
    rows = p.db.fetch_patient_daily_archives(c, pid)
    with c.cursor() as cur:
        cur.execute('SELECT * FROM '+p.gate.TABLE+' WHERE patient_id=%s ORDER BY id DESC LIMIT 1', (pid,))
        rv = cur.fetchone()
    receipt = json.loads(rv['receipt_json'])
    dates = sorted(str(r['archive_date'])[:10] for r in rows)
    checks = dict(exact_body=all(su[k] == decision['rounds'][-1]['candidate']['chapter5'][k] for k in p.gate.FIELDS),
                  fingerprint=p.gate.fingerprint(su) == rv['publication_sha256'],
                  daily_digest=p.db.daily_set_sha256(rows) == su['daily_set_sha256'] == rv['daily_set_sha256'],
                  reviewer=rv['reviewer_model'] == decision['reviewer_model'],
                  standard=rv['standard_version'] == p.gate.DEEPSEEK_VERSION,
                  scope=receipt['review_scope'] == p.gate.INCREMENTAL_SCOPE,
                  exact_rounds=receipt['rounds'] == decision['rounds'],
                  cutoff=str(su['summary_through_date'])[:10] == max(dates),
                  date_coverage=re.findall(r'(?m)^(\d{4}-\d{2}-\d{2})：', su['post_transfer_condition']) == dates)
    ct = q['publication_context']
    after = {str(r['archive_date'])[:10]: r for r in rows}
    if ct['kind'] == 'daily':
        target = ct['target_date']
        checks.update(bound_daily=all(after[target][k] == ct['daily_draft'][k] for k in p.gate.DAILY_FIELDS),
                      generator=after[target]['model_name'] == ct['daily_generator_model'] and after[target]['prompt_version'] == ct['daily_prompt_version'],
                      other_daily=all(p.db.daily_set_sha256([r]) == p.db.daily_set_sha256([after[str(r['archive_date'])[:10]]]) for r in before if str(r['archive_date'])[:10] != target))
        baseline = receipt.get('correction_baseline')
        if require_correction_baseline or baseline is not None:
            checks['correction_baseline'] = (bool(baseline) and baseline['version'] == p.corrections.SIGNATURE_VERSION
                and baseline['daily_content_sha256'] == after[target]['content_sha256']
                and baseline['source_sha256'] == p.corrections.signature(q['sources']))
    elif ct['kind'] == 'historical':
        checks['unchanged_daily'] = p.db.daily_set_sha256(rows) == ct['previous_daily_set_sha256']
    else:
        bound = {s['source_id'].split(':', 1)[1]: json.loads(s['text'][s['text'].index('{'):]) for s in q['sources'] if s['source_id'].startswith('new_daily:')}
        checks['bound_daily'] = all(all(after[d][k] == v[k] for k in p.gate.DAILY_FIELDS) for d, v in bound.items())
        checks['no_false_gpt_daily'] = all(r.get('model_name') != 'codex-gpt-current' for r in rows)
    return checks


def job_lock():
    """A separate parent mutex spans both generation and publication phases."""
    handle = (OUT/'daily_job.lock').open('a+b')
    try:
        if os.name == 'nt':
            import msvcrt
            if not handle.read(1):
                handle.write(b'0'); handle.flush()
            handle.seek(0); msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise
    return handle


def source_holds(ledger):
    held = {'923c011b8673', '1330a73cf88a'}
    held.update(json.loads(STATE.read_text('utf-8'))['known_source_blocked_refs'])
    held.update(e['patient_ref'] for e in ledger.values() if policy.source_blocked(e))
    return held

def readback_holds(ledger):
    return {e['patient_ref'] for e in ledger.values() if e.get('status')=='readback_failed'}

def close_connection(connection, *, rollback=False):
    """Cleanup of an already-lost connection must not hide the original error."""
    if connection is None:
        return
    if rollback:
        try:
            connection.rollback()
        except Exception:
            pass
    try:
        connection.close()
    except Exception:
        pass

def readback_with_reconnect(pid, packet, decision, before):
    """Retry only the read transaction after a confirmed commit."""
    for attempt in range(3):
        connection = None
        try:
            connection = p.db.connect_database()
            with connection.cursor() as cur:
                cur.execute('SET TRANSACTION READ ONLY')
                cur.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
            if packet['publication_context'].get('source_contract') == p.sync.DAILY_SOURCE_CONTRACT:
                return readback(connection, pid, packet, decision, before, require_correction_baseline=True)
            return readback(connection, pid, packet, decision, before)
        except Exception as exc:
            error_code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else None
            if attempt == 2 or error_code not in {2003, 2006, 2013, 2055}:
                raise
        finally:
            close_connection(connection, rollback=True)
        time.sleep(attempt + 1)


def publication_rules(before, packet):
    context=packet['publication_context']
    dates={str(row['archive_date'])[:10] for row in before}
    if context.get('kind')=='bootstrap':dates.update(context.get('review_dates',[]))
    if context.get('target_date'):dates.add(context['target_date'])
    dates=sorted(dates)
    requirements=dict(expected_archive_dates=dates,
        post_transfer_condition_format='每个日期恰好一行YYYY-MM-DD：一句话（一句话可按时序包含多个事件，不可遗漏关键时点或结局），日期按expected_archive_dates完整且有序。最后恰好一行病情发展趋势：截至最后日期，后接充分的全程总结；总结内不要换行。不增加其他标题、空行、首尾空格或额外段落。所有临床事实仍须依原始来源审核，禁止为格式合规编造事实。')
    if context.get('kind') == 'daily' and context.get('target_date') in {
            str(row['archive_date'])[:10] for row in before if row.get('generation_status') == 'generated'}:
        requirements['existing_day_revision'] = (
            '目标日是已发布日期。本次按当前原始证据核对目标日及全程趋势中引用该日的内容，'
            '纠正仍沿用的旧值、单位、时间和执行状态，保留其他日期有依据的事实及最新截止日。'
            '来源冲突或无法确认的关键变化须阻断并注明原因。'
        )
    if context.get('kind')=='bootstrap':
        requirements['first_section_type']='只保留原有栏目标题。所有病情、时间和转入背景均应完整写入相应正文，禁止写入标题或截断。'
    def validate(candidate):
        title_error=p.section_title_error(packet,candidate)
        if title_error:return [title_error]
        if not dates:return []
        text=candidate['chapter5']['post_transfer_condition']
        try:
            normalized=p.sync.validate_summary_model_output(text,dates,[],
                history_text='\n'.join(source['text'] for source in packet['sources']))
        except p.sync.ModelOutputError as exc:
            return [str(exc)]
        return [] if normalized==text else ['批准稿仍需规范化空白，须由模型返回规范稿后独立复核，不能在批准时修改。']
    return requirements,validate

def frozen_review_sources(packet,patient_id):
    if (packet.get('evidence_sha256')!=p.gate.source_hash(packet['sources']) or
        packet.get('candidate_sha256')!=p.gate.source_hash(packet['candidate'])):
        raise p.gate.ReviewRejected('待审正文或证据指纹发生变化，须重新绑定后审核')
    sources=copy.deepcopy(packet['sources'])
    for source in sources:
        text=source['text']
        if (str(patient_id) in text or re.search(r'(?i)(?<![A-Za-z0-9])ZY\d{6,}(?![A-Za-z0-9])',text)
            or re.search(r'(?<![A-Za-z0-9])1[3-9]\d{9}(?![A-Za-z0-9])',text)):
            raise p.gate.ReviewRejected('冻结证据疑有直接标识，要求待核并重新脱敏绑定，不能在审核时改写证据')
    return sources


def review_slot(item, ids, cfg, model):
    context=item[2]['publication_context']
    end=cfg.get('backfill_cutoff')
    if (model != cfg['model'] and context['kind'] != 'bootstrap'
            and not p.gate.permitted_backfill_review(context,model,end)):
        raise ValueError('Additional reviewer outside authorised scope')
    official=None
    if cfg.get('official_reviewer'):
        if (model!=cfg['model'] or cfg['base_url']!=p.gate.OFFICIAL_ENDPOINT
                or not p.gate.official_allowed(context,model,end)):
            raise ValueError('Official review outside backfill scope')
        official=(model,cfg['api_key'])
    direct = p.gate.official_backfill.set(official)
    scope = p.gate.backfill_cutoff.set(end)
    token = p.gate.bootstrap_model.set(model if model != cfg['model'] else None)
    try:
        result = review_one(item, ids, dict(cfg,model=model))
        result['reviewer_model'] = model
        return result
    finally:
        p.gate.bootstrap_model.reset(token)
        p.gate.backfill_cutoff.reset(scope)
        p.gate.official_backfill.reset(direct)


def review_one(item, ids, cfg):
    _, file, packet, key = item
    ref = packet['patient_ref']; c = None; publishing = False
    event = {'patient_ref': ref, 'packet_sha256': key,'stage':'snapshot_check'}
    try:
        c = p.db.connect_database()
        if not fresh(c, packet, ids[ref]):
            c.rollback()
            return dict(event, status='stale_packet', attempted=False)
        c.commit()
        before = p.db.fetch_patient_daily_archives(c, ids[ref]); c.commit()
        close_connection(c); c = None  # Never hold a DB connection during long model calls.
        safe = frozen_review_sources(packet,ids[ref])
        event['attempted'] = True
        event['stage']='model_review'
        requirements,validator=publication_rules(before,packet)
        _, receipt = p.gate.review_and_repair(packet['candidate'], safe, ref,
            publication_context=packet['publication_context'], api_review=True,
            publication_requirements=requirements,candidate_validator=validator)
        decision = {'packet_file': str(file), 'packet_sha256': key,
            'reviewer_model': cfg['model'], 'review_origin': p.gate.review_origin(cfg['model']),
            'rounds': receipt['rounds'], 'api_receipt_sha256': p.gate.source_hash(receipt),
            'api_receipt_file':receipt.get('receipt_artifact')}
        stamp = policy.now().strftime('%Y%m%dT%H%M%S%fZ')
        write(OUT/(ref+'_'+key[:16]+'_'+stamp+'_decision.json'), decision)
        c = p.db.connect_database()  # publish rechecks every bound source/version in this fresh transaction.
        event['stage']='publication'
        publishing = True
        p.publish(c, packet, decision)
        # Publication has committed: a later exception must not cause blind republishing.
        event['status'] = 'readback_failed'
        event['stage']='readback'
        close_connection(c); c = None
        checks = readback_with_reconnect(ids[ref], packet, decision, before)
        event.update(status='published_verified' if all(checks.values()) else 'readback_failed', checks=checks)
        if all(checks.values()):
            write(file, packet)
    except Exception as exc:
        close_connection(c,rollback=True); c = None
        if publishing and not isinstance(exc, (p.gate.ReviewRejected,p.sync.ModelOutputError)):
            event['status'] = 'readback_failed'  # Commit outcome may be unknown; never republish blindly.
        event.setdefault('status', 'held_or_failed')
        event['error_type'] = type(exc).__name__
        status_code=getattr(exc,'status_code',None)
        if isinstance(status_code,int) and 400<=status_code<=599:
            event['http_status']=status_code
            event['retry_after_s']=p.gate.retry_after_seconds(exc)
            event['gateway_elapsed_s']=getattr(exc,'gateway_elapsed_s',0)
        if isinstance(exc, (p.gate.ReviewRejected,p.sync.ModelOutputError)):
            event['reason'] = str(exc)
        if exc.args and isinstance(exc.args[0],int):event['database_error_code']=exc.args[0]
        if publishing:
            import traceback
            event['failure_stack']=[{'file':Path(frame.filename).name,'line':frame.lineno,'function':frame.name}
                                    for frame in traceback.extract_tb(exc.__traceback__)]
        if isinstance(exc,p.sync.ModelOutputError):event['publication_failed_before_write']=True
        event['fatal_configuration'] = type(exc).__name__ in {'AuthenticationError','PermissionDeniedError','ReviewUnavailable'} or (
            event['stage']=='model_review' and type(exc).__name__=='NotFoundError')
    finally:
        close_connection(c)
    return event


def review_order(packets):
    """Reserve a quarter of review opportunities for pre-cutoff charts."""
    current, history = [], []
    for item in sorted(packets, key=lambda value:value[0]):
        context = item[2]['publication_context']
        target = context.get('target_date') or max(context.get('review_dates') or ['9999-12-31'])
        (history if target < p.settings.DAILY_START.isoformat() else current).append(item)
    for offset in range(max((len(current)+2)//3, len(history))):
        yield from current[3*offset:3*offset+3]
        yield from history[offset:offset+1]


def save_review_event(ledger,key,event,retry_seconds):
    if event.get('attempted'):
        policy.record_attempt(ledger.get(key),event,policy.now(),retry_seconds)
    elif policy.source_blocked(event):
        event.update(requires_source_confirmation=True,held_at=policy.now().isoformat())
    else:
        return
    ledger[key]=event
    write(OUT/'attempts.json',ledger)


def review_batch(cfg, ledger, args, report, deadline):
    try:
        lock = p.settings.acquire_lock()
    except OSError as exc:
        raise SharedLockBusy() from exc
    c = None; old_resolver = p.resolve_patient; events = []
    try:
        c = p.db.connect_database()
        p.gate.install_database_guard(c)
        with c.cursor() as cur:
            if getattr(args,'bootstrap_only',False):
                cur.execute("""SELECT s.patient_id FROM patient_info s
                    WHERE s.date IS NOT NULL AND TRIM(s.patient_id)<>''
                    AND NOT EXISTS (SELECT 1 FROM icu_daily_archive a WHERE a.patient_id=s.patient_id)
                    AND NOT EXISTS (SELECT 1 FROM icu_disease_summary z WHERE z.patient_id=s.patient_id)
                    GROUP BY s.patient_id""")
            else:
                cur.execute('SELECT DISTINCT patient_id FROM patient_info')
            ids = {p.sync.patient_log_reference(row['patient_id']): row['patient_id'] for row in cur.fetchall()}
        archived = p.settings.archive_dates(c) if getattr(args,'daily',False) else {}
        c.commit()
        p.resolve_patient = lambda conn, ref: ids[ref]
        held = source_holds(ledger) | readback_holds(ledger); packets = []
        report['retry_pending_keys'] = []
        for file in (ROOT/'output/gpt_review_queue').glob('*.json'):
            try:
                packet = json.loads(file.read_text('utf-8'))
                if not isinstance(packet, dict):
                    continue
                ref = packet.get('patient_ref'); context = packet.get('publication_context', {})
                if getattr(args,'bootstrap_only',False) and (
                    context.get('kind')!='bootstrap' or packet.get('status')!='pending_current_chatgpt'):
                    continue
                key = p.gate.source_hash(packet)
                if (ref in held or ref not in ids or context.get('review_scope') != p.gate.INCREMENTAL_SCOPE
                    or packet.get('status','').startswith(('published','superseded'))
                    or not policy.retryable(ledger.get(key), policy.now(), args.max_attempts)):
                    continue
                if context.get('kind') not in {'daily','bootstrap','historical'}:
                    continue
                if (context['kind']=='daily'
                    and cfg.get('base_url','').rstrip('/')=='https://openapi.seu.edu.cn/v1'
                    and (context.get('source_contract')!=p.sync.DAILY_SOURCE_CONTRACT
                         or context.get('generation_configuration_sha256') not in cfg.get('reusable_generation_hashes',()))):
                    continue  # Backfill will stage this date under the current source contract.
                target=context.get('target_date') or max(context.get('review_dates') or ['0001-01-01'])
                if target>report.get('through_date','9999-12-31'):continue
                cutoff=dt.date.fromisoformat(report.get('through_date') or policy.now().astimezone(policy.TZ).date().isoformat())
                recent=target>=(cutoff-dt.timedelta(days=30)).isoformat()
                missing = (context['kind']=='daily' and ids[ref] in archived and
                           dt.date.fromisoformat(target) not in archived[ids[ref]])
                rank = (-1 if missing else 0 if context['kind'] in {'daily','bootstrap'} else 1,
                        0 if recent else 1,sum(len(source['text']) for source in packet['sources']),-int(target.replace('-','')))
                packets.append((rank, file, packet, key))
            except (ValueError, KeyError, TypeError):
                continue
        # One current packet per patient; no concurrent updates to one chart.
        selected = []; refs = set()
        multi = (os.getenv('PATIENT_ARCHIVE_MULTI_BOOTSTRAP')=='1' and
                 cfg.get('base_url','').rstrip('/')=='https://openapi.seu.edu.cn/v1')
        extra = 60 if multi and args.limit else 0
        for item in review_order(packets):
            if args.limit and len(selected)>=args.limit and item[2]['publication_context']['kind']!='bootstrap':
                continue
            ref = item[2]['patient_ref']
            if ref in refs or time.monotonic() >= deadline:
                continue
            if fresh(c, item[2], ids[ref]):
                refs.add(ref)
                report['retry_pending_keys'].append(item[3])
                if policy.eligible(ledger.get(item[3]), policy.now(), args.max_attempts):
                    selected.append(item)
            c.rollback()
            if args.limit and len(selected) >= args.limit+extra:
                break
        c.close(); c = None
        report['selected_patients_this_cycle'] = len(selected)
        write(OUT/'latest.json',report)
        slots=[cfg.get('model')]*args.review_workers
        if multi:
            slots.extend(['qwen4-35b-a3b']*2+['glm5.3-flash']*5)
        with ThreadPoolExecutor(max_workers=len(slots)) as pool:
            pending = list(selected)
            wave = {}
            while True:
                for model in list(reversed(slots)):
                    if time.monotonic()>=deadline or any(e['status']=='readback_failed' or e.get('fatal_configuration') for e in events):
                        break
                    index=next((i for i,v in enumerate(pending) if model==cfg.get('model') or
                                v[2]['publication_context']['kind']=='bootstrap'),None)
                    if index is None:
                        continue
                    item=pending.pop(index)
                    slots.remove(model)
                    wave[pool.submit(review_slot,item,ids,cfg,model)] = (item,model)
                if not wave:
                    break
                for future in wait(wave,return_when=FIRST_COMPLETED).done:
                    (item,model) = wave.pop(future); slots.append(model); event = future.result()
                    save_review_event(ledger,item[3],event,args.retry_base_seconds)
                    events.append(event); report['events'].append(event)
                    report['published_verified'] = sum(e['status']=='published_verified' for e in report['events'])
                    write(OUT/'latest.json', report)
    finally:
        if c:
            c.close()
        p.resolve_patient = old_resolver
        lock.close()
    return events


def progress(through, ledger):
    """Read the current database after review; a pre-review report is not completion."""
    c = p.db.connect_database()
    try:
        current, history, groups, correction_stats = p.settings.planned_work(c, p.settings.DAILY_START, through, True)
        with c.cursor() as cur:
            cur.execute('SELECT DISTINCT s.patient_id FROM patient_info s JOIN icu_disease_summary z ON z.patient_id=s.patient_id '
                'WHERE s.date >= %s AND s.date < %s AND NOT EXISTS (SELECT 1 FROM '+p.gate.TABLE+' r '
                'WHERE r.patient_id=z.patient_id AND BINARY r.publication_sha256=BINARY '
                'SHA2(CONCAT_WS(CHAR(31),z.patient_id,z.first_section_type,z.transfer_before_or_reason,z.post_transfer_condition,z.transfer_exam_results),256) '
                'AND BINARY r.daily_set_sha256=BINARY COALESCE(z.daily_set_sha256,\'\') AND r.standard_version IN (%s,%s))',
                (dt.date(2026,9,12), through+dt.timedelta(days=1), p.gate.VERSION, p.gate.DEEPSEEK_VERSION))
            unreviewed = {p.sync.patient_log_reference(row['patient_id']) for row in cur.fetchall()}
        refs = {p.sync.patient_log_reference(pid) for pid in groups} | unreviewed
        source_blocked=refs & source_holds(ledger)
        readback_blocked=refs & readback_holds(ledger)
        held=source_blocked | readback_blocked
        return dict(remaining_patient_days=sum(map(len,groups.values())), remaining_patients=len(groups),
            historical_pending_days=sum(map(len,history.values())), daily_pending_days=sum(map(len,current.values())),
            publication_unreviewed_patients=len(unreviewed), source_blocked_patients=len(source_blocked),
            readback_blocked_patients=len(readback_blocked),
            actionable_pending_patients=len(refs-held), source_corrections=correction_stats,
            all_completed=not refs and not p.corrections.has_unresolved(correction_stats))
    finally:
        c.close()


def main(argv=None):
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument('--limit', type=int, default=300, help='Per-cycle limit; zero means all eligible patients')
    a.add_argument('--daily', action='store_true')
    a.add_argument('--bootstrap-only', action='store_true',help='Review staged charts without any archived days or summary')
    a.add_argument('--drain', action='store_true')
    a.add_argument('--review-first',action='store_true',help='Review ready packets before generating further drafts')
    a.add_argument('--review-workers', type=int, default=4)
    a.add_argument('--max-attempts', type=int, default=3)
    a.add_argument('--retry-base-seconds', type=int, default=60)
    a.add_argument('--max-runtime-hours', type=float, default=18)
    a.add_argument('--through-date', type=dt.date.fromisoformat)
    args = a.parse_args(argv)
    if args.daily and args.bootstrap_only:
        a.error('Bootstrap-only mode cannot run daily generation')
    if args.limit<0 or not 1<=args.review_workers<=8 or not 1<=args.max_attempts<=5 or args.retry_base_seconds<1 or args.max_runtime_hours<=0:
        a.error('Invalid daily job limits')
    os.chdir(ROOT); p.settings.configure()
    cfg = p.gate.review_config()
    if cfg.get('base_url','').rstrip('/')=='https://openapi.seu.edu.cn/v1':
        cfg['reusable_generation_hashes']=p.sync.reusable_generation_hashes(p.sync.load_model_config())
    if cfg.get('backend') != 'deepseek_api':
        raise SystemExit('DeepSeek configuration required; no GPT fallback.')
    OUT.mkdir(parents=True, exist_ok=True)
    try:
        mutex = job_lock()
    except OSError:
        return 75
    ledger_file = OUT/'attempts.json'
    ledger = json.loads(ledger_file.read_text('utf-8')) if ledger_file.exists() else {}
    started = policy.now(); yesterday=started.astimezone(policy.TZ).date()-dt.timedelta(days=1)
    through=min(args.through_date or yesterday,yesterday)
    report = dict(started_at=started.isoformat(), reviewer_model=cfg['model'],
        through_date=through.isoformat(), events=[], cycles=[], published_verified=0,
        status='running', all_completed=False, standard_version=p.gate.DEEPSEEK_VERSION)
    report['supervisor_run_id']=os.environ.get('PATIENT_ARCHIVE_SUPERVISOR_RUN_ID')
    report['bootstrap_only']=args.bootstrap_only
    budget=policy.runtime_budget_seconds(started,args.max_runtime_hours)
    report['runtime_budget_seconds']=budget
    deadline = time.monotonic()+budget
    exit_status = 2
    generation_next=args.daily and not args.review_first
    generated_since_progress=False
    try:
        while time.monotonic()<deadline:
            report['status']='running'
            report['phase']='generation' if args.daily and (not args.review_first or generation_next) else 'review'
            write(OUT/'latest.json',report)
            generation_code = None
            if args.daily and (not args.review_first or generation_next):
                with (OUT/'daily_generation.log').open('a',encoding='utf-8') as log:
                    generation_code = subprocess.run([sys.executable,'-u','scripts/backfill_patient_archives_db.py',
                        '--workers','8','--passes','1','--mixed-wave','--through-date',str(through)],stdout=log,stderr=log,
                        timeout=max(1,deadline-time.monotonic())).returncode
                if generation_code==75:
                    report['status']='waiting_for_shared_lock'; time.sleep(30); continue
                if generation_code not in {0,1}:
                    report.update(status='generation_failed', generation_exit_code=generation_code); break
                generation_next=False;generated_since_progress=True
            try:
                report['phase']='review';write(OUT/'latest.json',report)
                events = review_batch(cfg,ledger,args,report,deadline)
            except SharedLockBusy:
                report['status']='waiting_for_shared_lock'; time.sleep(30); continue
            snapshot = progress(through,ledger)
            report.update(snapshot)
            report['cycles'].append(dict(finished_at=policy.now().isoformat(), generation_exit_code=generation_code,
                review_attempts=sum(bool(e.get('attempted')) for e in events),
                published_verified=sum(e['status']=='published_verified' for e in events), **snapshot))
            if any(e['status']=='readback_failed' for e in events):
                report['status']='readback_failed'; break
            if any(e.get('fatal_configuration') for e in events):
                report['status']='review_configuration_failed'; break
            if snapshot['all_completed']:
                report['status']='completed_verified'; exit_status=0; break
            if not args.drain:
                report['status']='incomplete'; break
            if any(e['status']=='published_verified' for e in events):
                generation_next=args.daily;generated_since_progress=False
                continue  # Restage the next missing day against the newly committed version.
            if args.daily and args.review_first and not generated_since_progress:
                generation_next=True
                continue
            held = source_holds(ledger) | readback_holds(ledger)
            retry_times = []
            for key, event in ledger.items():
                if (key in report.get('retry_pending_keys',[]) and event.get('patient_ref') not in held and event.get('status') not in {'published_verified','readback_failed'}
                    and policy.attempts_today(event,policy.now())<args.max_attempts and event.get('next_attempt_after')):
                    retry_times.append(dt.datetime.fromisoformat(event['next_attempt_after']))
            if not retry_times:
                if p.corrections.has_unresolved(snapshot.get('source_corrections', {})) and not snapshot['actionable_pending_patients']:
                    report['status']='blocked_source_correction_reconciliation'
                elif not snapshot['actionable_pending_patients']:
                    report['status']='blocked_readback_reconciliation' if snapshot.get('readback_blocked_patients') else 'blocked_source_confirmation'
                else:
                    report['status']='incomplete_review'
                break
            report['status']='waiting_to_retry'; write(OUT/'latest.json',report)
            wait_until=min(retry_times)
            while policy.now()<wait_until and time.monotonic()<deadline:
                time.sleep(min(30,max(0.1,(wait_until-policy.now()).total_seconds())))
        else:
            report['status']='runtime_limit_incomplete'
    except Exception as exc:
        import traceback
        report.update(status='failed',error_type=type(exc).__name__,
            error_code=exc.args[0] if exc.args and isinstance(exc.args[0],int) else None,
            stack=[{'file':Path(frame.filename).name,'line':frame.lineno,'function':frame.name}
                   for frame in traceback.extract_tb(exc.__traceback__)])
        exit_status=1
    finally:
        report['finished_at']=policy.now().isoformat()
        report['phase']='finished'
        report['held_or_failed']=sum(e['status'] in {'held_or_failed','readback_failed'} for e in report['events'])
        report['known_source_holds_preserved']=len(source_holds(ledger))
        report['readback_holds_preserved']=len(readback_holds(ledger))
        report['exit_code']=exit_status
        write(OUT/'latest.json',report)
        runs=OUT/'runs'; runs.mkdir(exist_ok=True)
        write(runs/(started.strftime('%Y%m%dT%H%M%S%fZ')+'.json'),report)
        mutex.close()
    return exit_status


if __name__ == '__main__':
    raise SystemExit(main())

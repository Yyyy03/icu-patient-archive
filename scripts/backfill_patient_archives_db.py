"""Resume patient-day gaps through Shanghai yesterday, with anonymous audit."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

import patient_archive_db as db
import sync_patient_archives_db as sync
import daily_source_corrections as corrections

ROOT = Path(__file__).resolve().parent.parent
REPORT_ROOT = ROOT / "output" / "daily_db_backfill"
PRINT_LOCK = threading.Lock()
DAILY_START = dt.date(2026, 9, 12)


def history_gaps(connection, through):
    """Include missing days and unfinished bootstraps, preserving legacy Word imports."""
    stop = min(DAILY_START, through + dt.timedelta(days=1))
    with connection.cursor() as cur:
        cur.execute("""
            SELECT DISTINCT s.patient_id, DATE(s.date) day
            FROM patient_info s LEFT JOIN icu_daily_archive a
              ON a.patient_id=s.patient_id AND a.archive_date=DATE(s.date)
            WHERE s.date < %s AND TRIM(s.patient_id)<>'' AND a.patient_id IS NULL
            UNION
            SELECT a.patient_id, a.archive_date day FROM icu_daily_archive a
            JOIN icu_gpt_publication_review r ON r.patient_id=a.patient_id
            JOIN patient_info s ON s.patient_id=a.patient_id AND DATE(s.date)=a.archive_date
            WHERE a.archive_date < %s AND a.generation_status='imported'
              AND JSON_UNQUOTE(JSON_EXTRACT(r.receipt_json,'$.publication_context.kind'))='bootstrap'
              AND JSON_UNQUOTE(JSON_EXTRACT(r.receipt_json,'$.publication_context.target_date'))=a.archive_date
        """, (stop, stop))
        groups = {}
        for row in cur.fetchall():
            groups.setdefault(row['patient_id'], []).append(row['day'])
    return {pid: sorted(days) for pid, days in groups.items()}


def archive_dates(connection):
    dates = {}
    with connection.cursor() as cur:
        cur.execute("SELECT patient_id,archive_date FROM icu_daily_archive")
        for row in cur.fetchall():
            dates.setdefault(row['patient_id'], set()).add(row['archive_date'])
    return dates


def mixed_wave(current, history, held, rotation, slots=8, staged=(), archived=None):
    """Rotate across charts without skipping earlier dates of overlapping patients."""
    def ordered(group):
        return sorted((pid for pid in group if sync.patient_log_reference(pid) not in held),
                      key=lambda pid: (rotation.get(sync.patient_log_reference(pid), 0),
                                       sync.patient_log_reference(pid) in staged,
                                       len(group[pid]), -max(group[pid]).toordinal(), pid))
    recent = ordered(current)
    older = ordered({pid: days for pid, days in history.items() if pid not in current})
    reserved = min(len(older), max(1, slots // 4))
    def pick(pool, count):
        if not archived or not count:
            return pool[:count]
        gaps = [pid for pid in pool if pid in archived and
                min(list(current.get(pid, ())) + list(history.get(pid, ()))) not in archived[pid]]
        priority = gaps[:max(1, count-1)]
        return (priority + [pid for pid in pool if pid not in priority])[:count]
    chosen = pick(recent,slots-reserved)
    chosen.extend(pick(older,slots-len(chosen)))
    return {pid: sorted(set(current.get(pid, ())) | set(history.get(pid, ()))) for pid in chosen}


def planned_work(connection, start, through, mixed, *, patient_scope=None):
    current, stats = pending_with_corrections(connection, start, through, patient_scope=patient_scope)
    history = history_gaps(connection, through) if mixed else {}
    all_days = {pid: list(days) for pid, days in current.items()}
    corrections.merge(all_days, history)
    return current, history, all_days, stats


def configure():
    os.chdir(ROOT)
    private = ROOT / ".env.daily.local"
    if private.exists():
        for line in private.read_text(encoding="utf-8-sig").splitlines():
            if line.strip() and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip())
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8-sig"))
    endpoint = os.environ.get("PATIENT_ARCHIVE_LLM_BASE_URL",cfg["base_url"]).rstrip("/")
    tokens = str(sync.publication_gate.SEU_OUTPUT_TOKENS if endpoint == sync.publication_gate.SEU_ENDPOINT else 16384)
    for key, value in {
        "PATIENT_ARCHIVE_LLM_BASE_URL": cfg["base_url"],
        "PATIENT_ARCHIVE_LLM_API_KEY": cfg["api_key"],
        "PATIENT_ARCHIVE_LLM_MODEL": cfg["model"],
        "PATIENT_ARCHIVE_LLM_REASONING_EFFORT": "low" if "qwen" in cfg["model"].lower() else "none",
        "PATIENT_ARCHIVE_LLM_FALLBACK_MODEL": cfg["model"],
        "PATIENT_ARCHIVE_LLM_TIMEOUT": "300",
        "PATIENT_ARCHIVE_LLM_RETRIES": "2",
        "PATIENT_ARCHIVE_DAILY_MAX_TOKENS": tokens,
        "PATIENT_ARCHIVE_SUMMARY_MAX_TOKENS": tokens,
        "PATIENT_ARCHIVE_LLM_MAX_INPUT_CHARS": "200000",
        "PATIENT_ARCHIVE_SUMMARY_MAX_DAYS_PER_BATCH": "8",
        "PATIENT_ARCHIVE_DOCX_ROOT": "output/patient_archives_deepseek_chapter5_qc_with_daily_20260919",
    }.items():
        os.environ.setdefault(key, str(value))
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        os.environ.pop(key, None)
    os.environ["NO_PROXY"] = "*"


def acquire_lock():
    REPORT_ROOT.mkdir(parents=True, exist_ok=True)
    handle = (REPORT_ROOT / "run.lock").open("a+b")
    handle.seek(0)
    if os.name == "nt":
        import msvcrt
        if handle.read(1) == b"":
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return handle


def pending(connection, start, end):
    # Bootstrap-imported days must still receive a model pass.  A structurally
    # present DOCX baseline is not proof that its daily model job completed.
    with connection.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT s.patient_id, DATE(s.date) day FROM patient_info s "
            "LEFT JOIN icu_daily_archive a ON a.patient_id=s.patient_id AND a.archive_date=DATE(s.date) "
            "WHERE s.date >= %s AND s.date < %s AND "
            "(a.patient_id IS NULL OR COALESCE(a.generation_status,'') <> 'generated') "
            "ORDER BY s.patient_id,day", (start, end + dt.timedelta(days=1)),
        )
        groups = {}
        for row in cur.fetchall():
            groups.setdefault(row["patient_id"], []).append(row["day"])
        cur.execute(
            "SELECT t.patient_id, t.last_day FROM (SELECT patient_id, MAX(DATE(date)) last_day "
            "FROM patient_info WHERE date >= %s AND date < %s GROUP BY patient_id) t "
            "LEFT JOIN icu_disease_summary z ON z.patient_id=t.patient_id "
            "WHERE z.patient_id IS NULL OR z.summary_through_date IS NULL OR z.summary_through_date<t.last_day",
            (start, end + dt.timedelta(days=1)),
        )
        for row in cur.fetchall():
            if row["patient_id"] not in groups:
                groups[row["patient_id"]] = [row["last_day"]]
    return groups


def pending_with_corrections(connection, start, end, *, patient_scope=None):
    groups = pending(connection, start, end)
    changed, stats = corrections.plan(connection, start, end, ROOT / 'output/gpt_review_queue',
                                      patient_scope=patient_scope)
    corrections.merge(changed, groups)
    return changed, stats


def audit(path, value):
    with PRINT_LOCK:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(value, ensure_ascii=False, default=str) + "\n")
        print(json.dumps(value, ensure_ascii=True, default=str), flush=True)


def reuse_pending_review(connection, patient_id, day, raw, existing, config=None):
    """Reuse an unchanged, bound draft; never turn pending into approval."""
    gate = sync.publication_gate
    if gate.review_config().get("backend") not in {"current_chatgpt", "deepseek_api"}:
        return False
    reference = sync.patient_log_reference(patient_id)
    previous = db.fetch_disease_summary(connection, patient_id)
    master = sync.archive.extract_patient_master(raw, [], patient_id)
    identifiers = [patient_id, master.get("姓名", ""), master.get("住院号", "")]
    for path in sorted((ROOT / "output/gpt_review_queue").glob(reference + "_*.json")):
        try:
            packet = json.loads(path.read_text(encoding="utf-8"))
            context = dict(packet.get("publication_context", {}))
            if (packet.get("status") != "pending_current_chatgpt"
                    or packet.get("version") != gate.VERSION
                    or context.get("review_scope") != gate.INCREMENTAL_SCOPE
                    or context.get("target_date") != day.isoformat()
                    or context.get("kind") not in {"daily", "bootstrap"}):
                continue
            if (packet.get("evidence_sha256") != gate.source_hash(packet["sources"])
                    or packet.get("candidate_sha256") != gate.source_hash(packet["candidate"])
                    or context.get("previous_summary_hash") != (previous or {}).get("content_sha256", "")
                    or context.get("previous_daily_set_sha256") != db.daily_set_sha256(existing)):
                continue
            if (config is not None and context["kind"] == "daily"
                    and (context.get("source_contract") != sync.DAILY_SOURCE_CONTRACT
                         or context.get("generation_configuration_sha256") not in sync.reusable_generation_hashes(config))):
                continue
            source = next(s["text"] for s in packet["sources"]
                          if s["source_id"] == "new_daily:" + day.isoformat())
            draft = (context["daily_draft"] if context["kind"] == "daily"
                     else json.loads(source[source.index("{"):]))
            if context["kind"] == "daily" and sync.display_daily(draft) != draft:
                continue
            relevant = ([r for r in raw if str(r.get("date", ""))[:10] <= day.isoformat()]
                        if context["kind"] == "bootstrap" else raw)
            if context["kind"] == "bootstrap":
                import bootstrap_patient_archive as bootstrap
                documents = bootstrap._existing_documents(bootstrap.configured_output_root().resolve(), patient_id)
                if (len(documents) != 1 or hashlib.sha256(documents[0][1].read_bytes()).hexdigest()
                        != context.get("bootstrap_document_sha256")):
                    continue
            fresh = gate.incremental_evidence(relevant, [{"archive_date": day.isoformat(), **draft}],
                                              identifiers, previous, [day.isoformat()],
                                              **({"source_contract":context["source_contract"]} if context.get("source_contract") else {}))
            if context.get("source_contract"):
                facts, _, fact_identifiers = sync.build_preprocessed_daily_facts(patient_id, day, raw)
                fresh.append(corrections.prepared_input(day, facts, fact_identifiers))
            if fresh != packet["sources"]:
                continue
            # A wider source set may change while the scoped evidence stays exact.
            # Restaging binds the new snapshot and still stops for current GPT.
            context["source_rows_sha256"] = sync.source_rows_sha256(relevant)
        except (ValueError, KeyError, TypeError, StopIteration, OSError):
            continue
        gate.review_and_repair(packet["candidate"], fresh, reference, publication_context=context)
        raise gate.ReviewRejected("缓存待审稿不得自动发布")
    return False


def rollback_quietly(connection):
    try:
        connection.rollback()
    except Exception:
        pass  # A disconnected connection must not hide a saved pending draft or its original error.


def generation_category(exc):
    for token, category in (("InternalServerError","gateway"),("RateLimitError","rate_limit"),
                            ("Timeout","timeout"),("日期","date"),("单位","unit"),
                            ("超限","length"),("超过","length"),("JSON","format"),
                            ("趋势","trend"),("有限重试","transport")):
        if token in str(exc):
            return category
    return "other"


def failure_details(exc):
    # Only fixed codes leave the worker. Do not persist raw model exceptions.
    date_checks={
        "单日模型结果包含目标日之外的日期":"daily_unbound_date",
        "增量摘要的目标日行日期或格式不正确":"day_line_format",
        "增量摘要的目标日行包含未知日期":"day_line_unknown_date",
        "增量摘要合并后日期缺失、重复或顺序错误":"merged_dates",
        "转入后病情逐日日期缺失、重复或顺序错误":"chapter_dates",
        "转入后病情未明确写出总结日期":"chapter_cutoff",
        "转入后病情包含每日档案之外的日期":"chapter_unknown_date",
        "全局趋势未明确写出总结日期":"trend_cutoff",
        "全局趋势包含每日档案之外的日期":"trend_unknown_date",
    }
    info=dict(category=generation_category(exc),error_type=type(exc).__name__)
    if str(exc) in date_checks:
        info['validation_code']=date_checks[str(exc)]
    for key in ('http_status','gateway_elapsed_s','retry_after_s'):
        value=getattr(exc,key,None)
        if isinstance(value,(float,int)):
            info[key]=value
    return info


def run_patient(patient_id, dates, config, log, *, diagnostics=None, single_model=False):
    conn = client = http = None
    completed = 0
    try:
        conn = db.connect_database()
        raw = sync.fetch_patient_history_rows(conn, [patient_id])
        existing = db.fetch_patient_daily_archives(conn, patient_id)
        conn.commit()
        # Restore older source gaps before processing a newer requested day.
        extra = sync.missing_archive_dates(raw, existing, max(dates)) if existing else []
        dates = sorted(set(dates) | {dt.date.fromisoformat(day) for day in extra})
        for day in dates:
            try:
                reuse_pending_review(conn, patient_id, day, raw, existing, config)
                if client is None:
                    client, http = sync.create_model_client(config)
                generate = sync.sync_one_patient if single_model else sync.sync_one_patient_with_fallback
                result = generate(
                    db, conn, client, config, patient_id, day, raw, force=True,
                )
                completed += 1
                audit(log, {"patient_ref": sync.patient_log_reference(patient_id), "date": day, "status": result})
            except sync.publication_gate.ReviewPending:
                rollback_quietly(conn)
                audit(log, {"patient_ref":sync.patient_log_reference(patient_id),"date":day,
                            "status":"pending_deepseek_review" if sync.publication_gate.review_config().get("backend")=="deepseek_api" else "pending_current_gpt_review","published":False})
                return completed, 0
            except Exception as exc:
                rollback_quietly(conn)
                details=failure_details(exc)
                if diagnostics is not None:
                    diagnostics.update(details)
                audit(log, {"patient_ref": sync.patient_log_reference(patient_id), "date": day, "status": "failed", **details})
                return completed, 1
        return completed, 0
    except Exception as exc:
        details=failure_details(exc)
        if diagnostics is not None:
            diagnostics.update(details)
        audit(log, {"patient_ref": sync.patient_log_reference(patient_id), "status": "failed", **details})
        return completed, 1
    finally:
        for resource in (client, http, conn):
            sync._close_resource(resource)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-date", type=dt.date.fromisoformat, default=DAILY_START)
    parser.add_argument("--mixed-wave", action="store_true", help="Bounded daily and historical catch-up")
    parser.add_argument("--through-date", type=dt.date.fromisoformat)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--passes", type=int, default=2)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.mixed_wave and args.start_date != DAILY_START:
        parser.error("--mixed-wave requires the default daily start")
    configure()
    yesterday = (dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date() - dt.timedelta(days=1))
    through = min(args.through_date or yesterday, yesterday)
    try:
        lock = acquire_lock()
    except OSError:
        print("Another backfill is running.", flush=True)
        return 75
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    log = REPORT_ROOT / f"audit_{stamp}.jsonl"
    config = sync.load_model_config()
    if not args.dry_run:
        try:
            sync.publication_gate.review_config()
        except sync.publication_gate.ReviewUnavailable:
            audit(log, {"status":"blocked_missing_gpt_review_config", "published":False})
            lock.close()
            return 2
    completed = failures = 0
    for pass_number in range(1, args.passes + 1):
        conn = db.connect_database()
        try:
            current, history, groups, correction_stats = planned_work(conn, args.start_date, through, args.mixed_wave)
            if args.mixed_wave:
                archived = archive_dates(conn)
        finally:
            conn.close()
        audit(log, {"pass": pass_number, "through_date": through, "pending_patients": len(groups),
                    "pending_patient_days": sum(map(len, groups.values())), "source_corrections": correction_stats})
        if args.dry_run or not groups:
            break
        if args.mixed_wave:
            import run_deepseek_reviews as runner
            ledger_path = runner.OUT / "attempts.json"
            ledger = json.loads(ledger_path.read_text("utf-8")) if ledger_path.exists() else {}
            held = runner.source_holds(ledger) | runner.readback_holds(ledger)
            path = REPORT_ROOT / "rotation.json"
            rotation = json.loads(path.read_text("utf-8")) if path.exists() else {}
            staged = {f.name.split('_', 1)[0] for f in (ROOT/'output/gpt_review_queue').glob('*.json')}
            groups = mixed_wave(current, history, held, rotation, args.workers, staged, archived)
            audit(log, {"selected_charts":len(groups), "selected_missing_days":sum(
                pid in archived and min(days) not in archived[pid] for pid,days in groups.items())})
            wave = max(rotation.values(), default=0) + 1
            rotation.update({sync.patient_log_reference(pid): wave for pid in groups})
            runner.write(path, rotation)
        with ThreadPoolExecutor(max_workers=args.workers) as executor:
            futures = [executor.submit(run_patient, pid, dates, config, log) for pid, dates in groups.items()]
            for future in as_completed(futures):
                count, failed = future.result()
                completed += count
                failures += failed
    conn = db.connect_database()
    try:
        _, _, remaining, correction_stats = planned_work(conn, args.start_date, through, args.mixed_wave)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) n FROM (SELECT s.patient_id, MAX(DATE(s.date)) last_day "
                "FROM patient_info s WHERE s.date >= %s AND s.date < %s GROUP BY s.patient_id) t "
                "LEFT JOIN icu_disease_summary z ON z.patient_id=t.patient_id "
                "WHERE z.patient_id IS NULL OR z.summary_through_date IS NULL OR z.summary_through_date<t.last_day",
                (args.start_date, through + dt.timedelta(days=1)),
            )
            lag = cur.fetchone()["n"]
            cur.execute(
                "SELECT COUNT(*) n FROM (SELECT DISTINCT patient_id FROM patient_info WHERE date >= %s AND date < %s) t "
                "JOIN icu_disease_summary z ON z.patient_id=t.patient_id WHERE NOT EXISTS (SELECT 1 FROM "
                "icu_gpt_publication_review r WHERE r.patient_id=z.patient_id AND "
                "BINARY r.publication_sha256=BINARY SHA2(CONCAT_WS(CHAR(31),z.patient_id,z.first_section_type,"
                "z.transfer_before_or_reason,z.post_transfer_condition,z.transfer_exam_results),256) AND "
                "BINARY r.daily_set_sha256=BINARY COALESCE(z.daily_set_sha256,'') AND r.standard_version IN (%s,%s))",
                (args.start_date, through + dt.timedelta(days=1), sync.publication_gate.VERSION, sync.publication_gate.DEEPSEEK_VERSION),
            )
            unreviewed = cur.fetchone()['n']
    finally:
        conn.close()
    report = {"through_date": through, "completed_operations": completed, "failed_patient_attempts": failures,
              "remaining_patient_days": sum(map(len, remaining.values())), "summary_lag_patients": lag,
              "complete": not remaining and not lag and not corrections.has_unresolved(correction_stats),
              "source_corrections": correction_stats, "dry_run": args.dry_run}
    report['publication_standard'] = sync.publication_gate.VERSION
    report['data_dates_complete'] = report['complete']
    report['publication_unreviewed_patients'] = unreviewed
    report['reviewer_model'] = sync.publication_gate.review_config()['model']
    report['complete'] = report['data_dates_complete'] and not unreviewed
    if (remaining or unreviewed) and not failures:
        report['status'] = 'pending_model_review_or_source_completion'
    (REPORT_ROOT / "latest_summary.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    audit(log, report)
    lock.close()
    return 0 if report["complete"] or args.dry_run else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Read-only census of incremental publications; never issues GPT approvals."""
import collections
import datetime as dt
import json
from pathlib import Path
import re

import backfill_patient_archives_db as settings
import patient_archive_db as db
import sync_patient_archives_db as sync
import gpt_publication_gate as gate


def has_modular_review(summary, digest, receipts):
    """Recognise limits only for this exact published version and day set."""
    fingerprint = gate.fingerprint(summary)
    for row in receipts:
        if (row.get('publication_sha256') != fingerprint or row.get('daily_set_sha256') != digest
                or row.get('standard_version') != gate.DEEPSEEK_VERSION):
            continue
        try:
            receipt = json.loads(row['receipt_json'])
            context = receipt['publication_context']
            if (context['kind'] == 'daily' and context.get('source_contract')
                    and len(receipt['rounds']) >= 2
                    and receipt['rounds'][-1]['verdict'] == 'approved'
                    and len(receipt['rounds']) == len(receipt['citation_rounds'])
                    and receipt['citation_rounds'][-1]['input_layout'] == gate.modules.LAYOUT):
                return True
        except (KeyError, TypeError, IndexError, ValueError):
            continue
    return False


def matching_daily_approvals(receipts):
    """Index actually approved daily bodies, not generator model labels."""
    result = collections.defaultdict(list)
    for row in receipts:
        if row['standard_version'] != gate.VERSION or not re.fullmatch(
            r'codex-gpt-current|gpt-[A-Za-z0-9._-]+|o[134](?:-[A-Za-z0-9._-]+)?',
            row['reviewer_model'], re.I,
        ):
            continue
        try:
            receipt = json.loads(row['receipt_json'])
            final = receipt['rounds'][-1]
            if final['verdict'] != 'approved' or final['issues']:
                continue
            candidate = final['candidate']
            for section, body in candidate.items():
                if section.startswith('daily_'):
                    result[section[6:]].append(body)
                elif section == 'daily':
                    # Receipts predating a stored target-date cannot prove
                    # which day's equal body was reviewed. Do not guess.
                    target = receipt.get('publication_context', {}).get('target_date')
                    if target:
                        result[target].append(body)
        except (KeyError, TypeError, ValueError, IndexError):
            continue
    return result


def main():
    settings.configure()
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date()
    start = dt.date(2026, 9, 12)
    out = Path('output') / ('incremental_full_audit_' + today.strftime('%Y%m%d'))
    out.mkdir(parents=True, exist_ok=True)
    conn = db.connect_database()
    cases = []
    try:
        with conn.cursor() as cur:
            cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
            cur.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
            cur.execute("SELECT patient_id FROM icu_daily_archive WHERE origin <> 'docx' "
                        "UNION SELECT patient_id FROM icu_disease_summary WHERE origin <> 'docx' "
                        "UNION SELECT DISTINCT patient_id FROM patient_info WHERE date >= %s AND date < %s",
                        (start, today))
            patients = sorted(r['patient_id'] for r in cur.fetchall())
        for offset in range(0, len(patients), 80):
            batch = patients[offset:offset+80]
            marks = ','.join(['%s'] * len(batch))
            with conn.cursor() as cur:
                cur.execute(f'SELECT * FROM icu_disease_summary WHERE patient_id IN ({marks})', batch)
                summaries = {r['patient_id']: r for r in cur.fetchall()}
                cur.execute(f'SELECT * FROM icu_daily_archive WHERE patient_id IN ({marks}) ORDER BY archive_date', batch)
                daily = collections.defaultdict(list)
                for row in cur.fetchall():
                    daily[row['patient_id']].append(row)
                cur.execute(f'SELECT patient_id,DATE(date) day FROM patient_info WHERE patient_id IN ({marks}) '
                            'AND date >= %s AND date < %s GROUP BY patient_id,DATE(date)', [*batch,start,today])
                source_dates = collections.defaultdict(set)
                for row in cur.fetchall():
                    source_dates[row['patient_id']].add(str(row['day'])[:10])
                cur.execute(f'SELECT * FROM {gate.TABLE} WHERE patient_id IN ({marks})', batch)
                receipts = collections.defaultdict(list)
                for row in cur.fetchall():
                    receipts[row['patient_id']].append(row)
            for pid in batch:
                summary = summaries.get(pid)
                rows = daily[pid]
                incremental = [r for r in rows if r['origin'] != 'docx']
                dates = [str(r['archive_date'])[:10] for r in rows]
                flags = []
                if not summary:
                    flags.append('missing_summary')
                if len(set(dates)) != len(dates):
                    flags.append('duplicate_daily_dates')
                if any(any(not str(r.get(k) or '').strip() for k in gate.DAILY_FIELDS) for r in incremental):
                    flags.append('empty_incremental_daily_field')
                generated = {str(r['archive_date'])[:10] for r in rows if r['generation_status'] == 'generated'}
                gaps = sorted(source_dates[pid] - generated)
                if gaps:
                    flags.append('source_day_not_generated')
                approved_summary = False
                if summary:
                    candidate = {'chapter5': {k: str(summary.get(k) or '') for k in gate.FIELDS}}
                    digest = db.daily_set_sha256(rows)
                    flags.extend(gate.local_gate(candidate, flexible=has_modular_review(summary, digest, receipts[pid])))
                    if any(not value.strip() for value in candidate['chapter5'].values()):
                        flags.append('empty_chapter5_field')
                    line_dates = re.findall(r'(?m)^(\d{4}-\d{2}-\d{2})\s*[:：]', summary['post_transfer_condition'])
                    if line_dates != dates:
                        flags.append('daily_short_summary_date_mismatch')
                    if dates and str(summary.get('summary_through_date'))[:10] != dates[-1]:
                        flags.append('summary_cutoff_mismatch')
                    if summary.get('daily_set_sha256') != digest:
                        flags.append('daily_set_hash_mismatch')
                    approved_summary = any(
                        r['publication_sha256'] == gate.fingerprint(summary)
                        and r['daily_set_sha256'] == digest and r['standard_version'] == gate.VERSION
                        for r in receipts[pid]
                    )
                daily_approved = matching_daily_approvals(receipts[pid])
                approved_days = sum(any(
                    all(body.get(k) == row.get(k) for k in gate.DAILY_FIELDS)
                    for body in daily_approved[str(row['archive_date'])[:10]]
                ) for row in incremental)
                cases.append({
                    'patient_ref': sync.patient_log_reference(pid),
                    'incremental_daily_rows': len(incremental),
                    'daily_rows_current_body_with_gpt_receipt': approved_days,
                    'summary_current_version_with_gpt_receipt': approved_summary,
                    'incremental_models': dict(collections.Counter(r['model_name'] for r in incremental)),
                    'incremental_statuses': dict(collections.Counter(r['generation_status'] for r in incremental)),
                    'source_patient_days_in_window': len(source_dates[pid]),
                    'source_days_not_generated': gaps,
                    'incremental_date_first': str(incremental[0]['archive_date'])[:10] if incremental else None,
                    'incremental_date_last': str(incremental[-1]['archive_date'])[:10] if incremental else None,
                    'screening_flags': sorted(set(flags)),
                    'semantic_review_completed_this_run': False,
                })
            print(f'census {len(cases)}/{len(patients)}', flush=True)
    finally:
        conn.rollback()
        conn.close()
    result = {
        'read_only_database': True, 'source_window_start': str(start),
        'through_date': str(today-dt.timedelta(days=1)), 'patients': len(cases),
        'patients_with_incremental_daily_rows': sum(bool(r['incremental_daily_rows']) for r in cases),
        'incremental_daily_rows': sum(r['incremental_daily_rows'] for r in cases),
        'incremental_daily_rows_with_gpt_receipt': sum(r['daily_rows_current_body_with_gpt_receipt'] for r in cases),
        'current_summaries_with_gpt_receipt': sum(r['summary_current_version_with_gpt_receipt'] for r in cases),
        'source_patient_days_not_generated': sum(len(r['source_days_not_generated']) for r in cases),
        'patients_with_screening_flags': sum(bool(r['screening_flags']) for r in cases),
        'screening_flag_counts': dict(collections.Counter(f for r in cases for f in r['screening_flags'])),
        'note': 'Complete scoped inventory and rule screening, NOT per-case GPT semantic approval. No database content modified.',
    }
    (out/'cases_anonymous.json').write_text(json.dumps(cases,ensure_ascii=False,indent=2),encoding='utf-8')
    (out/'audit_summary.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(result,ensure_ascii=True), flush=True)


if __name__ == '__main__':
    main()

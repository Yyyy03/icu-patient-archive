"""Compare reviewed target-day inputs with the current patient_info snapshot."""

from collections import Counter
import datetime as dt
import json
import re

import gpt_publication_gate as gate
import patient_archive_db as db
import sync_patient_archives_db as sync


SIGNATURE_VERSION = 'target-day-input-v1'
PREPARED_PREFIX = '目标日整理输入，引用事实须回到原始资料：'
# Only strip locations emitted by the target-day formatter. Clinical timestamps,
# original text, record order and the underlying evidence remain bound separately.
LAB_LOCATION = re.compile(r'^row-\d+:checkout\[\d+:\d+\] ', re.MULTILINE)
FIELD_LOCATIONS = re.compile(
    r'^原始记录 row-\d+:(?:doctor_advice|inspection_visit|operation_record)'
    r'(?:, row-\d+:(?:doctor_advice|inspection_visit|operation_record))* ', re.MULTILINE,
)


def prepared_input(day, facts, identifiers):
    return {'source_id': 'prepared_day_facts', 'text': PREPARED_PREFIX +
            sync.build_daily_messages(day, facts, identifiers)[-1]['content']}


def signature(sources):
    prepared = next(value['text'] for value in sources if value['source_id'] == 'prepared_day_facts')
    if not prepared.startswith(PREPARED_PREFIX):
        raise ValueError('Unrecognized target-day input')
    start = prepared.index('\n<clinical_data>\n') + len('\n<clinical_data>\n')
    end = prepared.rindex('\n</clinical_data>')
    facts = json.loads(prepared[start:end])
    if set(facts) != set(sync.DAILY_JSON_KEYS):
        raise ValueError('Incomplete target-day input')
    facts['abnormal_labs_summary'] = LAB_LOCATION.sub('', facts['abnormal_labs_summary'])
    for field in ('orders_execution', 'rounds_record', 'progress_record'):
        facts[field] = FIELD_LOCATIONS.sub('', facts[field])
    original = [(source['source_id'].split(':', 1)[0], source['text']) for source in sources
                if source['source_id'].startswith(('raw:', 'raw_crossday:'))]
    if not any(kind == 'raw' for kind, _ in original):
        raise ValueError('Target-day original source missing')
    return gate.source_hash({'version': SIGNATURE_VERSION, 'original': original, 'facts': facts})


def current_signature(patient_id, day, raw):
    facts, _, identifiers = sync.build_preprocessed_daily_facts(patient_id, day, raw)
    master = sync.archive.extract_patient_master(raw, [], patient_id)
    evidence_ids = [patient_id, master.get('姓名', ''), master.get('住院号', '')]
    sources = gate.incremental_evidence(raw, [], evidence_ids, None, [day],
                                        source_contract=sync.DAILY_SOURCE_CONTRACT)
    return signature([*sources, prepared_input(day, facts, identifiers)])


def legacy_signature(queue, row):
    """Recover the baseline only from the original packet hash in a DB receipt."""
    reference = sync.patient_log_reference(row['patient_id'])
    for path in queue.glob(reference + '_*.json'):
        try:
            packet = json.loads(path.read_text('utf-8'))
            for status in ('pending_current_chatgpt', 'pending_deepseek_review'):
                if gate.source_hash({**packet, 'status': status}) == row['packet_sha256']:
                    return signature(packet['sources'])
        except (OSError, ValueError, KeyError, TypeError, StopIteration):
            continue
    return None


def plan(connection, start, end, queue, *, patient_scope=None):
    """Return new work and aggregate evidence without changing source or archive.

    Restrict comparison to current-contract daily publications whose archive
    still matches their source version. For older formats without a recoverable
    baseline, an entire patient-history hash cannot establish a day correction.
    """
    stats = Counter(eligible_days=0, unchanged_days=0, detected_days=0,
                    missing_target_days=0, unavailable_baselines=0)
    corrections = {}
    with connection.cursor() as cur:
        cur.execute(f"""
            SELECT a.patient_id,a.archive_date,a.source_sha256,a.content_sha256,
                   JSON_UNQUOTE(JSON_EXTRACT(r.receipt_json,'$.packet_sha256')) packet_sha256,
                   JSON_UNQUOTE(JSON_EXTRACT(r.receipt_json,'$.correction_baseline.version')) baseline_version,
                   JSON_UNQUOTE(JSON_EXTRACT(r.receipt_json,'$.correction_baseline.source_sha256')) baseline_hash,
                   JSON_UNQUOTE(JSON_EXTRACT(r.receipt_json,'$.correction_baseline.daily_content_sha256')) baseline_content
            FROM {gate.TABLE} r
            JOIN icu_daily_archive a ON a.patient_id=r.patient_id
              AND a.archive_date=JSON_UNQUOTE(JSON_EXTRACT(r.receipt_json,'$.publication_context.target_date'))
              AND a.source_sha256=JSON_UNQUOTE(JSON_EXTRACT(r.receipt_json,'$.publication_context.source_rows_sha256'))
              AND a.model_name=JSON_UNQUOTE(JSON_EXTRACT(r.receipt_json,'$.publication_context.daily_generator_model'))
              AND a.prompt_version=JSON_UNQUOTE(JSON_EXTRACT(r.receipt_json,'$.publication_context.daily_prompt_version'))
            WHERE r.standard_version=%s AND a.generation_status='generated'
              AND JSON_UNQUOTE(JSON_EXTRACT(r.receipt_json,'$.publication_context.kind'))='daily'
              AND JSON_UNQUOTE(JSON_EXTRACT(r.receipt_json,'$.publication_context.source_contract'))=%s
              AND a.archive_date BETWEEN %s AND %s
            ORDER BY r.id DESC
        """, (gate.DEEPSEEK_VERSION, sync.DAILY_SOURCE_CONTRACT, start, end))
        baselines = {}
        for row in cur.fetchall():
            # Restrict the expensive full-history reads by chart, never by date.
            if patient_scope is not None and row['patient_id'] not in patient_scope:
                continue
            if row['baseline_content'] and row['baseline_content'] != row['content_sha256']:
                continue
            baselines.setdefault(row['patient_id'], {}).setdefault(row['archive_date'], row)

    patients = list(baselines)
    for offset in range(0, len(patients), 25):
        chunk = patients[offset:offset + 25]
        histories = {}
        for row in sync.fetch_patient_history_rows(connection, chunk):
            histories.setdefault(row['patient_id'], []).append(row)
        for pid in chunk:
            raw = histories.get(pid, [])
            snapshot_hash = sync.source_rows_sha256(raw)
            source_days = {row.get('date', '')[:10] for row in raw}
            for day, baseline in baselines[pid].items():
                stats['eligible_days'] += 1
                if day.isoformat() not in source_days:
                    stats['missing_target_days'] += 1
                    continue
                if snapshot_hash == baseline['source_sha256']:
                    stats['unchanged_days'] += 1
                    continue
                prior = (baseline['baseline_hash'] if baseline['baseline_version'] == SIGNATURE_VERSION
                         else legacy_signature(queue, baseline) if not baseline['baseline_version'] else None)
                if not prior:
                    stats['unavailable_baselines'] += 1
                elif current_signature(pid, day, raw) == prior:
                    stats['unchanged_days'] += 1
                else:
                    stats['detected_days'] += 1
                    corrections.setdefault(pid, []).append(day)
    return corrections, dict(stats)


def merge(pending, corrections):
    for pid, days in corrections.items():
        pending[pid] = sorted(set(pending.get(pid, ())) | set(days))


def has_unresolved(stats):
    return bool(stats.get('missing_target_days') or stats.get('unavailable_baselines'))

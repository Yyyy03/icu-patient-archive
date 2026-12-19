"""Read-only reproducible audit of 200 stored patient records; anonymous output."""
import collections
import datetime as dt
import hashlib
import json
from pathlib import Path
import random
import re

import backfill_patient_archives_db as settings
import patient_archive_db as db
import sync_patient_archives_db as sync
import compare_deepseek_five_cases as blind
import regenerate_deepseek_fifth_chapters as qc

OUT = Path('output/database_audit_200_20261020')


def main():
    settings.configure()
    # Audit adaptation only: postoperative D1 is not ICU D1.  Do not change
    # production generation rules or any persisted clinical contents here.
    qc.RELATIVE_DAY_RE = re.compile(r'(?<![A-Za-z0-9])ICU\s*D(?P<day>-?\d+)(?!\d)')
    OUT.mkdir(parents=True, exist_ok=True)
    conn = db.connect_database()
    with conn.cursor() as cur:
        cur.execute('SELECT patient_id FROM icu_disease_summary ORDER BY patient_id')
        population = [r['patient_id'] for r in cur.fetchall()]
        cur.execute('SELECT origin,model_name,generation_status,COUNT(*) n FROM icu_disease_summary GROUP BY origin,model_name,generation_status')
        provenance = cur.fetchall()
    selected = random.Random(20261020).sample(population, 200)
    cases = []
    for index, pid in enumerate(selected, 1):
        summary = db.fetch_disease_summary(conn, pid)
        daily = db.fetch_patient_daily_archives(conn, pid)
        raw = sync.fetch_patient_history_rows(conn, [pid])
        dates = [str(r['archive_date'])[:10] for r in daily]
        tokens = {pid}
        path_text = str(summary.get('source_docx', '')).replace('\\', '/')
        parts = Path(path_text).stem.split('_')
        if len(parts) > 1 and len(parts[1]) >= 2:
            tokens.add(parts[1])
        if raw:
            master = sync.archive.extract_patient_master(raw, [], pid)
            tokens.update(v for k in ('姓名', '住院号') if (v := master.get(k, '')) and len(v) >= 2)
        anchor = dt.date.fromisoformat(dates[0]) if dates else dt.date(2000, 1, 1)
        safe = lambda value: blind.anonymize_text(str(value or ''), tokens, anchor)
        anonymous_daily = blind._anonymized_daily_rows(
            [{**r, 'archive_date': str(r['archive_date'])[:10]} for r in daily], tokens, anchor,
        ) if daily else []
        context = {'daily_archives': anonymous_daily, 'transfer_or_pre_icu_source': ''}
        allowed = {int(m.group('day')) for m in qc.RELATIVE_DAY_RE.finditer(json.dumps(context,ensure_ascii=False,default=str))}
        prepared = qc.PreparedCase(qc.ArchiveTask(Path('anonymous'),Path('anonymous'),'database',f'C{index:03d}'),context,anchor,allowed,0,True)
        condition = str(summary.get('post_transfer_condition') or '')
        exam = str(summary.get('transfer_exam_results') or '')
        relative = {'post_transfer_condition': safe(condition), 'transfer_exam_results': safe(exam)}
        old_issues = qc.validate_summary_quality(prepared, relative) if daily else ['missing_daily_archive']
        # Daily lines were explicitly requested later.  Apply the old narrative
        # length limit to the integrated summary, not to the appended daily log.
        lines = [line.strip() for line in condition.splitlines() if line.strip()]
        daily_lines = [line for line in lines if re.match(r'^\d{4}-\d{2}-\d{2}\s*[:：]',line)]
        narrative = '\n'.join(line for line in lines if line not in daily_lines)
        issues = [x for x in old_issues if not x.startswith('condition_summary_too_long:')]
        limits = qc.quality_character_limits(prepared)
        if len(safe(narrative)) > limits['post_transfer_condition']:
            issues.append('integrated_summary_too_long')
        structural = []
        if not daily: structural.append('no_daily_archive')
        if len(dates) != len(set(dates)): structural.append('duplicate_daily_dates')
        if any(not str(summary.get(k) or '').strip() for k in ('transfer_before_or_reason','post_transfer_condition','transfer_exam_results')):
            structural.append('empty_summary_field')
        through = str(summary.get('summary_through_date') or '')[:10]
        if dates and through != dates[-1]: structural.append('summary_cutoff_mismatch')
        line_dates = [line[:10] for line in daily_lines]
        if line_dates != dates: structural.append('daily_short_summary_date_mismatch')
        for row in daily:
            if any(not str(row.get(k) or '').strip() for k in sync.DAILY_JSON_KEYS):
                structural.append('empty_daily_block'); break
        if summary.get('daily_set_sha256') and summary['daily_set_sha256'] != db.daily_set_sha256(daily):
            structural.append('daily_set_hash_mismatch')
        source_dates = {str(r.get('date') or '')[:10] for r in raw if str(r.get('date') or '')[:10] <= (dates[-1] if dates else '')}
        gaps = sorted(source_dates - set(dates))
        if gaps: structural.append('source_date_gap')
        ledger = qc.build_quality_ledger(prepared)
        # Readable de-identified evidence: all mandatory event facts, full
        # stored chapter five and final-day daily blocks.  No raw identifiers.
        evidence = {
            'case': f'C{index:03d}', 'patient_ref': sync.patient_log_reference(pid),
            'daily_count': len(daily), 'source_rows': len(raw),
            'summary_origin': summary.get('origin'), 'summary_model': summary.get('model_name'),
            'generation_status': summary.get('generation_status'),
            'structural_issues': sorted(set(structural)), 'qc_flags': sorted(set(issues)),
            'required_facts': ledger['required_facts'],
            'summary_narrative': safe(narrative), 'condition_full':safe(condition),
            'transfer_reason':safe(summary.get('transfer_before_or_reason')),
            'important_exams': safe(exam),
            'final_daily_evidence': anonymous_daily[-2:],
            'source_gaps_count':len(gaps),
            'daily_origins': dict(collections.Counter(r.get('origin','') for r in daily)),
        }
        cases.append(evidence)
        if index % 25 == 0: print('audited',index,flush=True)
    conn.rollback()
    conn.close()
    counts = collections.Counter(flag.split(':')[0] for r in cases for flag in r['qc_flags'])
    structure = collections.Counter(flag for r in cases for flag in r['structural_issues'])
    result = {'seed':20261020,'population':len(population),'sample_size':200,
              'daily_rows_reviewed':sum(r['daily_count'] for r in cases),
              'structural_flag_cases':sum(bool(r['structural_issues']) for r in cases),
              'qc_flag_cases':sum(bool(r['qc_flags']) for r in cases),
              'structural_counts':dict(structure),'qc_counts':dict(counts),
              'sample_summary_models':dict(collections.Counter(r['summary_model'] for r in cases)),
              'population_provenance':provenance,
              'read_only':True,'independent_chatgpt_per_case_verification_proven':False}
    (OUT/'cases_anonymous.json').write_text(json.dumps(cases,ensure_ascii=False,indent=2,default=str),encoding='utf-8')
    (OUT/'audit_summary.json').write_text(json.dumps(result,ensure_ascii=False,indent=2,default=str),encoding='utf-8')
    print(json.dumps(result,ensure_ascii=True,default=str),flush=True)


if __name__ == '__main__':
    main()

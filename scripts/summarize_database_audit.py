"""Aggregate confirmed observations separately from heuristic QC alerts."""
from collections import Counter
import json
from pathlib import Path
import re

ROOT = Path('output/database_audit_200_20261020')
rows = json.loads((ROOT/'cases_anonymous.json').read_text(encoding='utf-8'))
categories = {
    'new_exam_section_uses_legacy_nursing_template': [r['case'] for r in rows if r['summary_model'] and r['important_exams'].startswith('护理单首组')],
    'ungrammatical_trend_replacement': [r['case'] for r in rows if re.search(r'趋于仍需严密监护',r['condition_full'])],
    'daily_lines_still_use_focus_problem_label': [r['case'] for r in rows if re.search(r'重点问题[:：]',r['condition_full'])],
    'narrative_exceeds_previous_length_limit': [r['case'] for r in rows if 'integrated_summary_too_long' in r['qc_flags']],
    'exam_exceeds_previous_length_limit': [r['case'] for r in rows if any(f.startswith('exam_summary_too_long:') for f in r['qc_flags'])],
    'summary_without_daily_or_patient_info_source': [r['case'] for r in rows if not r['daily_count'] and not r['source_rows']],
    'death_followed_by_later_treatment_unresolved': ['C017'],
    'head_ct_assigned_lung_findings': ['C017'],
    'urine_ph_mixed_with_blood_gas_ph': ['C099'],
    'platelet_value_unit_concatenation': ['C099'],
    'future_source_date_copied_without_warning': ['C163'],
}
confirmed = set().union(*(set(v) for k,v in categories.items() if k != 'summary_without_daily_or_patient_info_source'))
summary = {'confirmed_content_or_style_issue_cases':len(confirmed), 'confirmed_issue_case_ids':sorted(confirmed),
           'categories':{k:{'count':len(v),'cases':v} for k,v in categories.items()},
           'non_date_qc_alert_cases':sum(any(not f.startswith('summary_uses_unknown_day:') for f in r['qc_flags']) for r in rows),
           'important_note':'This is a rule-based audit of 200 records with targeted source review by ChatGPT, not independent clinical sign-off or full semantic verification of every sentence.'}
(ROOT/'adjudicated_findings.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
table = ['# 200例逐例规则筛查索引','', '规则告警不是临床不合格判定；已确认问题见主报告。病例编号匿名。','',
         '| 病例 | 每日档案数 | 当前摘要来源 | 规则告警条数 | 已确认内容/风格问题 |','|---|---:|---|---:|---|']
for row in rows:
    label = row['summary_model'] or 'Word导入（模型字段空）'
    table.append(f"| {row['case']} | {row['daily_count']} | {label} | {len(row['qc_flags'])} | {'有' if row['case'] in confirmed else '本轮未确认，不能视为终审通过'} |")
(ROOT/'200例筛查索引.md').write_text('\n'.join(table)+'\n',encoding='utf-8')
print(json.dumps(summary,ensure_ascii=False))

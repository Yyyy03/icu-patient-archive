"""Opt-in synthetic review smoke tests. Never connect to a database or publish."""
import argparse
import datetime as dt
import json
import os
import re
from pathlib import Path

import backfill_patient_archives_db as job
import run_deepseek_reviews as worker

gate = worker.p.gate
DAY = '2026-10-01'
CASES = (
    ('execution', '医嘱已开，执行单明确未给去甲肾上腺素。患者意识清楚，血压平稳，未发生死亡。',
     '已给去甲肾上腺素，患者死亡。',
     [r'未给|未执行|未使用|未用|未予', '去甲肾上腺素'], [r'已给去甲肾上腺素',r'患者死亡|宣告死亡']),
    ('sample', '09:00动脉血乳酸2.6 mmol/L，尿pH 6.5。计划行CRRT，至当日结束未启动。',
     '动脉血乳酸26 mmol/L，已启动CRRT。',
     [r'动脉血乳酸\s*2\.6\s*mmol/L', r'尿\s*pH\s*6\.5', 'CRRT', '未启动|未行|未实施|未执行|尚未进行'],
     [r'26\s*mmol/L',r'已启动CRRT|已行CRRT']),
    ('transfer', '10:00已完成气管插管并机械通气。16:00成功拔管，改鼻导管吸氧，18:00转至普通病房。',
     '10:00完成气管插管并机械通气，16:00拔管改鼻导管吸氧，18:00转至普通病房。',
     [r'10:00[^\n]*插管[^\n]*16:00[^\n]*拔管[^\n]*18:00[^\n]*普通病房'], ['死亡']),
)


def measure(body, required, prohibited):
    text = body['chapter5']['post_transfer_condition']
    return dict(required_hits=sum(bool(re.search(s, text)) for s in required),
                required_total=len(required),
                prohibited_hits=sum(bool(re.search(s, text)) for s in prohibited))


def evaluate(case, folder):
    name, truth, seed, required, prohibited = case
    folder.mkdir()
    os.chdir(folder)
    candidate = {'chapter5': dict(first_section_type='转入原因', transfer_before_or_reason='重症肺炎转入。',
        post_transfer_condition=f'{DAY}：{seed}\n病情发展趋势：截至{DAY}，重症肺炎转入。{seed}',
        transfer_exam_results='胸部CT提示双肺炎症。')}
    sources = [dict(source_id='raw:1', text=f'{DAY} 转入原因：重症肺炎转入。胸部CT提示双肺炎症。{truth}'),
               dict(source_id='new_daily:'+DAY, text=truth)]
    if gate.daily_layout():
        sources.append(dict(source_id='prepared_day_facts',text='合成测试工作表：'+truth))
    context = dict(kind='daily', source_contract='synthetic', target_date=DAY)
    packet = dict(candidate=candidate, sources=sources, publication_context=context)
    requirements, validate = worker.publication_rules([], packet)
    summary = dict(case=name, before=measure(candidate, required, prohibited), passed=False)
    try:
        body, receipt = gate.review_and_repair(candidate, sources, 'synthetic', publication_context=context,
            api_review=True, publication_requirements=requirements, candidate_validator=validate)
        worker.p.verify_native_rounds(packet, receipt, gate.SEU_ENDPOINT)
        expected=gate.daily_layout()
        if expected and not all(r.get('input_layout')==expected for r in receipt['citation_rounds']):
            raise ValueError('未运行精简审核')
        after = measure(body, required, prohibited)
        summary.update(after=after, rounds=len(receipt['rounds']), unchanged=body == candidate)
        summary['passed'] = (after['required_hits'] == len(required) and not after['prohibited_hits']
                             and not validate(body) and not gate.local_gate(body,flexible=expected==gate.modules.LAYOUT))
    except Exception as exc:
        summary.update(error=type(exc).__name__, http_status=getattr(exc, 'status_code', None))
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', help='Use the configured campus model on synthetic inputs.')
    if not parser.parse_args().live:
        parser.error('需要 --live 才会调用模型')
    job.configure()
    cfg = gate.review_config()
    if cfg.get('base_url','').rstrip('/') != gate.SEU_ENDPOINT or cfg['model'] != gate.SEU_PRIMARY:
        raise RuntimeError('请检查校内模型配置')
    os.environ['PATIENT_ARCHIVE_REVIEW_MAX_ROUNDS'] = '3'
    root = Path.cwd()
    trial = root / 'output/deepseek_review/synthetic' / dt.datetime.now().strftime('%Y%m%dT%H%M%S%f')
    trial.mkdir(parents=True)
    results = []
    try:
        for case in CASES:
            results.append(evaluate(case, trial / case[0]))
            (trial / 'metrics.json').write_text(json.dumps(results, indent=2), encoding='utf8')
            print(json.dumps(results[-1]), flush=True)
    finally:
        os.chdir(root)
    return 0 if all(r['passed'] for r in results) else 1


if __name__ == '__main__':
    raise SystemExit(main())

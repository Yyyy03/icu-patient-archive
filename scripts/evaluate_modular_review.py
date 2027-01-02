"""Reproduce paired review inputs or time isolated campus-only reviews. Never publish."""
import argparse
import copy
import datetime as dt
import json
import os
from pathlib import Path
import re
import time

import run_deepseek_reviews as worker
import backfill_patient_archives_db as job

gate = worker.p.gate
BASE = 'daily_without_worksheet_v1'
FIRST = 'independent_assessment_and_revision'
ROOT = Path('output/deepseek_review')


def read(path):
    return json.loads(path.read_text('utf8'))


def size(data):
    return len(json.dumps(data, ensure_ascii=False, separators=(',', ':')))


def recent(end, limit):
    """Most recent initial request per patient-day, matching frozen packet required."""
    found = {}
    attempts = ROOT/'attempts.json'
    ledger = read(attempts) if attempts.exists() else {}
    held = worker.source_holds(ledger) | worker.readback_holds(ledger)
    cutoff = end.astimezone(dt.timezone.utc)
    low = (cutoff - dt.timedelta(days=2)).strftime('%Y%m%dT%H%M%S%fZ')
    high = cutoff.strftime('%Y%m%dT%H%M%S%fZ')
    logs = []
    for path in (ROOT/'wire').glob('*.json'):
        parts = re.fullmatch(r'([0-9a-f]{12})_(\d{8}T\d{12}Z)_\d+\.json', path.name)
        if parts and low <= parts[2] < high:
            logs.append((parts[2], parts[1], path))
    for stamp, ref, path in sorted(logs, reverse=True):
        if ref in held:
            continue
        wire = read(path)
        if (wire['base_url'].rstrip('/') != gate.SEU_ENDPOINT
                or wire['parameters']['model'] != gate.SEU_PRIMARY
                or wire['response']['model'] != gate.SEU_PRIMARY):
            continue
        q = json.loads(wire['messages'][-1]['content'])
        key = (ref, q.get('target_date'))
        if (key in found or q.get('input_layout') != BASE or q.get('review_phase') != FIRST
                or not key[1] or set(q['candidate']) != {'chapter5'}):
            continue
        for file in Path('output/gpt_review_queue').glob(ref+'_*.json'):
            packet = read(file)
            ctx = packet.get('publication_context', {})
            if (ctx.get('kind') != 'daily' or ctx.get('target_date') != key[1]
                    or packet.get('patient_ref') != ref or packet.get('candidate') != q['candidate']
                    or ctx.get('source_contract') != worker.p.sync.DAILY_SOURCE_CONTRACT):
                continue
            # Same frozen, redacted evidence already submitted to the same campus model.
            try:
                ev = worker.frozen_review_sources(packet, ref)
            except gate.ReviewRejected:
                continue
            segments, _ = gate.source_citations.build(ev)
            if gate.compact_segments(ev, ctx, segments) != q['sources']:
                continue
            if re.search(r'(?i)ZY\d{6,}|(?<!\d)1[3-9]\d{9}(?!\d)|\d{17}[\dxX]|(?:姓名|病历号|住院号)\s*[:：]\s*[\w]{2,}',
                         json.dumps(wire['messages'], ensure_ascii=False)):
                continue
            found[key] = (packet, wire, q, stamp)
            break
        if len(found) == limit:
            break
    return list(found.values())


def compare(case):
    packet, wire, q, _ = case
    parts = q['sources']
    payload = copy.deepcopy(q)
    before = payload['candidate']
    rules = q['publication_requirements']
    old = gate.edit_budget(before, rules)
    new = gate.edit_budget(before, rules, flexible=True)
    payload.pop('over_limit_fields', None)
    if new:
        payload['over_limit_fields'] = new
    other = [i for i in q['local_issues'] if i not in gate.local_gate(before)]
    payload['local_issues'] = gate.local_gate(before, flexible=True) + other
    system = gate.prepare_grouped_input(payload, parts, gate.modules.LAYOUT)
    messages = [dict(role='system', content=system+gate.DAILY_CONTEXT_NOTE),
                dict(role='user', content=json.dumps(payload, ensure_ascii=False, separators=(',', ':')))]
    if ([(sid,cid,t) for sid, spans in payload['sources'].items() for cid,t in spans.items()]
            != [(p['original_source_id'], p['citation_id'], p['text']) for p in parts]
            or payload['candidate'] != packet['candidate']):
        raise ValueError('changed source or draft')
    slices = list(gate.modules.windows(parts))
    expected = {p['citation_id'] for p in parts
                if p['original_source_id'].startswith(('raw:', 'raw_crossday:', 'new_daily:'))}
    if {p['citation_id'] for _,window in slices for p in window} != expected:
        raise ValueError('incomplete module coverage')
    row = dict(old_chars=size(wire['messages']), new_chars=size(messages),
               before_old=bool(old), before_new=bool(new), windows=len(slices),
               groups=len({name for name,_ in slices}), max_payload=max(size(w) for _,w in slices))
    try:
        reply = gate.parse_review_response(wire['response']['choices'][0]['message']['content'])
        after = reply['candidate']
        row.update(after_old=bool(gate.edit_budget(after, rules)),
                   after_new=bool(gate.edit_budget(after, rules, flexible=True)),
                   old_revise=reply['verdict']=='revise', unchanged=after == before,
                   exam_growth=gate.chapter_lengths(after)[3]-gate.chapter_lengths(before)[3])
    except (gate.ReviewRejected, ValueError, TypeError, KeyError, IndexError):
        row['unreadable'] = True
    return row


def offline(cases):
    rows = [compare(c) for c in cases]
    totals = {k:sum(r.get(k,0) for r in rows) for k in
              ('old_chars','new_chars','before_old','before_new','after_old','after_new',
               'old_revise','windows','unreadable','exam_growth')}
    totals.update(all_modules=sum(r['groups']==3 for r in rows),
                  verified_inputs=len(rows), max_window=max(r['max_payload'] for r in rows),
                  change_pct=round(100*(totals['new_chars']/totals['old_chars']-1),2),
                  shorter=sum(r['new_chars']<r['old_chars'] for r in rows),
                  fixed_size_only=sum(r.get('after_old') and not r['after_new']
                                      for r in rows if not r.get('unreadable')))
    return dict(totals=totals, per_input=rows)


def live(case, folder, mode):
    packet, wire, q, _ = case
    initial = q['candidate']
    requirements = q['publication_requirements']
    before = [dict(archive_date=d) for d in requirements['expected_archive_dates']]
    _, validator = worker.publication_rules(before, packet)
    folder.mkdir()
    original = Path.cwd()
    setting = 'PATIENT_ARCHIVE_CONCISE_REVIEW'
    old = os.environ.get(setting)
    os.environ[setting] = mode
    start = time.monotonic()
    result = dict(mode=mode, passed=False)
    try:
        os.chdir(folder)
        cfg = gate.review_config()
        if (cfg.get('backend') != 'deepseek_api' or cfg['base_url'].rstrip('/') != gate.SEU_ENDPOINT
                or cfg['model'] != gate.SEU_PRIMARY or wire['parameters'] != gate.review_request_parameters(cfg)):
            raise ValueError('incompatible model configuration')
        final, proof = gate.review_and_repair(initial, packet['sources'], 'shadow',
            publication_context=packet['publication_context'], api_review=True,
            candidate_validator=validator, publication_requirements=requirements)
        worker.p.verify_native_rounds(packet, proof, gate.SEU_ENDPOINT)
        layouts = [r.get('input_layout') for r in proof['citation_rounds']]
        expected = {'modular': {gate.modules.LAYOUT}, 'original': {BASE},
                    'modular_retry': {BASE, gate.modules.LAYOUT}}[mode]
        if (len(proof['rounds']) < 2 or proof['rounds'][-1]['candidate'] != final
                or proof['rounds'][-1]['verdict'] != 'approved' or validator(final)
                or gate.local_gate(final, flexible=layouts[-1] == gate.modules.LAYOUT)
                or not set(layouts).issubset(expected)):
            raise ValueError('verification failed')
        result.update(passed=True, layouts=layouts, verified_rounds=len(proof['rounds']),
                      exam_chars=gate.chapter_lengths(final)[3], trend_chars=gate.chapter_lengths(final)[2])
    except Exception as exc:
        result.update(error=type(exc).__name__, status=getattr(exc, 'status_code', None))
    finally:
        result['seconds'] = round(time.monotonic()-start, 2)
        os.chdir(original)
        if old is None:
            os.environ.pop(setting, None)
        else:
            os.environ[setting] = old
    outputs = [read(path) for path in sorted((folder/ROOT/'wire').glob('*.json'))]
    result['responses'] = len(outputs)
    for key in ('prompt_tokens','completion_tokens'):
        values = [(w['response'].get('usage') or {}).get(key) for w in outputs]
        result[key] = sum(values) if values and None not in values else None
    return result


def probe(case, folder):
    """Compare plain vs separate module probes with identical final input and no verdict."""
    import httpx
    import trial_segment_review as trial
    cfg = gate.review_config()
    if (cfg.get('backend') != 'deepseek_api' or cfg['base_url'].rstrip('/') != trial.ENDPOINT
            or cfg['model'] != trial.PRIMARY or trial.ENDPOINT != gate.SEU_ENDPOINT):
        raise ValueError('incompatible route')
    data = case[2]
    parts, draft = data['sources'], data['candidate']
    target = data['target_date']
    lines = [s for s in draft['chapter5']['post_transfer_condition'].splitlines() if s.startswith(target)]
    if len(lines) != 1:
        raise ValueError('missing target date')
    folder.mkdir()
    report = dict(complete=False, published=False)
    with httpx.Client(trust_env=False, headers={'Authorization':'Bearer '+cfg['api_key']},
                      timeout=httpx.Timeout(325, connect=15)) as client:
        run = trial.Trial(client,folder)
        try:
            control = run.check('whole',parts,draft,[])
            report['control_calls'] = len(run.calls)
            hints = []
            for name,window in gate.modules.windows(parts):
                focus = dict(module=name, target_date=target, day_line=lines[0])
                hints += run.check('segment',window,focus,[])
            final = run.check('whole',parts,draft,hints)
            report.update(complete=True, plain_flags=len(control), final_flags=len(final),
                          hint_count=len(hints))
        except Exception as exc:
            report['error'] = type(exc).__name__
        report['calls'] = run.calls
    (folder/'summary.json').write_text(json.dumps(report,indent=2), encoding='utf8')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--before', type=dt.datetime.fromisoformat, required=True)
    parser.add_argument('--limit', type=int, default=30)
    parser.add_argument('--live', type=int, default=0, help='Number of shortest frozen inputs to time')
    parser.add_argument('--probe', action='store_true', help='Time module calls on one frozen campus case')
    parser.add_argument('--adaptive', action='store_true', help='Use the service policy starting with a normal first review')
    parser.add_argument('--paired', action='store_true', help='Also rerun the original protocol')
    args = parser.parse_args()
    if args.before.tzinfo is None or not 0 <= args.live <= args.limit <= 100 or not args.limit:
        parser.error('Use a timezone-aware cutoff and a positive batch size, at most 100')
    if args.live or args.probe:
        job.configure()
    cases = recent(args.before, args.limit)
    if len(cases) != args.limit:
        raise SystemExit(f'Only {len(cases)} eligible frozen requests')
    folder = ROOT/'modular_pilot'/dt.datetime.now().strftime('%Y%m%dT%H%M%S%f')
    folder.mkdir(parents=True)
    report = dict(before=args.before.isoformat(), count=len(cases), live=[], replay=offline(cases),
                  module_version=gate.modules.LAYOUT, published=False)
    print(json.dumps(report['replay']['totals']),flush=True)
    def save():
        (folder/'metrics.json').write_text(json.dumps(report, indent=2), encoding='utf8')
    save()
    print(folder.as_posix(), flush=True)
    if args.probe:
        report['probe'] = probe(min(cases, key=lambda c:size(c[1]['messages'])), folder/'probe')
        save()
        if not report['probe']['complete']:
            return 2
    for i, case in enumerate(sorted(cases, key=lambda c:size(c[1]['messages']))[:args.live]):
        modes = ['modular_retry' if args.adaptive else 'modular']
        if args.paired:
            modes.append('original')
        for mode in (modes[::-1] if i%2 else modes):
            item = live(case, folder/f'{i+1}_{mode}', mode)
            item['sample'] = i+1
            report['live'].append(item)
            save()
            print(json.dumps(item), flush=True)
            if item.get('status') in (429,502,503,504) or item.get('error') in ('APIConnectionError','APITimeoutError'):
                return 2
    return 0 if all(r['passed'] for r in report['live']) else 1


if __name__ == '__main__':
    raise SystemExit(main())

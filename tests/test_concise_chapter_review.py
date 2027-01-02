import copy
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import openai
import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import gpt_publication_gate as gate
import publish_gpt_review as pub
import sync_patient_archives_db as sync

protocol=gate.concise
DAY='2026-12-20'
FIELD='post_transfer_condition'
BODY={'chapter5':dict(first_section_type='转入原因',transfer_before_or_reason='术后观察。',
        post_transfer_condition=DAY+'：已启动CRRT。\n病情发展趋势：截至'+DAY+'，术后观察。',
        transfer_exam_results='检查未记录。')}
PATCH=dict(field=FIELD,old='已启动CRRT',new='计划CRRT，未启动')


def reply(candidate,edits):
    body=copy.deepcopy(candidate)
    for patch in edits:
        body['chapter5'][patch['field']]=body['chapter5'][patch['field']].replace(patch['old'],patch['new'])
    return dict(candidate=body,
                verdict='revise' if edits else 'approved',issues=['计划误写成执行'] if edits else [],
                coverage={'chapter5.'+k:['C000001'] for k in gate.FIELDS})


@pytest.mark.parametrize('raw,claim',[
    ('未给去甲肾上腺素','已给去甲肾上腺素'),
    ('未发生死亡','患者死亡'),
    ('计划行CRRT，至当日结束未启动','已启动CRRT')])
def test_explicit_contradictions_even_when_approved(raw,claim):
    cand=copy.deepcopy(BODY)
    cand['chapter5'][FIELD]=DAY+'：'+claim
    ev=[dict(source_id='raw:1',text=raw)]
    ctx=dict(source_contract='test',target_date=DAY,kind='daily')
    result=dict(candidate=cand,verdict='approved',coverage={'chapter5.'+FIELD:[dict(source_id='raw:1')]})
    with pytest.raises(gate.ReviewRejected):
        gate.check_daily_source_coverage(result,ctx,ev)
    cand['chapter5'][FIELD]=DAY+'：'+raw
    gate.check_daily_source_coverage(result,ctx,ev)


@pytest.mark.parametrize('separator',[',','、','，',', '])
def test_unambiguous_model_selected_ids(separator):
    ids=['C000001','C000002']
    native=dict(coverage={'a':separator.join(ids)})
    ev=[dict(source_id='raw:1',text='合成记录'),dict(source_id='raw:2',text='另一时点')]
    _,lookup=gate.source_citations.build(ev)
    expanded,proof=gate.expand_review(native,protocol.LAYOUT,lookup,ev)
    assert [x['quote'] for x in expanded['coverage']['a']]==['合成记录','另一时点']
    assert all(x['native_encoding']=='explicit_id_text' for x in proof)
    assert native['coverage']['a']==separator.join(ids)
    for value in ['C000003','C000001-C000002','C000001,','推测C000001','C000001 无依据']:
        with pytest.raises(gate.ReviewRejected):
            gate.expand_review(dict(coverage={'a':value}),protocol.LAYOUT,lookup,ev)


@pytest.fixture
def example(tmp_path,monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('PATIENT_ARCHIVE_CONCISE_REVIEW','grouped')
    monkeypatch.setattr(gate,'review_config',lambda:dict(base_url=gate.SEU_ENDPOINT,
        backend='deepseek_api',model=gate.SEU_PRIMARY,api_key='offline'))
    ctx=dict(kind='daily',target_date=DAY,source_contract='synthetic')
    sources=[dict(source_id=k,text=t) for k,t in [
        ('raw:1','术后观察。检查未记录。计划CRRT，未启动。'+'合成记录。'*250),
        ('raw_crossday:1','跨日标本记录。'),('new_daily:'+DAY,'计划CRRT，未启动。'),
        ('previous_chapter5','原稿中保留的既往病史。'),('prepared_day_facts','重复工作表。')]]
    packet=dict(candidate=BODY,sources=sources,publication_context=ctx)
    seen=[]
    def run(answers):
        def create(messages,**kwargs):
            q=json.loads(messages[-1]['content'])
            seen.append(q)
            action=answers.pop(0)
            result=action(q) if callable(action) else reply(q['candidate'],action)
            msg=dict(content=json.dumps(result),refusal=None)
            return NS(choices=[NS(message=NS(**msg),finish_reason='stop')],
                model_dump=lambda **kw:dict(model=gate.SEU_PRIMARY,choices=[dict(message=msg,finish_reason='stop')]))
        monkeypatch.setattr(openai,'OpenAI',lambda **kw:NS(chat=NS(completions=NS(create=create)),close=lambda:None))
        return gate.review_and_repair(BODY,sources,'test',publication_context=ctx,api_review=True)
    return packet,seen,run


def test_replay_full_sources_without_offsets(example):
    packet,seen,run=example
    final,receipt=run([[PATCH],[]])
    assert len(seen)==2 and seen[1]['candidate']==final
    assert seen[0]['candidate']!=seen[1]['candidate']
    assert all(b['input_layout']==protocol.LAYOUT for b in receipt['citation_rounds'])
    for q in seen:
        assert {k:''.join(x.values()) for k,x in q['sources'].items()}=={
            x['source_id']:x['text'] for x in packet['sources'] if x['source_id']!='prepared_day_facts'}
    pub.verify_native_rounds(packet,receipt,gate.SEU_ENDPOINT)
    binding=receipt['citation_rounds'][1]
    path=Path(binding['native_wire_file'])
    wire=json.loads(path.read_text('utf8'))
    for key in ('target_date','sources','candidate'):
        req=copy.deepcopy(seen[1])
        if key=='sources':
            req[key]['raw:1']=dict(reversed(list(req[key]['raw:1'].items())))
        else:
            req[key]='different'
        wire['messages'][1]['content']=json.dumps(req)
        path.write_text(json.dumps(wire),encoding='utf8')
        binding['native_wire_sha256']=hashlib.sha256(path.read_bytes()).hexdigest()
        with pytest.raises(gate.ReviewRejected):
            pub.verify_native_rounds(packet,receipt,gate.SEU_ENDPOINT)


def test_unmodified_still_needs_two_calls(example):
    packet,seen,run=example
    packet['sources'][0]['text']='已启动CRRT，检查未记录。'
    body,receipt=run([[],[]])
    assert body==BODY and len(seen)==2
    assert seen[-1]['review_phase']=='independent_exact_draft_recheck'
    pub.verify_native_rounds(packet,receipt,gate.SEU_ENDPOINT)


def test_grouped_full_text_final_check(example,monkeypatch):
    packet,seen,run=example
    monkeypatch.setenv('PATIENT_ARCHIVE_CONCISE_REVIEW','grouped')
    def model(q):
        result=reply(q['candidate'],[])
        result['candidate']=copy.deepcopy(q['candidate'])
        if len(seen)==1:
            result.update(verdict='revise',issues=['未执行'])
            chapter=result['candidate']['chapter5']
            chapter[FIELD]=chapter[FIELD].replace(PATCH['old'],PATCH['new'])
        return result
    body,receipt=run([model,model])
    assert len(seen)==2 and seen[-1]['candidate']==body
    assert all(q['input_layout']==protocol.LAYOUT for q in seen)
    assert receipt['rounds'][-1]['candidate']==body
    pub.verify_native_rounds(packet,receipt,gate.SEU_ENDPOINT)
    with pytest.raises(gate.ReviewRejected):
        gate.expand_review({'coverage':{'x':[{'source_id':'raw:1','quote':'合成记录'}]}},
                           protocol.LAYOUT,{},packet['sources'])


def test_derived_only_approval_and_blocked_cannot_publish(example):
    _,seen,run=example
    def derived(q):
        result=reply(q['candidate'],[])
        result['coverage']['chapter5.'+FIELD]=list(q['sources']['new_daily:'+DAY])
        return result
    with pytest.raises(gate.ReviewRejected,match='待核'):
        run([derived,lambda q:dict(reply(BODY,[]),verdict='blocked',issues=['冲突'])])
    assert len(seen)==2 and '原始病历' in str(seen[1]['local_issues'])
    assert not Path('output/gpt_review_receipts').exists()


def test_v7_frozen_draft_compatible():
    cfg=sync.ModelConfig('base','key','model',30,2,1,100,100,1000)
    digest=sync.daily_generation_configuration(cfg,feedback_version='validator-feedback-v7')
    assert digest=='d87719d01a9dc829daab5d25f2275dd71a3716b33ed16fda5ff60e09b396214b'
    assert digest in sync.reusable_generation_hashes(cfg)
    assert digest!=sync.daily_generation_configuration(cfg)


def test_preserve_duplicate_measurements_and_cross_midnight_specimens():
    h='2026-12-20 23:58:01 动脉血'
    result=sync.group_adjacent(f'{h} 钠 142mmol/L；{h} 乳酸 2.6mmol/L；{h} 乳酸 2.6mmol/L；'
        '2026-12-20 23:58:01 静脉血 乳酸 3.1mmol/L；2026-12-21 00:01:01 动脉血 乳酸 2.2mmol/L。',lab=True)
    assert result==(h+'：钠 142mmol/L、乳酸 2.6mmol/L、乳酸 2.6mmol/L；'
        '2026-12-20 23:58:01 静脉血 乳酸 3.1mmol/L；2026-12-21 00:01:01 动脉血 乳酸 2.2mmol/L。')
    assert sync.group_adjacent(result,lab=True)==result


def test_separate_doses_and_nonexecution():
    repeated='执行生理盐水10ml静脉冲管'
    suffix='；12:00 执行生理盐水5ml静脉冲管；13:00 未执行生理盐水5ml静脉冲管。'
    result=sync.group_adjacent(f'08:00 {repeated}；09:00 {repeated}'+suffix,lab=False)
    assert result=='08:00、09:00 各时点均记录：'+repeated+suffix
    for sep in ['；00:01 ','；08:00 ','\n09:00 ','；次日01:00 ']:
        unchanged='08:00 '+repeated+sep+repeated
        assert sync.group_adjacent(unchanged,lab=False)==unchanged


@pytest.mark.parametrize("raw,claim", [
    ("08:00未启动CRRT；16:00已启动CRRT", "16:00已启动CRRT"),
    ("08:00未给去甲肾上腺素。12:00已给去甲肾上腺素", "12:00已给去甲肾上腺素"),
    ("未发生死亡", "告知患者死亡风险"),
    ("未发生死亡", "未宣告死亡"),
])
def test_preserve_changes_and_negative_context(raw, claim):
    cand=copy.deepcopy(BODY)
    cand['chapter5'][FIELD]=DAY+'：'+claim
    assert protocol.critical_conflicts(cand,DAY,[dict(source_id='raw:1',text=raw)])==[]


def test_object_citation_preserves_encoding():
    ev=[dict(source_id='raw:1',text='原始记录示例')]
    _,lookup=gate.source_citations.build(ev)
    native=dict(coverage={'a':[{'citation_id':'C000001'}]})
    result,proof=gate.expand_review(native,protocol.LAYOUT,lookup,ev)
    assert proof[0]['native_encoding']=='id_object'
    assert result['coverage']['a']==[dict(source_id='raw:1',quote='原始记录示例')]
    native['coverage']['a'][0]['quote']='任意引文'
    with pytest.raises(gate.ReviewRejected):
        gate.expand_review(native,protocol.LAYOUT,lookup,ev)


def test_format_fallback_checks_original(monkeypatch):
    key='abnormal_labs_summary'
    original='08:00 血清 钠 140mmol/L；08:00 血清 钾 4mmol/L。'
    grouped=sync.group_adjacent(original,lab=True)
    assert grouped!=original
    monkeypatch.setattr(sync,'daily_generation_messages',lambda *a:[((key,),[])])
    monkeypatch.setattr(sync,'call_json_model',lambda *a,**kw:{key:original})
    logs=[]
    def check(values,*a,**kwargs):
        logs.append(values[key])
        if values[key]!=original or len(logs)>2:
            raise sync.ModelOutputError('标本对应不明')
        return values
    monkeypatch.setattr(sync,'validate_daily_model_output',check)
    cfg=NS(max_input_chars=24000,daily_max_tokens=2000)
    assert sync.generate_daily_sections(None,cfg,None,{},[])=={key:original}
    assert logs==[grouped,original]
    with pytest.raises(sync.ModelOutputError):
        sync.generate_daily_sections(None,cfg,None,{},[])
    assert logs==[grouped,original]*2


def test_grouped_only_on_retry_by_default(monkeypatch):
    monkeypatch.delenv('PATIENT_ARCHIVE_CONCISE_REVIEW',raising=False)
    assert gate.daily_layout() is None
    token=gate.repeat_review.set(True)
    try:
        assert gate.daily_layout()==protocol.LAYOUT
        monkeypatch.setenv('PATIENT_ARCHIVE_CONCISE_REVIEW','0')
        assert gate.daily_layout() is None
    finally:
        gate.repeat_review.reset(token)


def test_retry_replays_each_saved_layout_then_reviews_grouped(example,monkeypatch):
    import httpx
    monkeypatch.delenv('PATIENT_ARCHIVE_CONCISE_REVIEW',raising=False)
    packet,seen,run=example
    def interrupt(_):
        raise openai.APIConnectionError(request=httpx.Request('POST','https://example.invalid'))
    with pytest.raises(openai.APIConnectionError):
        run([[PATCH],interrupt])
    legacy='daily_without_worksheet_v1'
    assert [q['input_layout'] for q in seen]==[legacy,legacy]
    # A new trial starts with a saved v1 revision, then loses the connection
    # after a fresh v2 edit. Neither saved edit counts as an approval.
    edit=dict(field=FIELD,old='计划CRRT，未启动',new='计划行CRRT，当日未启动')
    token=gate.repeat_review.set(True)
    try:
        with pytest.raises(openai.APIConnectionError):
            run([[edit],interrupt])
    finally:
        gate.repeat_review.reset(token)
    assert [q['input_layout'] for q in seen[2:]]==[protocol.LAYOUT]*2
    assert seen[2]['candidate']==seen[1]['candidate']
    assert seen[2]['review_phase']=='independent_exact_draft_recheck'
    final,receipt=run([[]])
    assert len(seen)==5 and seen[-1]['candidate']==seen[-2]['candidate']==final
    assert [r['verdict'] for r in receipt['rounds']]==['revise','revise','approved']
    assert [r['input_layout'] for r in receipt['citation_rounds']]==[legacy,protocol.LAYOUT,protocol.LAYOUT]
    pub.verify_native_rounds(packet,receipt,gate.SEU_ENDPOINT)
    tampered=copy.deepcopy(receipt)
    tampered['citation_rounds'][0]['input_layout']=protocol.LAYOUT
    with pytest.raises(gate.ReviewRejected):
        pub.verify_native_rounds(packet,tampered,gate.SEU_ENDPOINT)

def test_module_ranges_windows_and_coverage():
    def encoded(fields):
        return json.dumps(fields, ensure_ascii=False)
    fields={'doctor_advice':'有引号 "checkout": 和转义\n'*50,
            'checkout':{'unit':'mmol/L', 'a':['}']}, 'monitor':'片段'*500,
            'operation_record':'手术。'*90, 'extra':'其他。'}
    ev=[dict(source_id='raw:1',text=encoded(fields)),
        dict(source_id='raw_crossday:1',text='跨夜'),
        dict(source_id='new_daily:'+DAY,text='草稿：'+encoded({'orders_execution':'医嘱'})),
        dict(source_id='previous_chapter5',text='旧版')]
    m=gate.modules
    ranges=m.field_ranges(ev[0]['text'])
    assert [x[2] for x in ranges]==['orders','measurements','measurements','course','course']
    assert m.field_ranges('unparsed')==m.field_ranges('{"unfinished":')==[]
    assert m.field_ranges('{"a":1}尾部还有其他资料')==[]
    parts,_=gate.source_citations.build(ev)
    by_module=m.by_module(parts)
    assert any(p['original_source_id'].startswith('new_daily:') for p in by_module['orders'])
    assert any(p['text']=='跨夜' for p in by_module['measurements'])
    assert all(not p['original_source_id'].startswith('previous') for v in by_module.values() for p in v)
    assert any(p in by_module['orders'] for p in by_module['measurements'])
    windows=list(m.windows(parts,900))
    assert all(len(json.dumps(w,ensure_ascii=False,separators=(',',':')))<=900 for _,w in windows)
    for name,spans in by_module.items():
        assert list(dict.fromkeys(p['citation_id'] for k,w in windows if k==name for p in w))==[
            p['citation_id'] for p in spans]
    with pytest.raises(ValueError):
        list(m.windows(parts,10))


def test_module_proof_and_flexible_length(example,monkeypatch):
    packet,seen,run=example
    monkeypatch.setenv('PATIENT_ARCHIVE_CONCISE_REVIEW','modular')
    monkeypatch.setitem(BODY['chapter5'],'transfer_exam_results','检查。'*640)
    assert gate.local_gate(BODY)==['exams_too_long']
    assert not gate.local_gate(BODY,flexible=True)
    assert gate.chapter_limits(13,flexible=True)==(2200,2000)
    assert gate.chapter_limits(14,flexible=True)==(3200,2600)
    final,receipt=run([[PATCH],[]])
    assert seen[-1]['candidate']==final and len(seen)==2
    for req in seen:
        assert req['input_layout']==gate.modules.LAYOUT and 'over_limit_fields' not in req
        assert req['max_chars']=={'trend':2200,'transfer_exam_results':2000}
        assert req['module_index']['measurements']
        assert req['sources']['previous_chapter5']
    pub.verify_native_rounds(packet,receipt,gate.SEU_ENDPOINT)
    binding=receipt['citation_rounds'][-1]
    path=Path(binding['native_wire_file'])
    original=json.loads(path.read_text('utf8'))
    for key in ('module_index','max_chars','required_coverage_keys','prompt','target_date','sources'):
        wire=copy.deepcopy(original)
        if key=='prompt':
            wire['messages'][0]['content']+='覆盖审核规则'
        else:
            q=copy.deepcopy(seen[-1])
            del q[key]
            wire['messages'][1]['content']=json.dumps(q)
        path.write_text(json.dumps(wire),encoding='utf8')
        binding['native_wire_sha256']=hashlib.sha256(path.read_bytes()).hexdigest()
        with pytest.raises(gate.ReviewRejected):
            pub.verify_native_rounds(packet,receipt,gate.SEU_ENDPOINT)


def test_module_no_whitespace_churn(example,monkeypatch):
    _,seen,run=example
    monkeypatch.setenv('PATIENT_ARCHIVE_CONCISE_REVIEW','modular')
    edit=dict(field=FIELD,old='术后',new='术 后')
    with pytest.raises(gate.ReviewRejected,match='无有效修订'):
        run([[edit],[edit]])
    assert len(seen)==2 and seen[-1]['candidate']==BODY
    assert not gate.modules.ineffective({'chapter5':{'k':'剂量1 2'}},{'chapter5':{'k':'剂量12'}})


def test_module_never_approve_over_limit_or_drop_lines(example,monkeypatch):
    packet,seen,run=example
    monkeypatch.setenv('PATIENT_ARCHIVE_CONCISE_REVIEW','modular')
    packet['sources'][0]['text']='已启动CRRT。'
    monkeypatch.setitem(BODY['chapter5'],'transfer_exam_results','检'*2001)
    with pytest.raises(gate.ReviewRejected):
        run([[],[],[]])
    assert len(seen)==3
    assert all(q['over_limit_fields']['transfer_exam_results']['minimum_reduction']==1 for q in seen)
    assert all(q['candidate']==BODY for q in seen)


def test_census_matches_exact_daily_receipt():
    import audit_incremental_publications as audit
    summary=BODY['chapter5']
    r=dict(publication_context=dict(kind='daily',source_contract='frozen'),
           rounds=[dict(verdict='revise'),dict(verdict='approved')],
           citation_rounds=[{},dict(input_layout=gate.modules.LAYOUT)])
    row=dict(publication_sha256=gate.fingerprint(summary),daily_set_sha256='abc',
             standard_version=gate.DEEPSEEK_VERSION,receipt_json=json.dumps(r))
    assert audit.has_modular_review(summary,'abc',[row])
    assert not audit.has_modular_review(summary,'def',[row])
    for key in row:
        assert not audit.has_modular_review(summary,'abc',[{**row,key:'unknown'}])


def test_modular_corrects_changed_approval_and_requires_final_reread(example,monkeypatch):
    packet,seen,run=example
    monkeypatch.setenv('PATIENT_ARCHIVE_CONCISE_REVIEW','modular')
    def incorrect(q):
        return dict(reply(q['candidate'],[PATCH]),verdict='approved',issues=[])
    final,proof=run([incorrect,[PATCH],[]])
    assert len(proof['rounds'])==2 and seen[1]['candidate']==BODY
    assert '上次批准时修改了' in str(seen[1]['local_issues'])
    assert seen[2]['candidate']==final and final!=BODY
    pub.verify_native_rounds(packet,proof,gate.SEU_ENDPOINT)


def test_modular_replay_keeps_legacy_chain_and_active_budget(example,monkeypatch):
    import httpx
    packet,seen,run=example
    def interrupt(_):
        raise openai.APIConnectionError(request=httpx.Request('POST','https://example.invalid'))
    monkeypatch.setenv('PATIENT_ARCHIVE_CONCISE_REVIEW','original')
    monkeypatch.setitem(BODY['chapter5'],'transfer_exam_results','检'*1720)
    with pytest.raises(openai.APIConnectionError):
        run([[PATCH],interrupt])
    monkeypatch.setenv('PATIENT_ARCHIVE_CONCISE_REVIEW','modular_retry')
    token=gate.repeat_review.set(True)
    try:
        final,proof=run([[]])
    finally:
        gate.repeat_review.reset(token)
    assert len(seen)==3 and seen[-1]['candidate']==seen[1]['candidate']==final
    assert seen[1]['over_limit_fields'] and 'over_limit_fields' not in seen[-1]
    assert not seen[-1]['local_issues']
    assert [r['input_layout'] for r in proof['citation_rounds']]==[
        'daily_without_worksheet_v1',gate.modules.LAYOUT]
    pub.verify_native_rounds(packet,proof,gate.SEU_ENDPOINT)


def test_disabled_trial_never_replays_its_cached_edit(example,monkeypatch):
    import httpx
    _,seen,run=example
    def interrupt(_):
        raise openai.APIConnectionError(request=httpx.Request('POST','https://example.invalid'))
    monkeypatch.setenv('PATIENT_ARCHIVE_CONCISE_REVIEW','modular')
    with pytest.raises(openai.APIConnectionError):
        run([[PATCH],interrupt])
    monkeypatch.setenv('PATIENT_ARCHIVE_CONCISE_REVIEW','original')
    run([[PATCH],[]])
    assert seen[2]['candidate']==BODY
    assert all(r['input_layout']=='daily_without_worksheet_v1' for r in seen[2:])


def test_overflow_from_first_revision_switches_only_next_recheck(example,monkeypatch):
    packet,seen,run=example
    monkeypatch.setenv('PATIENT_ARCHIVE_CONCISE_REVIEW','modular_retry')
    patch=dict(field='transfer_exam_results',old='检查未记录。',new='检'*1720)
    final,proof=run([[PATCH,patch],[]])
    assert [r['input_layout'] for r in seen]==['daily_without_worksheet_v1',gate.modules.LAYOUT]
    assert seen[-1]['candidate']==final
    assert seen[-1]['local_issues']==[] and 'over_limit_fields' not in seen[-1]
    assert seen[-1]['review_phase']=='independent_exact_draft_recheck'
    pub.verify_native_rounds(packet,proof,gate.SEU_ENDPOINT)


def test_ordinary_edit_keeps_original_review(example,monkeypatch):
    _,seen,run=example
    monkeypatch.setenv('PATIENT_ARCHIVE_CONCISE_REVIEW','modular_retry')
    run([[PATCH],[]])
    assert all(q['input_layout']=='daily_without_worksheet_v1' for q in seen)


def test_offline_pilot_preserves_input_and_counts_only_length(example,monkeypatch):
    import evaluate_modular_review as trial
    packet,seen,run=example
    monkeypatch.setenv('PATIENT_ARCHIVE_CONCISE_REVIEW','original')
    _,proof=run([[PATCH],[]])
    wire=json.loads(Path(proof['citation_rounds'][0]['native_wire_file']).read_text('utf8'))
    copy_before=copy.deepcopy(seen[0])
    stats=trial.offline([(packet,wire,seen[0],None)])
    assert seen[0]==copy_before
    assert stats['totals']['verified_inputs']==stats['totals']['old_revise']==1
    assert stats['totals']['fixed_size_only']==0
    assert 'passed' not in stats['per_input'][0]

"""Incremental review safety and transport regression tests, no real credentials."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import httpx
import openai
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import gpt_publication_gate as gate


def draft(text):
    return {'chapter5': dict(post_transfer_condition=text, transfer_exam_results='exam')}


def reply(q, edit=None, verdict=None):
    return dict(verdict=verdict or ('revise' if edit else 'approved'),
                issues=['纠正目标日执行状态'] if edit else [],
                candidate=draft(edit) if edit else q['candidate'],
                coverage={k:[dict(citation_id='C000001')]
                          for k in q['response_contract']['required_coverage_keys']})


@pytest.fixture
def review(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('PATIENT_ARCHIVE_REVIEW_MAX_ROUNDS','2')
    cfg=dict(model='offline', api_key='test', base_url='https://example.invalid', backend='deepseek_api')
    monkeypatch.setattr(gate,'review_config',lambda:cfg)
    seen=[]
    def run(edits, real=False, source='source evidence'):
        def request(messages,**kwargs):
            q=json.loads(messages[-1]['content'])
            seen.append(q)
            action=edits.pop(0)
            result=action(q) if callable(action) else reply(q,action)
            if not real:
                return result
            msg=dict(content=json.dumps(result),refusal=None)
            return NS(choices=[NS(message=NS(**msg),finish_reason='stop')],
                      model_dump=lambda **kw:dict(choices=[dict(message=msg,finish_reason='stop')]))
        if real:
            monkeypatch.setattr(openai,'OpenAI',lambda **kw:NS(chat=NS(completions=NS(create=request)),close=lambda:None))
        return gate.review_and_repair(draft('initial'),[dict(source_id='raw:1',text=source)],'test',
            publication_context=dict(kind='daily',source_contract='test',target_date='2026-01-01'),
            api_review=True, requester=None if real else request, citation_ids=True)
    return run,seen


def test_last_edit_gets_fresh_review_and_prior_issue_context(review):
    run,seen=review
    body,receipt=run(['corrected','precise',None])
    assert len(receipt['rounds'])==3 and body==draft('precise')
    assert seen[-1]['candidate']==body and seen[-1]['target_date']=='2026-01-01'
    assert seen[-1]['previous_review_issues']==['纠正目标日执行状态']
    assert seen[-1]['changed_fields']==['post_transfer_condition']
    assert seen[-1]['review_phase']=='independent_exact_draft_recheck'


def test_protocol_retry_does_not_replace_final_check(review):
    run,seen=review
    body,receipt=run([lambda q:{'verdict':'revise'}, 'corrected','precise',None])
    assert len(seen)==4 and len(receipt['rounds'])==3
    assert seen[1]['local_issues'] and body==draft('precise')


def test_malformed_blocked_never_reconsidered_as_approval(review):
    run,seen=review
    with pytest.raises(gate.ReviewRejected,match='待核'):
        run([lambda q:{'verdict':'blocked'}, None])
    assert len(seen)==1


@pytest.mark.parametrize('edits', [['initial','initial'],['B','initial'],['B','C','B']])
def test_repeated_noop_and_reversal_stop_without_receipts(review,edits):
    run,_=review
    with pytest.raises(gate.ReviewRejected):
        run(edits)
    assert not Path('output/gpt_review_receipts').exists()


@pytest.mark.parametrize('change',[False,True])
def test_exhausted_edits_resume_without_spending_new_rounds(review,change):
    run,seen=review
    with pytest.raises(gate.ReviewRejected):
        run(['first','second','third'],real=True)
    seen.clear()
    body,receipt=run(['fresh',None] if change else [None],real=True,
                     source='source changed' if change else 'source evidence')
    assert seen[0]['candidate']==draft('initial' if change else 'third')
    assert len(seen)==(2 if change else 1)
    assert len(receipt['rounds'])==(2 if change else 4)
    assert body==draft('fresh' if change else 'third')


def test_oversize_revision_cannot_be_approved(review):
    run,seen=review
    def oversize(q):
        r=reply(q,'edit')
        r['candidate']['chapter5']['transfer_exam_results']='x'*1601
        return r
    with pytest.raises(gate.ReviewRejected):
        run([oversize,None])
    assert 'exams_too_long' in seen[-1]['local_issues']
    assert not Path('output/gpt_review_receipts').exists()


def test_failed_shortening_gets_measured_feedback_and_independent_recheck(review,monkeypatch):
    monkeypatch.setenv('PATIENT_ARCHIVE_REVIEW_MAX_ROUNDS','4')
    run,seen=review
    def large(q):
        r=reply(q,'corrected')
        r['candidate']['chapter5']['transfer_exam_results']='甲'*1732
        return r
    def noop(q):
        return dict(reply(q,verdict='revise'),issues=['缩短检查栏'])
    body,receipt=run([large,noop,'verified correction',None])
    assert seen[1]['over_limit_fields']==seen[2]['over_limit_fields']=={
        'transfer_exam_results':dict(actual=1732,limit=1600,minimum_reduction=132,suggested_size=1200)}
    assert any('逐字相同' in msg for msg in seen[2]['local_issues'])
    assert 'over_limit_fields' not in seen[-1] and seen[-1]['candidate']==body
    assert [r['verdict'] for r in receipt['rounds']]==['revise','revise','approved']


def test_first_pass_exam_headroom_tracks_expected_dates():
    candidate=draft('text')
    candidate['chapter5']['transfer_exam_results']='甲'*1600
    assert '净增最多0字符' in gate.length_guidance(candidate,{})
    assert '净增最多400字符' in gate.length_guidance(candidate,{'expected_archive_dates':list(range(14))})
    assert not gate.local_gate(candidate)


def test_gateway_redaction_and_backoff(tmp_path,monkeypatch):
    monkeypatch.chdir(tmp_path)
    response=httpx.Response(429,request=httpx.Request('POST','https://example.invalid'),
        headers={'Retry-After':'74','x-request-id':'SECRET','x-ratelimit-remaining-tokens':'11',
                 'x-ratelimit-remaining-requests':'SECRET','authorization':'SECRET'})
    exc=openai.RateLimitError('SECRET',response=response,body={'error':'too many requests SECRET'})
    def create(**kw):raise exc
    with pytest.raises(openai.RateLimitError):
        gate.gateway_request(create,[dict(content='SECRET')],{'model':'SECRET'})
    entry=next(tmp_path.rglob('*.jsonl')).read_text('utf8')
    assert 'SECRET' not in entry
    data=json.loads(entry)
    assert data['retry_after_s']==74 and data['limits']=={'x-ratelimit-remaining-tokens':'11'}
    assert data['signatures']==['too many requests'] and data['http_status']==429


def test_long_502_returns_to_dispatcher_without_immediate_duplicate(tmp_path,monkeypatch):
    monkeypatch.chdir(tmp_path)
    elapsed=[0]
    monkeypatch.setattr(gate.time,'monotonic',lambda:elapsed[0])
    calls=[]
    def create(**kw):
        calls.append(1)
        elapsed[0]+=300
        raise openai.InternalServerError('gateway',response=httpx.Response(502,
            request=httpx.Request('POST','https://example.invalid')),body=None)
    with pytest.raises(openai.InternalServerError):
        gate.gateway_request(create,[dict(content='test')],{})
    assert len(calls)==1


def test_noop_last_round_still_gets_independent_check(review):
    run,seen=review
    body,receipt=run(['first','first',None])
    assert len(seen)==3 and len(receipt['rounds'])==2 and body==draft('first')
    assert seen[-1]['local_issues'] and seen[-1]['candidate']==body


def test_feedback_on_overflow_uses_real_lengths():
    candidate=draft('a'*1900)
    candidate['chapter5']['transfer_exam_results']='b'*1700
    hints=gate.correction_guidance(candidate,{})
    assert len(hints)==2 and '减少500字符' in hints[0]
    assert len(candidate['chapter5']['transfer_exam_results'])==1700
    assert not gate.correction_guidance(candidate,{'expected_archive_dates':list(range(14))})


def test_slow_gateway_limit_is_bounded_and_recovers():
    from parallel_archive_service import adjust_limit
    assert adjust_limit(6,8,'SlowGateway','held_or_failed',130,0)==(4,130)
    assert adjust_limit(4,8,'SlowGateway','held_or_failed',131,130)==(4,130)
    assert adjust_limit(4,8,None,'published_verified',260,130)==(6,260)


def test_scoring_marks_injected_errors_and_keeps_the_control():
    import evaluate_incremental_review as evaluation
    for name,truth,seed,required,forbidden in evaluation.CASES:
        clean=evaluation.measure(draft(truth),required,forbidden)
        assert clean['required_hits']==len(required) and clean['prohibited_hits']==0
        initial=evaluation.measure(draft(seed),required,forbidden)
        assert bool(initial['prohibited_hits'])==(name!='transfer')


def test_protocol_invalid_round_replays_only_native_corrections(review):
    run,seen=review
    with pytest.raises(gate.ReviewRejected):
        run([lambda q:{'verdict':'revise'},'one','two','three'],real=True)
    seen.clear()
    body,receipt=run([None],real=True)
    assert len(seen)==1 and body==draft('three') and len(receipt['rounds'])==4

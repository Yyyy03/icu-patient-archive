import json
import sys
from pathlib import Path
from types import SimpleNamespace as NS
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock

import httpx
import openai
import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import gpt_publication_gate as gate


def test_gateway_short_requests_do_not_wait_for_long_ones():
    release=Event()
    ready=Event()
    lock=Lock()
    active=[]
    def slow(**kwargs):
        with lock:
            active.append(1)
            if len(active)==5:
                ready.set()
        assert release.wait(5)
    with ThreadPoolExecutor(7) as pool:
        jobs=[pool.submit(gate.gateway_request,slow,[dict(content='x'*100000)],{}) for _ in range(6)]
        try:
            assert ready.wait(3)
            short=pool.submit(gate.gateway_request,lambda **kw:'ok',[dict(content='x')],{})
            assert short.result(timeout=2)=='ok'
            assert len(active)==5
        finally:
            release.set()
        for job in jobs:
            job.result()


@pytest.mark.parametrize('tamper',[False,True])
def test_only_verified_edits_resume_after_gateway_failure(tmp_path,monkeypatch,tamper):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gate.time,'sleep',lambda _:None)
    cfg=dict(model='offline',api_key='test',base_url='https://example.invalid',backend='deepseek_api')
    monkeypatch.setattr(gate,'review_config',lambda:cfg)
    def draft(text):
        return {'chapter5':dict(post_transfer_condition=text,transfer_exam_results='exam')}
    calls=[]
    def create(messages,**kw):
        q=json.loads(messages[-1]['content'])
        calls.append(q['candidate'])
        if len(calls) in (2,3):
            raise openai.InternalServerError('gateway',response=httpx.Response(502,request=httpx.Request('POST',cfg['base_url'])),body=None)
        edit=q['candidate']==draft('original')
        result=dict(verdict='revise' if edit else 'approved',issues=['edit'] if edit else [],
                    candidate=draft('corrected'),coverage={k:[dict(citation_id='C000001')] for k in q['response_contract']['required_coverage_keys']})
        msg=dict(content=json.dumps(result),refusal=None)
        choice=dict(message=msg,finish_reason='stop')
        return NS(choices=[NS(message=NS(**msg),finish_reason='stop')],model_dump=lambda **kw:dict(choices=[choice]))
    monkeypatch.setattr(openai,'OpenAI',lambda **kw:NS(chat=NS(completions=NS(create=create)),close=lambda:None))
    def run():
        return gate.review_and_repair(draft('original'),[dict(source_id='raw:1',text='corrected exam record')],'test',
            publication_context=dict(kind='daily',source_contract='test'),api_review=True)
    with pytest.raises(openai.InternalServerError):
        run()
    assert len(calls)==3
    if tamper:
        next(Path('output/deepseek_review/wire').glob('*.json')).write_text('{}')
    body,receipt=run()
    assert body==draft('corrected')
    assert len(calls)==(5 if tamper else 4)
    assert calls[-1]==body
    assert [r['verdict'] for r in receipt['rounds']]==['revise','approved']
    assert len({r['native_wire_file'] for r in receipt['citation_rounds']})==2
    assert not list(Path('output/deepseek_review/resume').glob('*.json'))


def test_review_length_feedback_matches_gate():
    draft={'chapter5':dict(post_transfer_condition='a'*1801,transfer_exam_results='b'*1602)}
    assert gate.local_gate(draft)==['narrative_too_long','exams_too_long']
    hint=gate.length_guidance(draft,{})
    assert '超出1字符' in hint and '超出2字符' in hint
    draft['chapter5']['post_transfer_condition']='2026-12-01：记录\n'*14+'a'*1801
    assert gate.local_gate(draft)==[]
    assert '超出' not in gate.length_guidance(draft,{})

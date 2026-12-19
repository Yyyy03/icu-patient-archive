import copy
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest import mock

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import gpt_publication_gate as gate


def sample():
    candidate={'chapter5':{k:'原文未提供明确转入原因，待核。' for k in gate.FIELDS}}
    evidence=[{'source_id':'raw:00001','text':'原文未提供明确转入原因，待核。'}]
    coverage={f'chapter5.{key}':[{'source_id':'raw:00001','quote':'原文未提供明确转入原因'}] for key in gate.FIELDS}
    result={'verdict':'approved','issues':[],'candidate':copy.deepcopy(candidate),'coverage':coverage}
    return candidate,evidence,result


def test_without_api_defaults_to_pending_current_chatgpt(tmp_path,monkeypatch):
    monkeypatch.chdir(tmp_path)
    with mock.patch.dict(os.environ,{},clear=True):
        candidate,evidence,_=sample()
        with pytest.raises(gate.ReviewPending):gate.review_and_repair(candidate,evidence,'anonymous')
    packets=list((tmp_path/'output/gpt_review_queue').glob('*.json'))
    assert len(packets)==1
    assert json.loads(packets[0].read_text(encoding='utf-8'))['status']=='pending_current_chatgpt'
    assert not (tmp_path/'output/gpt_review_receipts').exists()


def test_non_gpt_api_cannot_be_used_as_reviewer():
    values={'PATIENT_ARCHIVE_REVIEW_BASE_URL':'https://example.invalid/v1',
            'PATIENT_ARCHIVE_REVIEW_API_KEY':'test','PATIENT_ARCHIVE_REVIEW_MODEL':'qwen3.8-27b'}
    with mock.patch.dict(os.environ,values,clear=True),pytest.raises(gate.ReviewUnavailable):gate.review_config()


def test_authorized_deepseek_requires_official_endpoint_and_model():
    values={'PATIENT_ARCHIVE_REVIEW_PROVIDER':'deepseek',
            'PATIENT_ARCHIVE_REVIEW_BASE_URL':'https://api.deepseek.com',
            'PATIENT_ARCHIVE_REVIEW_API_KEY':'test',
            'PATIENT_ARCHIVE_REVIEW_MODEL':'deepseek-flash'}
    with mock.patch.dict(os.environ,values,clear=True):
        assert gate.review_config()['backend']=='deepseek_api'
        os.environ['PATIENT_ARCHIVE_REVIEW_BASE_URL']='https://example.invalid'
        with pytest.raises(gate.ReviewUnavailable):gate.review_config()


def test_deepseek_requires_separate_exact_body_rereview(tmp_path,monkeypatch):
    monkeypatch.chdir(tmp_path)
    candidate,evidence,result=sample()
    cfg={'backend':'deepseek_api','model':'deepseek-flash'}
    request=mock.Mock(return_value=result)
    monkeypatch.setattr(gate,'review_config',lambda:cfg)
    value,receipt=gate.review_and_repair(candidate,evidence,'anonymous',requester=request)
    assert request.call_count==2
    assert len(receipt['rounds'])==2
    assert value==candidate
    assert receipt['reviewer_model']=='deepseek-flash'
    assert receipt['version']==gate.DEEPSEEK_VERSION


def test_deepseek_block_never_mints_approval(tmp_path,monkeypatch):
    monkeypatch.chdir(tmp_path)
    candidate,evidence,result=sample()
    result.update(verdict='blocked',issues=['unresolved source conflict'])
    monkeypatch.setattr(gate,'review_config',lambda:{'backend':'deepseek_api','model':'deepseek-flash'})
    with pytest.raises(gate.ReviewRejected):
        gate.review_and_repair(candidate,evidence,'anonymous',requester=lambda _:result)
    assert not (tmp_path/'output/gpt_review_receipts').exists()
    trace=list((tmp_path/'output/deepseek_review/traces').glob('*.json'))
    assert json.loads(trace[0].read_text('utf-8'))['rounds'][-1]['verdict']=='blocked'


def test_partial_api_config_does_not_silently_change_review_backend():
    with mock.patch.dict(os.environ,{'PATIENT_ARCHIVE_REVIEW_API_KEY':'test'},clear=True),pytest.raises(gate.ReviewUnavailable):gate.review_config()


def test_approval_cannot_modify_body():
    candidate,evidence,result=sample();result['candidate']['chapter5']['post_transfer_condition']='changed'
    with pytest.raises(gate.ReviewRejected):gate.check_response(result,candidate,evidence)


def test_approval_with_outstanding_issues_is_rejected():
    candidate,evidence,result=sample();result['issues']=['contradiction']
    with pytest.raises(gate.ReviewRejected):gate.check_response(result,candidate,evidence)


def test_citation_must_exist_in_the_original_source():
    candidate,evidence,result=sample();result['coverage']['chapter5.post_transfer_condition'][0]['quote']='invented source quote'
    with pytest.raises(gate.ReviewRejected):gate.check_response(result,candidate,evidence)


def test_all_sections_need_review_coverage():
    candidate,evidence,result=sample();result['coverage'].pop('chapter5.transfer_exam_results')
    with pytest.raises(gate.ReviewRejected):gate.check_response(result,candidate,evidence)


def test_revision_requires_a_fresh_approval(tmp_path,monkeypatch):
    monkeypatch.chdir(tmp_path)
    candidate,evidence,result=sample();revision=copy.deepcopy(result)
    revision.update(verdict='revise',issues=['fix language'])
    revision['candidate']['chapter5']['post_transfer_condition']='明确缺失，待核。'
    final=copy.deepcopy(revision);final.update(verdict='approved',issues=[])
    calls=[]
    def request(messages):
        calls.append(messages)
        return revision if len(calls)==1 else final
    with mock.patch.dict(os.environ,{},clear=True):
        value,receipt=gate.review_and_repair(candidate,evidence,'anonymous',requester=request)
    assert len(calls)==2 and len(receipt['rounds'])==2
    assert value==final['candidate']


def test_repeated_revision_never_creates_an_approval(tmp_path,monkeypatch):
    monkeypatch.chdir(tmp_path)
    candidate,evidence,result=sample();result.update(verdict='revise',issues=['still unresolved'])
    with mock.patch.dict(os.environ,{},clear=True),pytest.raises(gate.ReviewRejected):
        gate.review_and_repair(candidate,evidence,'anonymous',requester=lambda _:result)
    assert not (tmp_path/'output/gpt_review_receipts').exists()


def test_actual_content_fingerprint_includes_every_chapter_field():
    original={'patient_id':'test',**{key:'value' for key in gate.FIELDS}}
    for key in gate.FIELDS:
        modified={**original,key:'different'}
        assert gate.fingerprint(modified)!=gate.fingerprint(original)


def test_death_before_later_daily_treatment_is_not_publishable():
    candidate,_,_=sample()
    candidate['chapter5']['post_transfer_condition']='2026-09-01：死亡出科。\n2026-09-02：继续治疗。\n病情发展趋势：继续治疗。'
    assert 'death_before_later_clinical_days' in gate.local_gate(candidate)


def test_uncertain_source_date_needs_an_explicit_qualification():
    candidate,_,_=sample()
    candidate['chapter5']['transfer_exam_results']='2099-08-27心电图正常。'
    assert 'unqualified_future_date' in gate.local_gate(candidate)
    candidate['chapter5']['transfer_exam_results']='源记录日期2099-08-27与病程冲突，待核，不能确认检查日期。'
    assert 'unqualified_future_date' not in gate.local_gate(candidate)

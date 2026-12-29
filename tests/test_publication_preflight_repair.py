import copy
import datetime as dt
import json
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import gpt_publication_gate as gate
import publish_gpt_review as publisher
import run_deepseek_reviews as job

def test_actual_publication_format_is_checked_before_approval():
    packet={'publication_context':{'kind':'daily','target_date':'2026-11-16'},'sources':[{'text':'来源日期2026-11-16'}]}
    requirements,check=job.publication_rules([],packet)
    assert requirements['expected_archive_dates']==['2026-11-16']
    assert check({'chapter5':{'post_transfer_condition':'连贯总结，但缺少逐日行。'}})
    good='2026-11-16：继续监测。\n病情发展趋势：截至2026-11-16，继续监测。'
    assert not check({'chapter5':{'post_transfer_condition':good}})
    assert check({'chapter5':{'post_transfer_condition':' '+good}})

def test_format_invalid_approval_requires_model_revision_and_new_review(monkeypatch,tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gate,'review_config',lambda:{'backend':'deepseek_api','model':'deepseek-flash'})
    monkeypatch.setattr(gate,'local_gate',lambda _:[])
    candidate={'chapter5':{'field':'bad format'}};fixed={'chapter5':{'field':'valid format'}}
    coverage={'chapter5.field':[{'source_id':'raw','quote':'来源记载继续监测'}]}
    wrong={'verdict':'approved','issues':[],'candidate':candidate,'coverage':coverage}
    revise={'verdict':'revise','issues':['格式修订'],'candidate':fixed,'coverage':coverage}
    approved={'verdict':'approved','issues':[],'candidate':fixed,'coverage':coverage}
    requester=Mock(side_effect=[wrong,revise,approved])
    check=lambda body:[] if body==fixed else ['格式错误']
    result,receipt=gate.review_and_repair(candidate,[{'source_id':'raw','text':'来源记载继续监测。'}],
        'anonymous',requester=requester,api_review=True,candidate_validator=check,
        publication_requirements={'expected_archive_dates':['2026-11-16']})
    assert result==fixed and requester.call_count==3
    assert [r['verdict'] for r in receipt['rounds']]==['revise','approved']
    assert list((tmp_path/'output/deepseek_review/traces').glob('*_publication_invalid_*.json'))

def packet_and_rounds():
    candidate={'chapter5':{'field':'initial'}}
    revised={'chapter5':{'field':'revised'}}
    sources=[{'source_id':'raw','text':'来源记载继续监测。'}]
    coverage={'chapter5.field':[{'source_id':'raw','quote':'来源记载继续监测'}]}
    packet={'version':gate.VERSION,'candidate':candidate,'sources':sources,
        'candidate_sha256':gate.source_hash(candidate),'evidence_sha256':gate.source_hash(sources),'patient_ref':'anonymous'}
    rounds=[{'verdict':'approved','issues':[],'candidate':candidate,'coverage':coverage},
        {'verdict':'revise','issues':['独立复核发现应修订'],'candidate':revised,'coverage':coverage},
        {'verdict':'approved','issues':[],'candidate':revised,'coverage':coverage}]
    return packet,rounds

def test_deepseek_can_revoke_provisional_approval_but_final_body_must_be_approved(monkeypatch):
    packet,rounds=packet_and_rounds()
    monkeypatch.setattr(gate,'review_config',lambda:{'backend':'deepseek_api','model':'deepseek-flash'})
    monkeypatch.setattr(gate,'local_gate',lambda _:[])
    resolve=Mock(side_effect=LookupError('validated history; stop before database'))
    monkeypatch.setattr(publisher,'resolve_patient',resolve)
    decision={'packet_sha256':gate.source_hash(packet),'reviewer_model':'deepseek-flash','review_origin':'deepseek_api','rounds':rounds}
    with pytest.raises(LookupError):publisher.publish(None,packet,decision)
    resolve.assert_called_once()
    resolve.reset_mock();decision['rounds']=rounds[:-1]
    with pytest.raises(gate.ReviewRejected):publisher.publish(None,packet,decision)
    resolve.assert_not_called()

def test_legacy_final_approval_remains_immutable(monkeypatch):
    packet,rounds=packet_and_rounds()
    monkeypatch.setattr(gate,'review_config',lambda:{'backend':'current_chatgpt','model':'codex-gpt-current'})
    decision={'packet_sha256':gate.source_hash(packet),'reviewer_model':'codex-gpt-current','rounds':rounds}
    with pytest.raises(gate.ReviewRejected):publisher.publish(None,packet,decision)

def test_outbound_frozen_evidence_is_not_rewritten_or_truncated():
    packet={'candidate':{'chapter5':{'field':'draft'}},'sources':[{'source_id':'raw','text':'源字段数值123456789012单位不明，保留原始记录。'}]}
    packet['evidence_sha256']=gate.source_hash(packet['sources']);packet['candidate_sha256']=gate.source_hash(packet['candidate'])
    assert job.frozen_review_sources(packet,'SYNTHETIC-IDENTITY')==packet['sources']
    packet['sources'][0]['text']+='来源更正'
    with pytest.raises(gate.ReviewRejected):job.frozen_review_sources(packet,'SYNTHETIC-IDENTITY')

def test_identity_residue_is_blocked_not_silently_changed():
    packet={'candidate':{'chapter5':{'field':'draft'}},'sources':[{'source_id':'raw','text':'联系人13800000000'}]}
    packet['evidence_sha256']=gate.source_hash(packet['sources']);packet['candidate_sha256']=gate.source_hash(packet['candidate'])
    original=copy.deepcopy(packet['sources'])
    with pytest.raises(gate.ReviewRejected):job.frozen_review_sources(packet,'SYNTHETIC-IDENTITY')
    assert packet['sources']==original

def test_api_provenance_keeps_native_hash_and_explicit_citation_transformation(monkeypatch,tmp_path):
    monkeypatch.chdir(tmp_path)
    packet,rounds=packet_and_rounds();candidate=rounds[-1]['candidate']
    api={'rounds':rounds,'reviewer_model':'deepseek-v4-pro',
        'candidate_sha256':gate.source_hash(candidate),'evidence_sha256':packet['evidence_sha256'],
        'citation_mode':'model_selected_lossless_source_spans_v1','citation_rounds':[]}
    path=tmp_path/'output/gpt_review_receipts/native/immutable.json';path.parent.mkdir(parents=True)
    path.write_text(json.dumps(api),encoding='utf-8')
    decision={'rounds':rounds,'reviewer_model':'deepseek-v4-pro','api_receipt_sha256':gate.source_hash(api),'api_receipt_file':str(path)}
    result=publisher.api_provenance(packet,decision,candidate)
    assert result['api_receipt_sha256']==gate.source_hash(api)
    assert result['citation_mode']==api['citation_mode']
    packet['evidence_sha256']='changed'
    with pytest.raises(gate.ReviewRejected):publisher.api_provenance(packet,decision,candidate)


def test_current_contract_authenticates_both_native_rounds_before_publication(monkeypatch,tmp_path):
    import hashlib

    monkeypatch.chdir(tmp_path)
    endpoint='https://openapi.seu.edu.cn/v1'
    model='DeepSeek-V4-Flash'
    candidate={'chapter5':{'field':'draft'}}
    sources=[{'source_id':'raw:1','text':'source evidence'}]
    context={'source_contract':job.p.sync.DAILY_SOURCE_CONTRACT}
    packet=dict(candidate=candidate,sources=sources,publication_context=context,
                evidence_sha256=gate.source_hash(sources))
    segments,index=gate.source_citations.build(sources)
    native=dict(verdict='approved',issues=[],candidate=candidate,
                coverage={'chapter5.field':[{'citation_id':segments[0]['citation_id']}]})
    exact,bindings=gate.source_citations.materialize(native,index,sources)
    original=dict(reviewer_model=model,reviewer_base_url=endpoint,rounds=[exact,exact],citation_rounds=[],
                  publication_context=context,candidate_sha256=gate.source_hash(candidate),
                  evidence_sha256=packet['evidence_sha256'],citation_span_manifest_sha256=gate.source_hash(segments))
    wire_directory=tmp_path/'output/deepseek_review/wire'
    wire_directory.mkdir(parents=True)
    for i in range(2):
        path=wire_directory/f'round-{i}.json'
        path.write_text(json.dumps(dict(base_url=endpoint,parameters={'model':model},
            messages=[{'content':json.dumps(dict(candidate=candidate,sources=segments))}],
            response={'choices':[{'finish_reason':'stop','message':{'content':json.dumps(native)}}]})),encoding='utf-8')
        original['citation_rounds'].append(dict(native_wire_file=str(path),
            native_wire_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            native_result_sha256=gate.source_hash(native),bindings=bindings))
    receipt=tmp_path/'output/gpt_review_receipts/a.json'
    receipt.parent.mkdir()
    receipt.write_text(json.dumps(original),encoding='utf-8')
    decision=dict(reviewer_model=model,rounds=[exact,exact],api_receipt_file=str(receipt),
                  api_receipt_sha256=gate.source_hash(original))
    monkeypatch.setattr(gate,'review_config',lambda:{'base_url':endpoint})
    assert publisher.api_provenance(packet,decision,candidate)['reviewer_base_url']==endpoint
    path.write_text('{}',encoding='utf-8')
    with pytest.raises(gate.ReviewRejected):publisher.api_provenance(packet,decision,candidate)
    with pytest.raises(gate.ReviewRejected):publisher.api_provenance(packet,{},candidate)


@pytest.mark.parametrize('heading',['转入原因','转入前病情','转入前病情及转入原因'])
def test_section_title_is_preserved_without_truncation(heading):
    draft={'chapter5':{'first_section_type':heading,'transfer_before_or_reason':'完整病情'}}
    packet={'publication_context':{'kind':'bootstrap'},'candidate':draft}
    req,validate=job.publication_rules([],packet)
    assert 'first_section_type' in req and not validate(draft)
    for suffix in ['：含病情','病'*102]:
        altered=copy.deepcopy(draft)
        altered['chapter5']['first_section_type']+=suffix
        original=copy.deepcopy(altered)
        assert validate(altered) and publisher.section_title_error(packet,altered)
        assert altered==original


def test_approved_oversize_heading_rejected_before_starting_writes(monkeypatch):
    draft={'chapter5':{'first_section_type':'转入原因','transfer_before_or_reason':'完整病情',
                       'post_transfer_condition':'病程摘要','transfer_exam_results':'检查结果'}}
    sources=[{'source_id':'raw','text':'原始资料'}]
    packet=dict(version=gate.VERSION,candidate=draft,sources=sources,publication_context={'kind':'bootstrap'},
                evidence_sha256=gate.source_hash(sources),candidate_sha256=gate.source_hash(draft))
    wrong=copy.deepcopy(draft)
    wrong['chapter5']['first_section_type']+='病'*102
    coverage={'chapter5.'+k:[dict(source_id='raw',quote='原始资料')] for k in draft['chapter5']}
    rounds=[dict(verdict='revise',candidate=wrong,coverage=coverage,issues=['修订']),
            dict(verdict='approved',candidate=wrong,coverage=coverage,issues=[])]
    monkeypatch.setattr(gate,'review_config',lambda:dict(backend='deepseek_api',model=gate.SEU_PRIMARY))
    decision=dict(packet_sha256=gate.source_hash(packet),reviewer_model=gate.SEU_PRIMARY,
                  review_origin='deepseek_api',rounds=rounds)
    conn=Mock()
    with pytest.raises(gate.ReviewRejected,match='first_section_type'):
        publisher.publish(conn,packet,decision)
    conn.cursor.assert_not_called()

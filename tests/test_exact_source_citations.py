import copy
import json
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import exact_source_citations as citations
import gpt_publication_gate as gate

def test_all_source_characters_are_retained_in_order():
    original='原始记录未执行操作。\n'+('保留数值2.1、单位mmol/L与否定。'*100)+'尾部'
    segments,lookup=citations.build([{'source_id':'raw','text':original}],maximum=100)
    assert ''.join(s['text'] for s in segments)==original
    assert len(lookup)==len(segments)
    assert all(segments[i]['end']==segments[i+1]['start'] for i in range(len(segments)-1))

def test_only_explicit_model_selection_is_expanded_without_candidate_edit():
    sources=[{'source_id':'raw','text':'未执行CRRT。生命体征稳定。'}]
    spans,lookup=citations.build(sources)
    native={'verdict':'revise','issues':['纠正执行状态'],'candidate':{'chapter5':{'field':'未执行CRRT。'}},
        'coverage':{'chapter5.field':[{'citation_id':spans[0]['citation_id']}]}}
    saved=copy.deepcopy(native)
    expanded,proof=citations.materialize(native,lookup,sources)
    assert native==saved and expanded['candidate']==native['candidate'] and expanded['verdict']==native['verdict']
    assert expanded['coverage']['chapter5.field'][0]['quote']==sources[0]['text']
    assert proof[0]['start']==0 and proof[0]['end']==len(sources[0]['text'])
    assert proof[0]['quote_sha256']==citations.sha(sources[0]['text'])

def test_unknown_or_changed_source_is_never_guessed():
    src=[{'source_id':'raw','text':'原始记录继续监测。'}];spans,lookup=citations.build(src)
    native={'coverage':{'field':[{'citation_id':'UNKNOWN'}]}}
    with pytest.raises(ValueError):citations.materialize(native,lookup,src)
    native['coverage']['field'][0]['citation_id']=spans[0]['citation_id']
    with pytest.raises(ValueError):citations.materialize(native,lookup,[{'source_id':'raw','text':'被修改的记录。'}])

def test_exact_string_id_selection_has_the_same_bound_source():
    src=[{'source_id':'raw','text':'原始记录未实施治疗。'}];spans,lookup=citations.build(src)
    native={'coverage':{'field':[spans[0]['citation_id']]}}
    expanded,proof=citations.materialize(native,lookup,src)
    assert expanded['coverage']['field'][0]['quote']==src[0]['text']
    assert proof[0]['native_encoding']=='id_string'
    with pytest.raises(ValueError):citations.materialize({'coverage':{'field':['猜测C000001']}},lookup,src)

def test_model_still_needs_independent_verdicts_with_bound_native_decisions(monkeypatch,tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gate,'review_config',lambda:{'backend':'deepseek_api','model':'deepseek-v4-pro'})
    monkeypatch.setattr(gate,'local_gate',lambda _:[])
    candidate={'chapter5':{'field':'继续监测。'}}
    def response(messages):
        body=json.loads(messages[-1]['content'])
        assert ''.join(s['text'] for s in body['sources'])=='来源记载继续监测。'
        return {'verdict':'approved','issues':[],'candidate':candidate,
            'coverage':{'chapter5.field':[{'citation_id':body['sources'][0]['citation_id']}]}}
    requester=Mock(side_effect=response)
    body,receipt=gate.review_and_repair(candidate,[{'source_id':'raw','text':'来源记载继续监测。'}],
        'anonymous',requester=requester,api_review=True,citation_ids=True)
    assert requester.call_count==2 and body==candidate
    assert len(receipt['rounds'])==2 and len(receipt['citation_rounds'])==2
    assert all(r['bindings'][0]['source_id']=='raw' for r in receipt['citation_rounds'])
    for result in receipt['rounds']:gate.check_response(result,candidate,[{'source_id':'raw','text':'来源记载继续监测。'}])

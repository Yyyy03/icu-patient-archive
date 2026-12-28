import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import trial_segment_review as pilot


def sources():
    return [dict(citation_id=str(n),text='a'*18000) for n in range(3)]


def test_preserve_full_context_and_route_whole_to_primary(tmp_path):
    seen=[]
    def handle(req):
        body=json.loads(req.content)
        msg=json.loads(body['messages'][1]['content'])
        seen.append((body['model'],msg))
        if len(seen)==1:
            return httpx.Response(502)
        issue={'citation_id':msg['sources'][0]['citation_id'],'detail':'check'}
        return httpx.Response(200,json=dict(model=body['model'],choices=[dict(
            finish_reason='stop',message=dict(content=json.dumps(dict(issues=[issue]))))]))
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        t=pilot.Trial(client,tmp_path)
        assert t.run(sources(),{})==[{'citation_id':'0','detail':'check'}]
    assert seen[1][0]==pilot.BACKUP
    assert seen[1][1]==seen[0][1]
    assert seen[-1][0]==pilot.PRIMARY
    assert seen[-1][1]['sources']==sources()
    assert len(seen[-1][1]['unverified_hints'])==3
    assert [x['status'] for x in t.calls]==[502,200,200,200,200]


def test_circuit_cooldown_and_no_backup_approval():
    c=pilot.Circuit()
    c.record(pilot.PRIMARY,502,1)
    c.record(pilot.PRIMARY,503,2)
    assert c.routes('segment',3)==[pilot.BACKUP]
    assert c.routes('whole',3)==[]
    assert c.routes('whole',122)==[pilot.PRIMARY]
    c.record(pilot.PRIMARY,200,123)
    c.record(pilot.PRIMARY,429,124)
    assert c.routes('whole',125)==[]


@pytest.mark.parametrize('response',[{'approved':True},{'issues':[{'citation_id':'1','detail':'x'}]},
                                     {'issues':[{'citation_id':'0','detail':''}]}])
def test_invalid_evidence_is_rejected(response):
    with pytest.raises(ValueError):
        pilot.validate(json.dumps(response),sources()[:1])


def test_reject_duplicate_and_oversize():
    with pytest.raises(ValueError):
        pilot.split(sources()*2)
    with pytest.raises(ValueError):
        pilot.split(sources(),100)
    with pytest.raises(ValueError):
        pilot.split([])


def test_timeout_cannot_approve_whole(tmp_path):
    def handle(req):
        raise httpx.ReadTimeout('test')
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        t=pilot.Trial(client,tmp_path)
        with pytest.raises(RuntimeError):
            t.run(sources()[:1],{})
        assert len(t.calls)==1 and t.calls[0]['error']=='ReadTimeout'


@pytest.mark.parametrize('finish,model',[('length',pilot.PRIMARY),('stop','other')])
def test_http_success_is_not_a_validated_response(tmp_path,finish,model):
    def handle(req):
        return httpx.Response(200,json=dict(model=model,choices=[dict(
            finish_reason=finish,message=dict(content='{"issues":[]}'))]))
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        t=pilot.Trial(client,tmp_path)
        with pytest.raises(ValueError):
            t.run(sources(),{})
        assert len(t.calls)==1
        assert t.calls[0]['finish_reason']==finish


def test_forbidden_no_retry(tmp_path):
    with httpx.Client(transport=httpx.MockTransport(lambda req:httpx.Response(403))) as client:
        t=pilot.Trial(client,tmp_path)
        with pytest.raises(httpx.HTTPStatusError):
            t.run(sources(),{})
        assert [x['status'] for x in t.calls]==[403]

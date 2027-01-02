import datetime as dt
import sys
from pathlib import Path
from unittest.mock import Mock
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import parallel_archive_service as service


def test_unavailable_glm_pauses_without_burst(monkeypatch):
    sync=service.job.sync
    monkeypatch.setattr(sync.publication_gate,'record_gateway_error',lambda *args:None)
    client=Mock()
    error=RuntimeError()
    error.status_code=503
    client.chat.completions.create.side_effect=error
    cfg=sync.ModelConfig('base','test','glm5.3-flash',30,3,1,100,100,1000)
    with pytest.raises(sync.SyncError) as result:
        sync.call_json_model(client,cfg,[],['key'],100)
    assert result.value.http_status==503 and client.chat.completions.create.call_count==1
    event=dict(generator_model=cfg.model,http_status=503)
    assert service.auxiliary_pause(event,False)==900
    assert service.auxiliary_pause(dict(event,reviewer_model='other'),False)==0


def test_daily_signal_log(tmp_path,monkeypatch):
    monkeypatch.setattr(service,'out',tmp_path)
    monkeypatch.setattr(service,'request',tmp_path/'daily.json')
    for day in (1,2):
        service.daily_signal(dt.datetime(2027,1,day,8))
    assert len((tmp_path/'daily_signals.jsonl').read_text().splitlines())==2


def test_successive_glm_outages_only_slow_that_generator():
    unavailable=dict(stage='generation',generator_model='glm5.3-flash',http_status=503)
    streak=0
    for delay in (900,1800,3600,3600):
        streak=service.glm_outages(streak,unavailable)
        assert service.auxiliary_pause(unavailable,False,streak)==delay
        assert service.glm_outages(streak,dict(generator_model='other',stage='readback'))==streak
    assert service.auxiliary_pause(dict(unavailable,retry_after_s=4200),True,streak)==4200
    recovered=dict(generator_model='glm5.3-flash',stage='model_review',reused_draft=False)
    assert service.glm_outages(streak,dict(recovered,reused_draft=True))==streak
    assert service.glm_outages(streak,recovered)==0

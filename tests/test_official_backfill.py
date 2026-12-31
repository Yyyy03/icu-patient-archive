import datetime as dt
from pathlib import Path
from types import SimpleNamespace
import sys
import pytest
import httpx

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import parallel_archive_service as service

gate=service.worker.p.gate
end=dt.date(2026,12,30)
day=end-dt.timedelta(days=2)


def test_only_prior_absent_days_and_continue_whole_chart():
    archived={'a':set(),'b':{day},'c':{end},'d':{end}}
    groups={'a':[end],'b':[day],'c':[day],'d':[day],'e':[day]}
    queues=service.partition(groups,set('abc'),archived,set(),set(),
        {service.job.sync.patient_log_reference('d'):-1},{'c':end})
    for patient in 'dc':
        lane,i=service.official_gap(queues,end,archived)
        assert queues[lane].pop(i)[-2]==patient
    assert service.official_gap(queues,end,archived)==(None,None)


def test_review_context_isolated_on_exception(monkeypatch):
    for name,value in dict(REVIEW_PROVIDER='deepseek',REVIEW_BASE_URL=gate.SEU_ENDPOINT,
            REVIEW_MODEL=gate.SEU_PRIMARY,REVIEW_API_KEY='school',MULTI_BOOTSTRAP='1').items():
        monkeypatch.setenv('PATIENT_ARCHIVE_'+name,value)
    context=dict(kind='daily',review_scope=gate.INCREMENTAL_SCOPE,source_contract='test',
                 target_date=str(day),generation_configuration_sha256='abc')
    cfg=dict(model='deepseek-flash',api_key='official',base_url=gate.OFFICIAL_ENDPOINT,
             backfill_cutoff=end,official_reviewer=True)
    def review(*args):
        assert gate.review_config()['base_url']==gate.OFFICIAL_ENDPOINT
        assert gate.review_config()['api_key']=='official'
        raise RuntimeError('test')
    monkeypatch.setattr(service.worker,'review_one',review)
    item=(None,None,dict(publication_context=context),None)
    with pytest.raises(RuntimeError,match='test'):
        service.worker.review_slot(item,{},cfg,cfg['model'])
    assert gate.review_config()['model']==gate.SEU_PRIMARY
    assert gate.official_backfill.get() is None
    assert gate.backfill_cutoff.get() is None
    for change in (dict(kind='bootstrap'),dict(review_scope='other'),dict(target_date=str(end))):
        assert not gate.official_allowed(dict(context,**change),cfg['model'],end)


def test_official_wire_and_privacy():
    opt=service.job.sync.thinking_options
    assert opt(SimpleNamespace(base_url=gate.OFFICIAL_ENDPOINT))=={'extra_body':{'thinking':{'type':'disabled'}}}
    assert opt(SimpleNamespace(base_url=gate.SEU_ENDPOINT,reasoning_effort='low'))=={'reasoning_effort':'low'}
    hook=gate.outbound_hooks(gate.OFFICIAL_ENDPOINT)['request'][0]
    uri=gate.OFFICIAL_ENDPOINT+'/chat/completions'
    hook(httpx.Request('POST',uri,json={'text':'2026-12-30'}))
    for url,body in [(uri,'ZY00000000'),(uri,'13800000000'),('https://example.org','test')]:
        with pytest.raises(gate.ReviewRejected):
            hook(httpx.Request('POST',url,json={'text':body}))

import datetime as dt
import json
from pathlib import Path
import sys
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import parallel_archive_service as service

sync=service.job.sync
day=dt.date(2026,1,1)


def test_chapter_protocol_feedback_does_not_repair_or_approve():
    gate=service.worker.p.gate
    draft={'chapter5':{'post_transfer_condition':'当日记录'}}
    flat=dict(candidate=draft['chapter5'],verdict='approved',issues=[])
    message=gate.protocol_hint(flat,draft)
    assert 'coverage' in message and 'chapter5' in message
    with pytest.raises(gate.ReviewRejected):
        gate.check_response(flat,draft,[])
    extra=dict(flat,candidate=draft,daily={},coverage={})
    assert '额外顶层键' in gate.protocol_hint(extra,draft)
    wrong=dict(flat,candidate={'chapter5':{'other':'内容'}})
    assert 'post_transfer_condition' in gate.protocol_hint(wrong,draft)
    assert 'chapter5' not in gate.protocol_hint(flat,dict(draft,daily={}))


@pytest.mark.parametrize('label',['2025/12/31','2025年12月31日','2025.12.31','2025-12-31'])
def test_unambiguous_calendar_date_roundtrip(label):
    value={'progress_record':'2025-12-31 23:50 操作'}
    assert sync.validate_daily_model_output(value,day,[],{'progress_record':label},keys=tuple(value))==value
    text='2026-01-01：复核2025-12-31记录。\n病情发展趋势：截至2026-01-01，记录待核。'
    assert sync.validate_summary_model_output(text,[str(day)],[],label)==text


@pytest.mark.parametrize('label',['2025-12-31','2025年12月31日','2025/12/31','2025.12.31'])
def test_never_infer_year_or_borrow_date_from_another_field(label):
    with pytest.raises(sync.ModelOutputError):
        sync.validate_daily_model_output({'orders_execution':label},day,[],
            {'orders_execution':'12-31 23:00','progress_record':'2025-12-31'},keys=['orders_execution'])
    assert not sync.explicit_dates('12-31 23:00，2025/02/29，次日凌晨')


def test_only_retry_unsupported_field_without_changing_valid_siblings(monkeypatch):
    keys=tuple(sync.DAILY_JSON_KEYS)
    calls=[]
    def create(**kwargs):
        calls.append(kwargs['messages'])
        obj=dict.fromkeys(keys,'未见有效记录。') if len(calls)==1 else {}
        obj['orders_execution']='2025-12-31 23:00' if len(calls)<3 else '12-31 23:00'
        return NS(choices=[NS(message=NS(content=json.dumps(obj)),finish_reason='stop')])
    c=NS(chat=NS(completions=NS(create=create)))
    cfg=NS(model='offline',max_retries=2,reasoning_effort='none',max_input_chars=100000,
           daily_max_tokens=1024,retry_base_seconds=0)
    out=sync.generate_daily_sections(c,cfg,day,{'orders_execution':'12-31 23:00'},[])
    assert len(calls)==3 and set(out)==set(keys) and out['orders_execution']=='12-31 23:00'
    assert 'progress_record' not in calls[1][-1]['content']
    assert '不补年份' in calls[2][-1]['content']


def test_scheduling_prefers_continuation_then_closeable_then_rotation(monkeypatch):
    monkeypatch.setattr(sync,'patient_log_reference',lambda pid:pid)
    dates=[day+dt.timedelta(days=n) for n in range(6)]
    groups={'long':dates,'short':dates[-1:],'follow':dates[1:],'older':dates[:1]}
    q=service.partition(groups,set(groups),{},set(),set(),{'follow':-1,'short':200})
    assert [q['daily'].pop()[-2] for _ in groups]==['follow','short','long','older']


def test_auxiliary_backoff_isolated_except_shared_throttling():
    slow=dict(http_status=502,gateway_elapsed_s=300)
    assert service.auxiliary_pause(slow,False)==0
    assert service.auxiliary_pause(slow,True)==120
    assert service.auxiliary_pause(dict(http_status=429),False)==120
    assert service.auxiliary_pause(dict(http_status=503,retry_after_s=360),False)==360


def test_parallel_gap_respects_chart_priority_and_updates():
    old=day-dt.timedelta(days=1)
    def row(pid,latest,days,last=0):
        return service.chart_row(pid,pid,latest,days,last,())
    queue=sorted([row('update',day,[day]),row('gap',day,[old,day]),
                  row('older',old,[old])],reverse=True)
    original=list(queue)
    assert queue[service.parallel_gap_index(queue,day,{})][-2]=='gap'
    assert service.parallel_gap_index(queue,day,{'gap':{old}}) is None
    assert queue==original
    queue.append(row('continue',day,[day],-1))
    assert service.parallel_gap_index(queue,day,{}) is None
    queue[-1]=row('continue',day,[old],-1)
    assert service.parallel_gap_index(queue,day,{})==len(queue)-1


def test_ramp_and_backoff_include_generation_errors(monkeypatch):
    monkeypatch.delenv('PATIENT_ARCHIVE_DAY_SLOTS',raising=False)
    assert service.day_ceiling()==5
    monkeypatch.setenv('PATIENT_ARCHIVE_DAY_SLOTS','6')
    assert service.day_ceiling()==5
    assert service.initial_limit({},dt.datetime.now(),10)==8
    assert service.adjust_limit(8,10,None,'published_verified',120,0)==(9,120)
    assert service.adjust_limit(9,10,None,'published_verified',240,120)==(10,240)
    for code,delay,expect in [(429,5,7),(502,245,8),(503,10,8),(504,5,8)]:
        signal=service.pressure_signal(dict(http_status=code,error_type='SyncError',gateway_elapsed_s=delay))
        assert service.adjust_limit(10,10,signal,'generation_failed',360,240)==(expect,360)


def test_retry_changes_backfill_generator_only():
    pool=[NS(model=name) for name in ['primary','other']]
    old=day-dt.timedelta(days=1)
    assert service.route(pool,0,day,old,False,{},0,'primary')[0]==pool[1]
    assert service.route(pool,0,day,old,False,{'other':5},0,'primary')[0]==pool[0]
    for target,existing in [(day,False),(old,True)]:
        assert service.route(pool,0,day,target,existing,{},0,'primary')==(pool[0],'primary')

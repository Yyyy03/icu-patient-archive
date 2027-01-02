import datetime as dt
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import parallel_archive_service as service


def test_cutoff_switches_only_at_eight():
    assert service.cutoff(dt.datetime(2026,12,24,7,59))==dt.date(2026,12,22)
    assert service.cutoff(dt.datetime(2026,12,24,8))==dt.date(2026,12,23)


def test_one_chart_one_queue_and_busy_holds(monkeypatch):
    monkeypatch.setattr(service.job.sync,'patient_log_reference',lambda x:x)
    old=dt.date(2024,1,1)
    today=dt.date(2026,12,23)
    queues=service.partition({p:[today,old] for p in 'abcdef'},set('ab'),{'a':{today},'c':{today}},set('e'),set('f'),{})
    assert {k:{v[-2] for v in rows} for k,rows in queues.items()}=={'daily':set('ab'),'history':{'c'},'first':{'d'}}
    assert all(row[-1]==old for rows in queues.values() for row in rows)


def test_no_retry_on_blocked_packet(monkeypatch):
    monkeypatch.setattr(service,'packet_for',lambda *args:(None,None,None,'hash'))
    assert service.process('test','test',None,'model',{},None,{'hash':{'status':'readback_failed'}})['status']=='deferred'


def test_size_hold_is_bound_to_snapshot_and_budget(monkeypatch):
    monkeypatch.setattr(service,'packet_for',lambda *args:(None,None,{'publication_context':{'kind':'bootstrap'}},'hash'))
    monkeypatch.setattr(service.worker,'review_slot',lambda *args:dict(status='reviewed'))
    ledger={'hash':dict(size_block=service.review_budget(),error_type='ReviewRejected')}
    assert service.process('test','test',None,'model',{},None,ledger)['status']=='oversize_deferred'
    monkeypatch.setenv('PATIENT_ARCHIVE_REVIEW_MAX_INPUT_CHARS','181234')
    assert service.process('test','test',None,'model',{},None,ledger)['status']=='reviewed'


def test_readback_reconnect_only(monkeypatch):
    calls=[]
    def connect():
        calls.append(True)
        if len(calls)==1:
            raise OSError(2003,'connect failed')
        from unittest.mock import MagicMock
        return MagicMock()
    monkeypatch.setattr(service.worker.p.db,'connect_database',connect)
    monkeypatch.setattr(service.worker,'readback',lambda *a,**kw: {'ok':True})
    monkeypatch.setattr(service.worker.time,'sleep',lambda n:None)
    assert service.worker.readback_with_reconnect('id',{'publication_context':{}},{},[])=={'ok':True}
    assert len(calls)==2


def test_day_workers_can_help_but_never_lend_bootstrap_model():
    q = dict(daily=[], history=[1], first=[])
    assert service.choose_lane("daily", q) == "history"
    assert service.choose_lane("first", q) is None
    q.update(daily=[1],history=[])
    assert service.choose_lane("history", q) == "daily"
    q.update(first=[1])
    assert service.choose_lane("first", q) == "first"


def test_throttling_and_verified_recovery():
    adjust = service.adjust_limit
    assert adjust(16,16,"RateLimitError","held_or_failed",100,0)==(13,100)
    assert adjust(13,16,"RateLimitError","held_or_failed",101,100)==(13,100)
    assert adjust(13,16,None,"published_verified",221,100)==(14,221)
    assert adjust(16,16,None,"published_verified",221,100)==(16,100)


def test_latest_source_before_rotation_and_gap_size(monkeypatch):
    monkeypatch.setattr(service.job.sync,'patient_log_reference',lambda x:x)
    older=dt.date(2024,1,1)
    middle=dt.date(2025,1,1)
    newest=dt.date(2026,12,24)
    q=service.partition({'a':[older,middle],'b':[middle],'c':[middle],'d':[older]},
                        {'a'},{'a':{newest},'b':{older}},set(),set(),{'a':999,'d':999},
                        {'a':newest,'b':middle,'c':middle,'d':newest})
    assert service.choose_lane('history',q)=='daily'
    assert q['daily'].pop()[-2:]==('a',older)
    assert service.choose_lane('daily',q)=='history'
    assert q['first'].pop()[-2:]==('d',older)


def test_recent_cohort_retains_history_and_excludes_old_patients():
    end=dt.date(2026,12,24)
    start=end-dt.timedelta(days=29)
    old=start-dt.timedelta(days=1)
    groups={'a':[start,old,start],'b':[old],'c':[old,end]}
    assert service.recent_cohort(groups,{'a':start,'b':old,'c':end},end)=={
        'a':[old,start],'c':[old,end]}


def test_only_verified_chart_continues_in_order():
    end=dt.date(2026,12,24)
    prior=dt.date(2026,10,1)
    q={'daily':[],'history':[],'first':[]}
    work=('p','ref',end,[prior,end],False)
    for status in ['readback_failed','held_or_failed','deferred','generation_failed']:
        assert service.enqueue_followup(q,work,end,status) is None
    assert not q['daily']
    assert service.enqueue_followup(q,work,end,'published_verified')==[end]
    assert q['daily'].pop()[-1]==end
    bootstrap=(*work[:-1],True)
    assert service.enqueue_followup(q,bootstrap,end,'published_verified')==[prior,end]
    assert q['daily'].pop()[-1]==prior
    assert not service.enqueue_followup(q,work,end+dt.timedelta(days=30),'published_verified')


def test_gateway_extra_attempts_are_restricted():
    event=dict(stage='model_review',error_type='InternalServerError')
    assert service.attempt_limit(event)==5
    assert service.attempt_limit(dict(event,stage='publication'))==3
    assert service.attempt_limit(dict(event,error_type='ReviewRejected'))==3
    assert service.attempt_limit(None)==3


def test_shared_review_limit_and_missing_coverage(monkeypatch):
    gate=service.worker.p.gate
    monkeypatch.delenv('PATIENT_ARCHIVE_REVIEW_MAX_INPUT_CHARS',raising=False)
    assert gate.review_char_limit()==220000
    assert service.review_budget().endswith(':220000')
    assert 'coverage' in gate.protocol_hint({'issues':[], 'candidate':{}, 'verdict':'revise'})


def test_split_after_invalid_group_keeps_all_fields(monkeypatch):
    from types import SimpleNamespace
    sync=service.job.sync
    keys=tuple(sync.DAILY_JSON_KEYS[:2])
    monkeypatch.setattr(sync,'daily_generation_messages',lambda *a:[(keys,[])])
    def generate(client,config,messages,fields,*args,**kw):
        if len(fields)>1:
            raise sync.ModelOutputError('invalid group')
        return {fields[0]:'ok'}
    monkeypatch.setattr(sync,'call_json_model',generate)
    cfg=SimpleNamespace(max_input_chars=200000,daily_max_tokens=100)
    assert sync.generate_daily_sections(None,cfg,dt.date.today(),{},[])==dict.fromkeys(keys,'ok')


def test_dispatch_backoff():
    now=dt.datetime(2026,12,26,23,59,tzinfo=service.worker.policy.TZ)
    assert service.pause_seconds(dict(status='deferred',defer_reason='daily_limit'),now,1)==60
    assert service.pause_seconds(dict(status='generation_failed'),now,2)==1200
    assert service.pause_seconds(dict(status='generation_failed'),now,8)==3600
    assert service.pause_seconds(dict(status='published_verified'),now,1)==0
    assert service.defer_reason(dict(attempts_today=3,attempt_date='2026-12-26'),now)=='daily_limit'


def test_retry_budget_is_scoped(monkeypatch):
    monkeypatch.setattr(service,'packet_for',lambda *a:(None,None,{'publication_context':{'kind':'daily'}},'hash'))
    monkeypatch.setattr(service.worker,'review_slot',lambda *a:dict(status='test',limited=service.worker.p.gate.repeat_review.get()))
    today=service.worker.policy.now().astimezone(service.worker.policy.TZ).date()
    last=dict(error_type='ReviewRejected',attempt_date=str(today),attempts_today=1)
    assert service.process('test','test',None,'m',dict(model='m'),None,{'hash':last})['limited']
    assert not service.worker.p.gate.repeat_review.get()
    assert not service.process('test','test',None,'m',dict(model='m'),None,{})['limited']


def test_busy_status_file(monkeypatch,tmp_path):
    import json
    import pytest
    dest=tmp_path/'latest.json'
    real=Path.replace
    calls=[]
    def busy(path,target):
        calls.append(1)
        if len(calls)<3:
            raise PermissionError()
        return real(path,target)
    monkeypatch.setattr(Path,'replace',busy)
    monkeypatch.setattr(service.worker.time,'sleep',lambda _:None)
    service.worker.write(dest,{'ok':1})
    assert len(calls)==3 and json.loads(dest.read_text())=={'ok':1}
    def denied(*args):
        raise PermissionError()
    monkeypatch.setattr(Path,'replace',denied)
    with pytest.raises(PermissionError):
        service.worker.write(dest,{'ok':2})
    assert json.loads(dest.read_text())=={'ok':1}


def test_gateway_backpressure_and_recovery():
    f=service.adjust_limit
    assert f(16,16,'InternalServerError','held_or_failed',200,0)==(14,200)
    assert f(14,16,'InternalServerError','held_or_failed',201,200)==(14,200)
    assert f(8,16,'APITimeoutError','held_or_failed',400,200)==(6,400)
    assert f(6,16,'InternalServerError','held_or_failed',600,400)==(6,400)
    assert f(14,16,None,'published_verified',400,200)==(15,400)


def test_retry_timeout_does_not_extend_first_request():
    from types import SimpleNamespace as NS
    calls=[]
    def create(**kwargs):
        calls.append(kwargs)
        if len(calls)==1:
            raise TimeoutError()
        return NS(choices=[NS(message=NS(content='{"value":"ok"}'),finish_reason='stop')])
    client=NS(chat=NS(completions=NS(create=create)))
    config=NS(max_input_chars=5000,max_retries=2,model='test',reasoning_effort='none',
              timeout_seconds=300,retry_base_seconds=0)
    result=service.job.sync.call_json_model(client,config,[],['value'],100)
    assert result=={'value':'ok'}
    assert len(calls)==2 and 'timeout' not in calls[0] and calls[1]['timeout']==480


def test_restart_after_gateway_outage():
    now=service.worker.policy.now()
    events={i:dict(lane='daily',error_type='InternalServerError',last_attempt_at=now.isoformat()) for i in range(5)}
    assert service.initial_limit(events,now,16)==6
    assert service.initial_limit(events,now+dt.timedelta(hours=2),16)==8
    for event in events.values():
        event['error_type']='ReviewRejected'
    assert service.initial_limit(events,now,16)==8


def test_no_history_reservation_ahead_of_more_recent_source():
    queues=dict(history=[(-1,)],daily=[(-3,)],first=[])
    assert service.choose_lane('daily',queues)=='daily'
    assert service.choose_lane('history',queues)=='daily'
    assert service.choose_lane('first',queues) is None
    queues['daily'].clear()
    assert service.choose_lane('daily',queues)=='history'
    queues['history'].clear()
    assert service.choose_lane('daily',queues) is None


def test_final_source_date_beats_missing_day_for_new_charts(monkeypatch):
    monkeypatch.setattr(service.job.sync,'patient_log_reference',lambda x:x)
    end=dt.date(2026,12,28)
    early=dt.date(2026,9,1)
    last_week=end-dt.timedelta(days=7)
    groups={'active':[early,end],'old':[last_week],'new':[early],'next':[early]}
    latest={'active':end,'old':last_week,'new':end-dt.timedelta(days=1),'next':end}
    queues=service.partition(groups,{'active','next'},{'old':set()},{'next'},set(),{'old':1},latest)
    slots=[('first','other'),('history','primary'),('daily','primary')]
    order=service.dispatch_order(slots,queues)
    assert order[-1][0]=='first' and slots[0][0]=='first'
    assert queues[service.choose_lane('history',queues)].pop()[-2:]==('active',early)
    assert service.dispatch_order(slots,queues)[0][0]=='first'
    assert service.choose_lane('daily',queues)=='history'
    assert service.choose_lane('first',queues)=='first'
    assert service.active_source_dates({'x':('active','x',end,[early,end],False),
        'y':('next','y',end,[early],False)})=={'2026-12-28':2}


def test_low_limit_recovers_after_throttling():
    assert service.adjust_limit(6,8,'RateLimitError','held_or_failed',200,0)==(4,200)
    assert service.adjust_limit(4,8,None,'published_verified',400,200)==(6,400)


def test_continuation_survives_replanning_before_starting_new_chart(monkeypatch):
    monkeypatch.setattr(service.job.sync,'patient_log_reference',lambda x:x)
    end=dt.date(2026,12,27)
    old=end-dt.timedelta(days=60)
    yesterday=end-dt.timedelta(days=1)
    rotation={'a':999}
    queues=dict(daily=[],history=[],first=[])
    work=('a','a',yesterday,[old,yesterday],False)
    service.enqueue_followup(queues,work,end,'held_or_failed',rotation)
    assert rotation['a']==999
    service.enqueue_followup(queues,work,end,'published_verified',rotation)
    refreshed=service.partition({'a':[yesterday],'b':[yesterday],'c':[old,end]},
                                set('abc'),{},set(),set(),rotation,{'a':yesterday,'b':yesterday,'c':end})
    assert refreshed['daily'].pop()[-2:]==('a',yesterday)
    assert refreshed['daily'].pop()[-2:]==('c',old)


def test_whole_chart_chronology_across_lanes_and_new_start_limit(monkeypatch):
    monkeypatch.setattr(service.job.sync,'patient_log_reference',lambda x:x)
    end=dt.date(2026,12,28)
    days=[end-dt.timedelta(days=i) for i in (50,46,20,9)]
    rot={}
    q=service.partition({'a':[end],'new':[end]}, {'a'}, {},set(),set(),rot)
    for i in range(1,len(days)):
        tail=service.enqueue_followup(q,('b','b',days[-1],days[i-1:],False),end,
                                      'published_verified',rot)
        assert not service.can_start('first',q,0,4)
        assert tail==days[i:]
        assert q[service.choose_lane('daily',q)].pop()[-2:]==('b',days[i])
    assert not service.enqueue_followup(q,('b','b',days[-1],days[-1:],False),end,
                                        'published_verified',rot)
    assert service.choose_lane('history',q)=='daily'
    assert not service.can_start('first',q,4,4)
    assert not service.can_start('daily',q,4,4)
    assert service.can_start('first',q,3,4)


def test_equal_latest_prefers_exact_remaining_days_not_old_rotation(monkeypatch):
    monkeypatch.setattr(service.job.sync,'patient_log_reference',lambda x:x)
    end=dt.date(2026,12,28)
    days=[end-dt.timedelta(days=i) for i in range(12)]
    q=service.partition({'long':days,'short':days[:4]}, {'long','short'}, {},set(),set(),
                        {'short':999,'long':1})
    assert q['daily'].pop()[-2:]==('short',days[3])


def test_only_previous_output_budget_is_reusable():
    from dataclasses import replace
    sync=service.job.sync
    cfg=sync.ModelConfig('https://openapi.seu.edu.cn/v1','test','DeepSeek-V4.1-Flash',
                         300,2,1,32768,32768,200000)
    old=replace(cfg,daily_max_tokens=16384,summary_max_tokens=16384)
    valid=sync.reusable_generation_hashes(cfg)
    assert valid=={sync.daily_generation_configuration(cfg),
                   sync.daily_generation_configuration(cfg,feedback_version='validator-feedback-v7'),
                   sync.daily_generation_configuration(cfg,feedback_version='validator-feedback-v6'),
                   sync.daily_generation_configuration(cfg,feedback_version='validator-feedback-v5'),
                   sync.daily_generation_configuration(cfg,feedback_version='validator-feedback-v4')} | {sync.daily_generation_configuration(c,feedback_version=v)
                   for c in (cfg,old) for v in ('validator-feedback-v2','validator-feedback-v3')}
    assert sync.daily_generation_configuration(cfg,feedback_version='unknown') not in valid
    for other in [replace(old,max_input_chars=80000),replace(old,model='DeepSeek-V4-Flash'),
                  replace(old,base_url='https://example.invalid'),replace(old,daily_max_tokens=8192)]:
        assert sync.daily_generation_configuration(other) not in valid


def test_daily_calendar_is_scoped_to_each_requested_field():
    sync=service.job.sync
    facts={'orders_execution':'12-31 23:00','progress_record':'2025/12/30'}
    def instructions(keys):
        return sync.build_daily_messages(sync.dt.date(2025,12,31),facts,[],keys)[0]['content']
    system=instructions(tuple(facts))
    assert '"orders_execution": []' in system
    assert '"progress_record": ["2025-12-30"]' in system
    assert '2025-12-30' not in instructions(('orders_execution',))


def test_three_seu_review_models_use_higher_output_cap():
    gate=service.worker.p.gate
    for model in [gate.SEU_PRIMARY,*gate.BOOTSTRAP_MODELS]:
        params=gate.review_request_parameters(dict(backend='deepseek_api',base_url=gate.SEU_ENDPOINT,model=model))
        assert params['model']==model and params['max_tokens']==32768
    assert 'DeepSeek-V4-Flash' in gate.DEEPSEEK_MODELS
    assert 'DeepSeek-V4-Flash' not in gate.DEEPSEEK_ENDPOINT_MODELS[gate.SEU_ENDPOINT]


def mixed_pool(monkeypatch):
    gate=service.worker.p.gate
    primary=service.job.sync.ModelConfig(gate.SEU_ENDPOINT,'test',gate.SEU_PRIMARY,
                                        300,2,1,32768,32768,200000)
    cfg=dict(model=primary.model,base_url=primary.base_url)
    monkeypatch.setenv('PATIENT_ARCHIVE_MULTI_BOOTSTRAP','1')
    return service.generator_pool(cfg,primary)


def test_rotate_generation_only_for_prior_missing_days(monkeypatch):
    pool=mixed_pool(monkeypatch)
    end=dt.date(2026,12,28)
    prior=end-dt.timedelta(days=41)
    assert [x.model for x in pool]==['DeepSeek-V4.1-Flash','glm5.3-flash','qwen4-35b-a3b']
    assert [x.reasoning_effort for x in pool]==['none','none','low']
    for index,g in enumerate(pool):
        gen,review=service.route(pool,index,end,prior,False,{},0)
        assert gen==g and review!=g.model and review in (pool[0].model,pool[2].model)
        for day,existing in [(end,False),(prior,True),(end,True)]:
            assert service.route(pool,index,end,day,existing,{},0)==(pool[0],pool[0].model)
    assert service.route(pool,1,end,prior,False,{pool[1].model:80},50)[0]==pool[2]
    assert service.route(pool,1,end,prior,False,{pool[2].model:80},50)==(pool[0],pool[0].model)
    assert service.route(pool,0,end,prior,False,{g.model:80 for g in pool},50)==(None,None)


def test_backfill_review_binding_and_scope_cleanup(monkeypatch):
    import pytest
    w=service.worker
    gate=w.p.gate
    end=dt.date(2026,12,28)
    ctx=dict(kind='daily',target_date='2026-12-27',daily_generator_model=gate.SEU_PRIMARY,
             review_scope=gate.INCREMENTAL_SCOPE,source_contract=service.job.sync.DAILY_SOURCE_CONTRACT,
             generation_configuration_sha256='test')
    cfg=dict(model=gate.SEU_PRIMARY,backfill_cutoff=end)
    def check(*args):
        assert gate.backfill_cutoff.get()==end
        assert gate.bootstrap_model.get()==gate.BACKFILL_REVIEWER
        raise RuntimeError('test')
    monkeypatch.setattr(w,'review_one',check)
    item=(None,None,dict(publication_context=ctx),'key')
    with pytest.raises(RuntimeError):
        w.review_slot(item,{},cfg,gate.BACKFILL_REVIEWER)
    assert gate.backfill_cutoff.get() is None and gate.bootstrap_model.get() is None
    for change in [dict(target_date=str(end)),dict(kind='historical'),dict(review_scope='other'),
                   dict(daily_generator_model=gate.BACKFILL_REVIEWER),dict(source_contract=None)]:
        assert not gate.permitted_backfill_review(dict(ctx,**change),gate.BACKFILL_REVIEWER,end)
    assert not gate.permitted_backfill_review(ctx,'glm5.3-flash',end)
    assert not gate.permitted_backfill_review(ctx,gate.BACKFILL_REVIEWER,None)


def test_generation_diagnostics_no_raw_error_text():
    job=service.job
    assert job.failure_details(job.sync.ModelOutputError('全局趋势未明确写出总结日期'))['validation_code']=='trend_cutoff'
    assert job.failure_details(job.sync.ModelOutputError('增量摘要的目标日行包含未知日期'))['validation_code']=='day_line_unknown_date'
    exc=job.sync.SyncError('InternalServerError private')
    exc.http_status=502
    result=job.failure_details(exc)
    assert result['category']=='gateway' and result['http_status']==502 and 'private' not in str(result)


def test_reuse_and_review_routing_preserves_limits(monkeypatch):
    gate=service.worker.p.gate
    pool=mixed_pool(monkeypatch)
    day=dt.date(2026,12,27)
    cfg=dict(model=gate.SEU_PRIMARY,backfill_cutoff=day+dt.timedelta(days=1))
    ctx=dict(kind='daily',target_date=str(day),daily_generator_model=gate.SEU_PRIMARY,
             review_scope=gate.INCREMENTAL_SCOPE,source_contract=service.job.sync.DAILY_SOURCE_CONTRACT,
             generation_configuration_sha256='test')
    monkeypatch.setattr(service,'packet_for',lambda *a:(None,None,dict(publication_context=ctx),'k'))
    monkeypatch.setattr(service.worker,'review_slot',lambda *a:dict(status='reviewed',reviewer_model=a[-1]))
    def run(last):
        return service.process('p','p',day,gate.BACKFILL_REVIEWER,cfg,pool[0],{'k':last})
    last=dict(error_type='ReviewRejected',reviewer_model=gate.SEU_PRIMARY,
              attempt_date=service.worker.policy.now().astimezone(service.worker.policy.TZ).date().isoformat(),
              attempts_today=1)
    assert run(last)['reviewer_model']==gate.SEU_PRIMARY
    assert run(dict(last,error_type='InternalServerError'))['reviewer_model']==gate.BACKFILL_REVIEWER
    assert run(dict(last,attempts_today=3))['defer_reason']=='daily_limit'
    assert run(dict(last,status='readback_failed'))['defer_reason']=='publication_guard'
    cfg['cooling_models']=(gate.SEU_PRIMARY,)
    assert run(last)['defer_reason']=='reviewer_cooldown'
    cfg.pop('cooling_models')
    ctx.update(daily_generator_model=gate.BACKFILL_REVIEWER)
    assert run(None)['reviewer_model']==gate.SEU_PRIMARY


def test_shared_clock_retains_order_units_and_missing():
    sync=service.job.sync
    rows=["呼吸机类型：12:49 有创通气； 13:00 有创通气；次日00:00 有创通气",
          "潮气量(设定) ml：12:49 460；13:00 460；次日00:00 420",
          "吸入氧浓度 %：12:49 60；13:00 未记录；次日00:00 25",
          "心率：12:49 88；次日00:00 80"]
    text=sync.compact_monitor("\n".join(rows))
    assert text.splitlines()==["监测时间：12:49、13:00、次日00:00。","呼吸机类型：均为有创通气。",
        "潮气量(设定) ml：依次为460；460；420。","吸入氧浓度 %：依次为60；未记录；25。",rows[-1]]
    assert sync.compact_monitor(text)==text
    for other in [rows[1].replace("次日",""),rows[1].replace("13:00 460","13:00"),rows[1].replace("13:00","12:59")]:
        raw=rows[0]+"\n"+other
        assert sync.compact_monitor(raw)==raw


def test_display_labs_keeps_flags_and_source():
    sync=service.job.sync
    raw={"abnormal_labs_summary":"钠 147mmol/L 高；Gap 12.1mmol/L 原文未标状态；Lac 1.1mmol/L 正常"}
    assert sync.display_daily(raw)["abnormal_labs_summary"]=="钠 147mmol/L 高；Gap 12.1mmol/L；Lac 1.1mmol/L 正常"
    assert "原文未标状态" in raw["abnormal_labs_summary"]


def test_no_refresh_during_handoff_and_no_lost_daily_signal():
    now=dt.datetime(2027,1,2,8)
    latest=service.cutoff(now)
    old=latest-dt.timedelta(days=1)
    args=(now,old,old,2,1,float('inf'))
    assert not service.should_plan(*args,fatal=False,planning=None,draining=True)
    assert not service.should_plan(*args,fatal=False,planning=object(),draining=False)
    assert service.should_plan(*args,fatal=False,planning=None,draining=False)
    assert not service.should_plan(now,latest,latest,2,2,float('inf'),
                                   fatal=False,planning=None,draining=False)
    assert service.should_plan(now,latest,latest,2,2,0,
                               fatal=False,planning=None,draining=False)


def test_slow_502_retry_only_for_same_daily_review(monkeypatch):
    context=dict(kind='daily')
    monkeypatch.setattr(service,'packet_for',lambda *a:(None,None,dict(publication_context=context),'key'))
    gate=service.worker.p.gate
    monkeypatch.delenv('PATIENT_ARCHIVE_CONCISE_REVIEW',raising=False)
    monkeypatch.setattr(service.worker,'review_slot',lambda *a:dict(status='test',layout=gate.daily_layout()))
    today=service.worker.policy.now().astimezone(service.worker.policy.TZ).date()
    def run(**kw):
        last=dict(error_type='InternalServerError',stage='model_review',attempt_date=str(today),
                  attempts_today=1,http_status=502,gateway_elapsed_s=302)
        last.update(kw)
        return service.process('test','test',None,'m',dict(model='m'),None,{'key':last})
    assert run()['layout']==gate.concise.LAYOUT
    assert run(gateway_elapsed_s=6)['layout'] is None
    assert run(stage='generation')['layout'] is None
    assert run(http_status=503)['layout'] is None
    assert run(attempt_date=str(today-dt.timedelta(days=1)))['layout'] is None
    assert run(attempts_today=5)['defer_reason']=='daily_limit'
    context['kind']='bootstrap'
    assert run()['layout'] is None
    assert not gate.repeat_review.get()


def test_modular_retry_only_on_campus_primary_and_new_size_budget(monkeypatch):
    gate=service.worker.p.gate
    primary=gate.SEU_PRIMARY
    context=dict(kind='daily',source_contract='synthetic')
    monkeypatch.setenv('PATIENT_ARCHIVE_CONCISE_REVIEW','modular_retry')
    monkeypatch.setattr(service,'packet_for',lambda *a:(None,None,dict(publication_context=context),'key'))
    monkeypatch.setattr(service.worker,'review_slot',lambda *a:dict(status='test',
        layout=gate.daily_layout(primary),reason='完整审核证据超限'))
    today=service.worker.policy.now().astimezone(service.worker.policy.TZ).date()
    last=dict(error_type='ReviewRejected',stage='model_review',attempt_date=str(today),
              attempts_today=1,size_block=service.review_budget())
    def run(previous):
        return service.process('test','test',None,primary,dict(model=primary),None,{'key':previous})
    assert run(None)['layout'] is None
    assert gate.daily_layout(gate.BACKFILL_REVIEWER,retry=True)==gate.concise.LAYOUT
    result=run(last)
    assert result['layout']==result['requested_review_layout']==gate.modules.LAYOUT
    assert result['size_block']==service.review_budget(gate.modules.LAYOUT)
    assert run(dict(last,size_block=result['size_block']))['status']=='oversize_deferred'
    assert run(dict(last,attempts_today=3))['status']=='deferred'
    assert not gate.repeat_review.get()

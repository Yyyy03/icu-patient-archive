import copy
import datetime as dt
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
import daily_deepseek_policy as policy
import run_deepseek_reviews as job

NOW = dt.datetime(2026,11,16,0,tzinfo=dt.timezone.utc)

def test_legacy_failure_is_not_a_permanent_skip():
    assert policy.eligible({'status':'held_or_failed'},NOW,3)

@pytest.mark.parametrize('event',[
    {'status':'published_verified'}, {'status':'readback_failed'},
    {'status':'held_or_failed','requires_source_confirmation':True},
    {'status':'held_or_failed','reason':'审核模型要求待核，未发布'},
])
def test_success_and_real_source_holds_are_not_retried(event):
    assert not policy.eligible(event,NOW,3)

def test_retry_budget_resets_on_next_beijing_day():
    event={'status':'held_or_failed','attempt_date':'2026-11-16','attempts_today':3}
    assert not policy.eligible(event,NOW,3)
    assert policy.eligible(event,NOW+dt.timedelta(days=1),3)

def test_retry_has_backoff_and_counts_only_actual_attempts():
    event=policy.record_attempt(None,{'status':'held_or_failed'},NOW,60)
    assert event['attempts_today']==1
    assert not policy.eligible(event,NOW,3)
    assert policy.eligible(event,NOW+dt.timedelta(seconds=60),3)

@pytest.fixture
def run_env(monkeypatch,tmp_path):
    out=tmp_path/'output/deepseek_review';out.mkdir(parents=True)
    state=tmp_path/'holds.json';state.write_text('{"known_source_blocked_refs":[]}',encoding='utf-8')
    monkeypatch.setattr(job,'ROOT',tmp_path);monkeypatch.setattr(job,'OUT',out);monkeypatch.setattr(job,'STATE',state)
    monkeypatch.setattr(job.p.settings,'configure',Mock())
    monkeypatch.setattr(job.p.gate,'review_config',lambda:{'backend':'deepseek_api','model':'deepseek-flash'})
    monkeypatch.setattr(job.policy,'now',lambda:NOW)
    monkeypatch.setattr(job,'job_lock',Mock(return_value=Mock()))
    generation=Mock(return_value=Mock(returncode=1))
    monkeypatch.setattr(job.subprocess,'run',generation)
    return out,generation

def pending_snapshot():
    return dict(remaining_patient_days=1,remaining_patients=1,publication_unreviewed_patients=1,
        source_blocked_patients=0,actionable_pending_patients=1,all_completed=False)

def done_snapshot():
    return dict(remaining_patient_days=0,remaining_patients=0,publication_unreviewed_patients=0,
        source_blocked_patients=0,actionable_pending_patients=0,all_completed=True)

def test_daily_repeats_generation_after_publish_until_database_is_current(run_env,monkeypatch):
    out,generation=run_env
    review=Mock(side_effect=[[{'status':'published_verified','attempted':True}],[]])
    monkeypatch.setattr(job,'review_batch',review)
    monkeypatch.setattr(job,'progress',Mock(side_effect=[pending_snapshot(),done_snapshot()]))
    assert job.main(['--daily','--drain'])==0
    assert generation.call_count==2
    assert '--through-date' in generation.call_args.args[0]
    assert '--mixed-wave' in generation.call_args.args[0]
    assert '2026-11-15' in generation.call_args.args[0]
    result=json.loads((out/'latest.json').read_text('utf-8'))
    assert result['status']=='completed_verified' and result['all_completed']


def test_mixed_wave_is_bounded_and_respects_holds_and_oldest_gap(monkeypatch):
    settings = job.p.settings
    monkeypatch.setattr(settings.sync, 'patient_log_reference', lambda pid: pid)
    today = settings.DAILY_START
    old = today - dt.timedelta(days=1)
    current = {str(i): [today] for i in range(10)}
    history = {'0': [old], 'pending': [old], 'partial': [old], 'held': [old]}
    wave = settings.mixed_wave(current, history, {'held','1'}, {}, 4, {'pending'})
    assert list(wave) == ['0','2','3','partial']
    assert wave['0'] == [old,today]
    second = settings.mixed_wave(current, history, {'held','1'}, dict.fromkeys(wave,1), 4)
    assert not set(second).intersection(wave) and 'pending' in second
    assert settings.mixed_wave({}, history, set(history), {}) == {}


def test_history_query_keeps_unfinished_bootstrap_but_not_legacy_imports():
    settings = job.p.settings
    c = MagicMock()
    cur = c.cursor.return_value.__enter__.return_value
    cutoff = settings.DAILY_START - dt.timedelta(days=5)
    cur.fetchall.return_value = [{'patient_id':'A','day':cutoff}]
    assert settings.history_gaps(c,cutoff) == {'A':[cutoff]}
    sql, bounds = cur.execute.call_args.args
    assert bounds == (cutoff + dt.timedelta(days=1),)*2
    assert 'a.patient_id IS NULL' in sql and "='bootstrap'" in sql and "='imported'" in sql


def test_review_order_keeps_both_queues_moving():
    def packet(i, day):
        return (i,None,{'publication_context':{'target_date':day}})
    items = [packet(i,'2026-12-01') for i in range(6)] + [packet(6,'2024-01-01')]
    assert [x[0] for x in job.review_order(items)] == [0,1,2,6,3,4,5]
    assert list(job.review_order(items[-1:])) == items[-1:]

def test_pending_queue_is_not_reported_as_success(run_env,monkeypatch):
    out,_=run_env
    monkeypatch.setattr(job,'review_batch',Mock(return_value=[]))
    monkeypatch.setattr(job,'progress',Mock(return_value=pending_snapshot()))
    assert job.main(['--daily','--drain'])==2
    result=json.loads((out/'latest.json').read_text('utf-8'))
    assert not result['all_completed'] and result['status']=='incomplete_review'

def test_readback_failure_stops_further_cycles(run_env,monkeypatch):
    _,generation=run_env
    monkeypatch.setattr(job,'review_batch',Mock(return_value=[{'status':'readback_failed'}]))
    monkeypatch.setattr(job,'progress',Mock(return_value=pending_snapshot()))
    assert job.main(['--daily','--drain'])==2
    assert generation.call_count==1

def test_old_stale_retry_entries_do_not_spin_forever(run_env,monkeypatch):
    out,generation=run_env
    old={'old':{'patient_ref':'anonymous','status':'held_or_failed','next_attempt_after':(NOW-dt.timedelta(days=1)).isoformat()}}
    (out/'attempts.json').write_text(json.dumps(old),encoding='utf-8')
    monkeypatch.setattr(job,'review_batch',Mock(return_value=[]))
    monkeypatch.setattr(job,'progress',Mock(return_value=pending_snapshot()))
    assert job.main(['--daily','--drain'])==2
    assert generation.call_count==1

def test_wrong_backend_never_starts_generation(run_env,monkeypatch):
    _,generation=run_env
    monkeypatch.setattr(job.p.gate,'review_config',lambda:{'backend':'current_chatgpt'})
    with pytest.raises(SystemExit):job.main(['--daily'])
    generation.assert_not_called()

@pytest.fixture
def one(monkeypatch,tmp_path):
    monkeypatch.setattr(job,'OUT',tmp_path)
    c=MagicMock();monkeypatch.setattr(job.p.db,'connect_database',lambda:c)
    monkeypatch.setattr(job,'fresh',lambda *_:True)
    monkeypatch.setattr(job.p.db,'fetch_patient_daily_archives',lambda *_:[])
    packet={'patient_ref':'anonymous','sources':[{'source_id':'source','text':'来源记载继续监测。'}],
        'candidate':{'chapter5':{'field':'继续监测'}},'publication_context':{'kind':'daily'}}
    packet['evidence_sha256']=job.p.gate.source_hash(packet['sources'])
    packet['candidate_sha256']=job.p.gate.source_hash(packet['candidate'])
    item=((),tmp_path/'packet.json',packet,'packet_hash')
    publish=Mock();monkeypatch.setattr(job.p,'publish',publish)
    return item,publish

def test_rejected_model_cannot_write_to_database(one,monkeypatch):
    item,publish=one
    monkeypatch.setattr(job.p.gate,'review_and_repair',Mock(side_effect=job.p.gate.ReviewRejected('not approved')))
    result=job.review_one(item,{'anonymous':'synthetic'},{'model':'deepseek-flash'})
    assert result['status']=='held_or_failed'
    publish.assert_not_called()

def test_missing_gateway_model_stops_review_without_publishing(one,monkeypatch):
    class NotFoundError(Exception):
        pass
    item,publish=one
    monkeypatch.setattr(job.p.gate,'review_and_repair',Mock(side_effect=NotFoundError()))
    result=job.review_one(item,{'anonymous':'synthetic'},{'model':'deepseek-flash'})
    assert result['fatal_configuration'] and result['status']=='held_or_failed'
    publish.assert_not_called()

def test_published_case_only_counts_after_exact_readback(one,monkeypatch):
    item,publish=one
    monkeypatch.setattr(job.p.gate,'review_and_repair',Mock(return_value=({}, {'rounds':[{'verdict':'approved'}]})))
    monkeypatch.setattr(job,'readback',Mock(return_value={'exact_body':True,'fingerprint':True}))
    result=job.review_one(item,{'anonymous':'synthetic'},{'model':'deepseek-flash'})
    publish.assert_called_once();assert result['status']=='published_verified'

def test_exception_after_commit_is_not_safe_to_republish(one,monkeypatch):
    item,publish=one
    monkeypatch.setattr(job.p.gate,'review_and_repair',Mock(return_value=({}, {'rounds':[]})))
    monkeypatch.setattr(job,'readback',Mock(side_effect=RuntimeError('readback unavailable')))
    result=job.review_one(item,{'anonymous':'synthetic'},{'model':'deepseek-flash'})
    assert result['status']=='readback_failed'
    assert not policy.eligible(result,NOW,3)

def test_deepseek_contract_repair_still_requires_two_independent_valid_rounds(monkeypatch,tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(job.p.gate,'review_config',lambda:{'backend':'deepseek_api','model':'deepseek-flash'})
    monkeypatch.setattr(job.p.gate,'local_gate',lambda _:[])
    candidate={'chapter5':{key:'保持原稿' for key in job.p.gate.FIELDS}}
    coverage={'chapter5.'+key:[{'source_id':'raw','quote':'来源记载继续监测'}] for key in job.p.gate.FIELDS}
    approved={'verdict':'approved','issues':[],'candidate':candidate,'coverage':coverage}
    invalid=copy.deepcopy(approved);invalid['coverage']={}
    response=Mock(side_effect=[invalid,copy.deepcopy(approved),copy.deepcopy(approved)])
    body,receipt=job.p.gate.review_and_repair(candidate,[{'source_id':'raw','text':'来源记载继续监测。'}],
        'anonymous',requester=response,api_review=True)
    assert response.call_count==3 and len(receipt['rounds'])==2 and body==candidate
    payload=json.loads(response.call_args.args[0][1]['content'])
    assert set(payload['response_contract']['required_coverage_keys'])==set(coverage)
    assert not payload['local_issues']

@pytest.fixture
def batch_env(run_env,monkeypatch):
    out,_=run_env
    queue=job.ROOT/'output/gpt_review_queue';queue.mkdir()
    connection=MagicMock();cursor=connection.cursor.return_value.__enter__.return_value
    cursor.fetchall.return_value=[{'patient_id':'synthetic'}]
    monkeypatch.setattr(job.p.db,'connect_database',lambda:connection)
    monkeypatch.setattr(job.p.gate,'install_database_guard',Mock())
    monkeypatch.setattr(job.p.settings,'acquire_lock',Mock(return_value=Mock()))
    monkeypatch.setattr(job.p.sync,'patient_log_reference',lambda _: 'anonymous')
    monkeypatch.setattr(job,'fresh',lambda *_:True)
    worker=Mock(side_effect=lambda item,ids,cfg:dict(patient_ref='anonymous',packet_sha256=item[3],status='held_or_failed',attempted=True))
    monkeypatch.setattr(job,'review_one',worker)
    packet={'patient_ref':'anonymous','status':'pending_current_chatgpt',
        'candidate':{'chapter5':{'field':'draft'}},'sources':[{'source_id':'raw','text':'原文'}],
        'publication_context':{'kind':'daily','review_scope':job.p.gate.INCREMENTAL_SCOPE}}
    (queue/'one.json').write_text(json.dumps(packet),encoding='utf-8')
    args=SimpleNamespace(max_attempts=3,limit=0,review_workers=4,retry_base_seconds=60)
    return packet,queue,worker,args

def test_bootstrap_only_excludes_daily_and_nonpending_packets(batch_env):
    packet,queue,worker,args=batch_env
    args.bootstrap_only=True
    job.review_batch({'model':'deepseek-flash'}, {}, args, {'events':[]}, time.monotonic()+30)
    worker.assert_not_called()
    packet['publication_context']['kind']='bootstrap'
    packet['status']='blocked_source_confirmation'
    (queue/'one.json').write_text(json.dumps(packet),encoding='utf-8')
    job.review_batch({'model':'deepseek-flash'}, {}, args, {'events':[]}, time.monotonic()+30)
    worker.assert_not_called()
    packet['status']='pending_current_chatgpt'
    (queue/'one.json').write_text(json.dumps(packet),encoding='utf-8')
    job.review_batch({'model':'deepseek-flash'}, {}, args, {'events':[]}, time.monotonic()+30)
    worker.assert_called_once()


def test_bootstrap_only_cannot_generate_daily():
    with pytest.raises(SystemExit):
        job.main(['--daily','--bootstrap-only'])


def test_same_patient_never_has_parallel_publications(batch_env):
    packet,queue,worker,args=batch_env
    other=copy.deepcopy(packet);other['candidate']['chapter5']['field']='another draft'
    (queue/'two.json').write_text(json.dumps(other),encoding='utf-8')
    report={'events':[]};ledger={}
    job.review_batch({'model':'deepseek-flash'},ledger,args,report,time.monotonic()+30)
    assert worker.call_count==1
    assert len(ledger)==1

def test_batch_retries_old_failed_packet(batch_env):
    packet,_,worker,args=batch_env
    ledger={job.p.gate.source_hash(packet):{'status':'held_or_failed','patient_ref':'anonymous'}}
    job.review_batch({'model':'deepseek-flash'},ledger,args,{'events':[]},time.monotonic()+30)
    worker.assert_called_once()
    assert next(iter(ledger.values()))['attempts_today']==1

def test_cooling_down_packet_is_tracked_without_model_call(batch_env):
    packet,_,worker,args=batch_env
    key=job.p.gate.source_hash(packet)
    ledger={key:policy.record_attempt(None,{'status':'held_or_failed','patient_ref':'anonymous'},NOW,60)}
    report={'events':[]}
    job.review_batch({'model':'deepseek-flash'},ledger,args,report,time.monotonic()+30)
    worker.assert_not_called()
    assert key in report['retry_pending_keys']

def test_stale_failed_packet_is_not_queued_for_retry(batch_env,monkeypatch):
    packet,_,worker,args=batch_env
    monkeypatch.setattr(job,'fresh',lambda *_:False)
    ledger={job.p.gate.source_hash(packet):policy.record_attempt(None,{'status':'held_or_failed','patient_ref':'anonymous'},NOW,60)}
    report={'events':[]}
    job.review_batch({'model':'deepseek-flash'},ledger,args,report,time.monotonic()+30)
    worker.assert_not_called();assert not report['retry_pending_keys']

def test_model_call_holds_no_database_connection_and_publish_reconnects(one,monkeypatch):
    item,publish=one
    first,second,third=Mock(),Mock(),MagicMock()
    monkeypatch.setattr(job.p.db,'connect_database',Mock(side_effect=[first,second,third]))
    def model(*args,**kwargs):
        first.close.assert_called_once()
        return {},{'rounds':[]}
    monkeypatch.setattr(job.p.gate,'review_and_repair',model)
    monkeypatch.setattr(job,'readback',lambda *_:{'body':True})
    event=job.review_one(item,{'anonymous':'synthetic'},{'model':'deepseek-flash'})
    assert event['status']=='published_verified'
    assert publish.call_args.args[0] is second


def test_disconnected_readback_reconnects_without_publishing_again(one, monkeypatch):
    item, publish = one
    disconnected, fresh = MagicMock(), MagicMock()
    connect = Mock(side_effect=[Mock(), Mock(), disconnected, fresh])
    monkeypatch.setattr(job.p.db, 'connect_database', connect)
    monkeypatch.setattr(job.p.gate, 'review_and_repair', Mock(return_value=({}, {'rounds': []})))
    read = Mock(side_effect=[RuntimeError(2013, 'connection lost'), {'exact_body': True}])
    monkeypatch.setattr(job, 'readback', read)
    monkeypatch.setattr(job.time, 'sleep', Mock())

    event = job.review_one(item, {'anonymous': 'synthetic'}, {'model': 'deepseek-flash'})

    assert event['status'] == 'published_verified'
    assert read.call_args_list[0].args[0] is disconnected
    assert read.call_args_list[1].args[0] is fresh
    publish.assert_called_once()
    disconnected.close.assert_called_once()
    fresh.rollback.assert_called_once()

def test_lost_connection_cleanup_does_not_hide_publication_failure(one,monkeypatch):
    item,publish=one
    first,second=Mock(),Mock()
    monkeypatch.setattr(job.p.db,'connect_database',Mock(side_effect=[first,second]))
    second.rollback.side_effect=RuntimeError('connection already lost')
    second.close.side_effect=RuntimeError('connection already closed')
    monkeypatch.setattr(job.p.gate,'review_and_repair',lambda *_args,**_kwargs:({}, {'rounds':[]}))
    class CommitConnectionLost(Exception):pass
    publish.side_effect=CommitConnectionLost(2013,'private SQL content must not enter diagnostics')
    event=job.review_one(item,{'anonymous':'synthetic'},{'model':'deepseek-flash'})
    assert event['error_type']=='CommitConnectionLost'
    assert event['status']=='readback_failed'
    assert event['database_error_code']==2013
    assert event['failure_stack']
    assert all(set(frame)=={'file','line','function'} for frame in event['failure_stack'])
    assert 'private SQL content' not in json.dumps(event)
    assert not policy.eligible(event,NOW,3)

def test_evening_catchup_leaves_next_morning_slot_available():
    evening=dt.datetime(2026,11,16,19,30,tzinfo=policy.TZ)
    seconds=policy.runtime_budget_seconds(evening,18)
    assert evening+dt.timedelta(seconds=seconds)==dt.datetime(2026,11,17,7,tzinfo=policy.TZ)
    assert policy.runtime_budget_seconds(NOW,18)==18*3600

def test_readback_quarantine_blocks_other_packets_for_same_patient(batch_env):
    _,_,worker,args=batch_env
    ledger={'different_packet_hash':{'patient_ref':'anonymous','status':'readback_failed'}}
    job.review_batch({'model':'deepseek-flash'},ledger,args,{'events':[]},time.monotonic()+30)
    worker.assert_not_called()

def test_review_first_does_not_wait_for_all_draft_generation(run_env,monkeypatch):
    _,generation=run_env
    def inspect(*args):
        generation.assert_not_called()
        return [{'status':'published_verified','attempted':True}]
    monkeypatch.setattr(job,'review_batch',inspect)
    monkeypatch.setattr(job,'progress',lambda *_:done_snapshot())
    assert job.main(['--daily','--drain','--review-first'])==0

def test_recent_incremental_packet_is_prioritized(batch_env):
    packet,queue,worker,args=batch_env
    packet['publication_context']['target_date']='2026-10-01'
    (queue/'one.json').write_text(json.dumps(packet),encoding='utf-8')
    recent=copy.deepcopy(packet);recent['publication_context']['target_date']='2026-11-15'
    (queue/'recent.json').write_text(json.dumps(recent),encoding='utf-8')
    job.review_batch({'model':'deepseek-flash'},{},args,{'events':[],'through_date':'2026-11-15'},time.monotonic()+30)
    assert worker.call_args.args[0][2]['publication_context']['target_date']=='2026-11-15'

def test_known_prewrite_model_validation_error_is_not_unknown_commit(one,monkeypatch):
    item,publish=one
    monkeypatch.setattr(job.p.gate,'review_and_repair',lambda *_args,**_kwargs:({}, {'rounds':[]}))
    publish.side_effect=job.p.sync.ModelOutputError('转入后病情存在非标准逐日行')
    event=job.review_one(item,{'anonymous':'synthetic'},{'model':'deepseek-flash'})
    assert event['status']=='held_or_failed'
    assert event['publication_failed_before_write']

@pytest.mark.parametrize("model", ["glm5.3-flash","qwen4-35b-a3b"])
def test_extra_review_slot_is_scoped_to_bootstrap(monkeypatch,model):
    gate=job.p.gate
    for k,v in dict(REVIEW_PROVIDER="deepseek", REVIEW_BASE_URL="https://openapi.seu.edu.cn/v1",
                    REVIEW_API_KEY="synthetic", REVIEW_MODEL="DeepSeek-V4.1-Flash", MULTI_BOOTSTRAP="1").items():
        monkeypatch.setenv("PATIENT_ARCHIVE_"+k,v)
    cfg=gate.review_config()
    item=(None,None,{"publication_context":{"kind":"bootstrap"}},None)
    def check(*_):
        assert gate.review_config()["model"]==model
        return {}
    monkeypatch.setattr(job,"review_one",check)
    assert job.review_slot(item,{},cfg,model)["reviewer_model"]==model
    assert gate.review_config()==cfg
    item[2]["publication_context"]["kind"]="daily"
    with pytest.raises(ValueError):
        job.review_slot(item,{},cfg,model)
    assert gate.bootstrap_model.get() is None
    assert gate.review_origin(model)=="seu_api"
    with pytest.raises(gate.ReviewRejected):
        job.p.api_provenance({},{"reviewer_model":model},{})

def test_source_hold_before_request_remains_blocked_without_counting_api_attempt(run_env):
    ledger={}
    event=dict(patient_ref='synthetic',status='held_or_failed',reason='要求待核',attempted=False)
    job.save_review_event(ledger,'key',event,60)
    assert not policy.retryable(ledger['key'],policy.now(),3)
    assert policy.attempts_today(ledger['key'],policy.now())==0
    job.save_review_event(ledger,'stale',dict(status='stale_packet',attempted=False),60)
    assert 'stale' not in ledger

def test_missing_day_reservations_preserve_rotation_and_holds(monkeypatch):
    j=job.p.settings
    monkeypatch.setattr(j.sync,'patient_log_reference',lambda p:p)
    today=j.DAILY_START
    old=today-dt.timedelta(days=1)
    current={str(i):[today] for i in range(10)}
    history={'old':[old],'import':[old],'0':[old]}
    archived={str(i):{old} for i in range(10)}
    archived.update({'old':{today},'import':{old}})
    wave=j.mixed_wave(current,history,{'1'}, {'old':8,'2':5},8,(),archived)
    assert len(wave)==8 and '1' not in wave and '2' not in wave
    assert 'old' in wave and 'import' in wave and wave['0']==[old,today]
    assert sum(min(days) not in archived[pid] for pid,days in wave.items())==6

import datetime as dt
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import supervise_daily_deepseek as supervisor

NOW=dt.datetime(2026,11,17,0,tzinfo=dt.timezone.utc)

def fresh(status,complete=False):
    return dict(supervisor_run_id='new',status=status,all_completed=complete,finished_at=NOW.isoformat())

@pytest.mark.parametrize('status',list(supervisor.NO_RESTART))
def test_business_holds_do_not_restart(status):
    assert supervisor.classify(2,fresh(status),'new')=='needs_attention'

def test_completion_requires_the_current_child_report():
    assert supervisor.classify(0,fresh('completed_verified',True),'new')=='completed'
    assert supervisor.classify(0,fresh('completed_verified',True),'other')=='restart'
    assert supervisor.classify(0,None,'new')=='restart'

def test_crash_restarts_but_existing_job_does_not():
    assert supervisor.classify(1,fresh('failed'),'new')=='restart'
    assert supervisor.classify(75,None,'new')=='already_running'

def test_session_survives_midnight_without_resetting_budget_or_cutoff():
    evening=dt.datetime(2026,11,16,22,tzinfo=supervisor.policy.TZ)
    session=supervisor.session_for(None,evening,18)
    session['restart_count']=2
    after_midnight=dt.datetime(2026,11,17,1,tzinfo=supervisor.policy.TZ)
    resumed=supervisor.session_for(session,after_midnight,18)
    assert resumed['session_id']==session['session_id']
    assert resumed['restart_count']==2 and resumed['through_date']=='2026-11-15'
    assert resumed['not_after']==session['not_after']
    next_day=supervisor.session_for(session,NOW,18)
    assert next_day['session_id']!=session['session_id']
    assert next_day['through_date']=='2026-11-16' and next_day['restart_count']==0

@pytest.fixture
def env(monkeypatch,tmp_path):
    monkeypatch.setattr(supervisor,'ROOT',tmp_path)
    monkeypatch.setattr(supervisor,'OUT',tmp_path/'supervisor')
    monkeypatch.setattr(supervisor,'WORKER_REPORT',tmp_path/'worker.json')
    monkeypatch.setattr(supervisor.policy,'now',lambda:NOW)
    return tmp_path

def test_child_crash_is_restarted_once_then_verified(env,monkeypatch):
    calls=[]
    def run(arguments,environment,remaining):
        calls.append(arguments)
        status='failed' if len(calls)==1 else 'completed_verified'
        supervisor.WORKER_REPORT.write_text(json.dumps(dict(supervisor_run_id=environment['PATIENT_ARCHIVE_SUPERVISOR_RUN_ID'],
            status=status,all_completed=status=='completed_verified',finished_at=NOW.isoformat())),encoding='utf-8')
        return 1 if len(calls)==1 else 0
    monkeypatch.setattr(supervisor,'run_worker',run)
    assert supervisor.main(['--restart-delay-seconds','0'])==0
    assert len(calls)==2
    assert calls[0][calls[0].index('--through-date')+1]=='2026-11-16'
    result=json.loads((supervisor.OUT/'latest.json').read_text('utf-8'))
    assert result['status']=='completed' and result['restart_count']==1

def test_restart_limit_is_persistent_across_supervisor_invocations(env,monkeypatch):
    calls=[]
    monkeypatch.setattr(supervisor,'run_worker',lambda *args:(calls.append(1) or 1))
    assert supervisor.main(['--max-restarts','2','--restart-delay-seconds','0'])==0
    assert len(calls)==3
    assert supervisor.main(['--max-restarts','2','--restart-delay-seconds','0'])==0
    assert len(calls)==3
    result=json.loads((supervisor.OUT/'latest.json').read_text('utf-8'))
    assert result['status']=='restart_limit_reached' and not result['all_completed']

def test_readback_failure_preserves_worker_exit_code_and_never_restarts(env,monkeypatch):
    calls=[]
    def run(arguments,environment,remaining):
        calls.append(1)
        report=fresh('readback_failed');report['supervisor_run_id']=environment['PATIENT_ARCHIVE_SUPERVISOR_RUN_ID']
        supervisor.WORKER_REPORT.write_text(json.dumps(report),encoding='utf-8')
        return 2
    monkeypatch.setattr(supervisor,'run_worker',run)
    assert supervisor.main([])==0
    assert len(calls)==1
    result=json.loads((supervisor.OUT/'latest.json').read_text('utf-8'))
    assert result['worker_exit_code']==2 and result['status']=='needs_attention'
    assert not result['all_completed']

def test_expired_budget_does_not_spawn_worker(env,monkeypatch):
    supervisor.OUT.mkdir()
    session=supervisor.session_for(None,NOW,18)
    session['not_after']=(NOW-dt.timedelta(seconds=1)).isoformat()
    (supervisor.OUT/'session.json').write_text(json.dumps(session),encoding='utf-8')
    calls=[];monkeypatch.setattr(supervisor,'run_worker',lambda *args:calls.append(1))
    assert supervisor.main([])==0 and not calls

def test_real_subprocess_crash_recovery_without_database_or_model(env,monkeypatch):
    worker=env/'fake_worker.py'
    worker.write_text('''import json,os,sys
from pathlib import Path
p=Path("count.txt")
n=int(p.read_text())+1 if p.exists() else 1
p.write_text(str(n))
ok=n>1
Path("worker.json").write_text(json.dumps(dict(supervisor_run_id=os.environ["PATIENT_ARCHIVE_SUPERVISOR_RUN_ID"],finished_at="finished",status="completed_verified" if ok else "failed",all_completed=ok)))
raise SystemExit(0 if ok else 1)
''',encoding='utf-8')
    monkeypatch.setattr(supervisor,'WORKER',worker)
    assert supervisor.main(['--restart-delay-seconds','0'])==0
    assert (env/'count.txt').read_text()=='2'
    result=json.loads((supervisor.OUT/'latest.json').read_text('utf-8'))
    assert result['all_completed'] and result['restart_count']==1

def test_real_subprocess_is_stopped_when_runtime_budget_expires(env,monkeypatch):
    worker=env/'sleep_worker.py';worker.write_text('import time\ntime.sleep(30)\n',encoding='utf-8')
    monkeypatch.setattr(supervisor,'WORKER',worker)
    assert supervisor.run_worker([],dict(__import__('os').environ),0.2) is None

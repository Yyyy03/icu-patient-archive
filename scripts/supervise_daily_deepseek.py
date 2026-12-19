"""Windows daily-job supervisor: restart crashes, never manufacture approvals.

Task Scheduler also restarts this supervisor if it crashes. Expected business
holds exit operationally cleanly, with the worker's nonzero result preserved in
the supervisor report. An operational exit is not clinical completion.
"""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import uuid

import daily_deepseek_policy as policy

ROOT=Path(__file__).resolve().parents[1]
OUT=ROOT/'output/deepseek_review/supervisor'
WORKER=ROOT/'scripts/run_deepseek_reviews.py'
WORKER_REPORT=ROOT/'output/deepseek_review/latest.json'
DEFAULT_ARGS=['--daily','--drain','--review-first','--limit','10','--review-workers','4',
              '--max-attempts','3','--retry-base-seconds','60']
NO_RESTART={
    'incomplete','incomplete_review','blocked_source_confirmation',
    'blocked_readback_reconciliation','readback_failed','review_configuration_failed',
    'runtime_limit_incomplete',
}

def write(path,value):
    temporary=path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    temporary.replace(path)

def load(path):
    try:return json.loads(path.read_text('utf-8'))
    except FileNotFoundError:return None

def acquire_lock():
    handle=(OUT/'supervisor.lock').open('a+b')
    try:
        if os.name=='nt':
            import msvcrt
            if not handle.read(1):handle.write(b'0');handle.flush()
            handle.seek(0);msvcrt.locking(handle.fileno(),msvcrt.LK_NBLCK,1)
        else:
            import fcntl
            fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except OSError:
        handle.close();raise
    return handle

def session_for(previous,timestamp,hours):
    local=timestamp.astimezone(policy.TZ)
    if previous:
        # A native restart across midnight continues the original cutoff and budget.
        new_daily_slot=previous['schedule_date']!=local.date().isoformat() and local.hour>=8
        if not new_daily_slot:return previous
    budget=policy.runtime_budget_seconds(timestamp,hours)
    return dict(session_id=uuid.uuid4().hex,schedule_date=local.date().isoformat(),
        started_at=timestamp.isoformat(),not_after=(timestamp+dt.timedelta(seconds=budget)).isoformat(),
        through_date=(local.date()-dt.timedelta(days=1)).isoformat(),
        restart_count=0,launch_count=0,status='starting')

def classify(returncode,report,run_id):
    if returncode==75:return 'already_running'
    fresh=isinstance(report,dict) and report.get('supervisor_run_id')==run_id and bool(report.get('finished_at'))
    if not fresh:return 'restart'
    if returncode==0 and report.get('all_completed') and report.get('status')=='completed_verified':
        return 'completed'
    if returncode==2 and report.get('status') in NO_RESTART:return 'needs_attention'
    if report.get('error_type') in {'AuthenticationError','PermissionDeniedError','ReviewUnavailable'}:
        return 'needs_attention'
    if report.get('status')=='generation_failed' and report.get('generation_exit_code')==2:
        return 'needs_attention'
    return 'restart'

def stop_tree(process):
    if process.poll() is not None:return
    if os.name=='nt':
        subprocess.run(['taskkill','/PID',str(process.pid),'/T','/F'],
            stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,check=False)
    else:
        os.killpg(process.pid,signal.SIGKILL)
    try:process.wait(timeout=10)
    except subprocess.TimeoutExpired:process.kill();process.wait(timeout=10)

def run_worker(arguments,environment,remaining):
    options=dict(cwd=ROOT,env=environment,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    if os.name=='nt':options['creationflags']=subprocess.CREATE_NO_WINDOW
    else:options['start_new_session']=True
    child=subprocess.Popen([sys.executable,'-u',str(WORKER),*arguments],**options)
    try:return child.wait(timeout=remaining)
    except subprocess.TimeoutExpired:
        stop_tree(child);return None
    finally:
        if child.poll() is None:stop_tree(child)

def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--max-restarts',type=int,default=3)
    parser.add_argument('--restart-delay-seconds',type=float,default=60)
    parser.add_argument('--max-runtime-hours',type=float,default=18)
    parser.add_argument('--worker-args',nargs=argparse.REMAINDER,default=DEFAULT_ARGS)
    args=parser.parse_args(argv)
    if not 0<=args.max_restarts<=10 or args.restart_delay_seconds<0 or args.max_runtime_hours<=0:
        parser.error('Invalid supervisor limits')
    OUT.mkdir(parents=True,exist_ok=True)
    try:mutex=acquire_lock()
    except OSError:return 0  # Another supervisor owns the run; do not spawn a worker.
    report={};operational_exit=0
    try:
        session=session_for(load(OUT/'session.json'),policy.now(),args.max_runtime_hours)
        report=dict(session_id=session['session_id'],started_at=policy.now().isoformat(),
            status='starting',all_completed=False,events=[],
            schedule_date=session['schedule_date'],through_date=session['through_date'],
            not_after=session['not_after'],restart_count=session['restart_count'])
        if session['status']=='worker_running':
            # The previous supervisor died before recording its child's result.
            session['restart_count']+=1
        while True:
            remaining=(dt.datetime.fromisoformat(session['not_after'])-policy.now()).total_seconds()
            if remaining<=0:
                report['status']='budget_exhausted';break
            if (session['restart_count']>args.max_restarts or
                session['status']=='restart_limit_reached' and session['restart_count']>=args.max_restarts):
                report['status']='restart_limit_reached';break
            wait_until=session.get('next_restart_at')
            if wait_until:
                delay=(dt.datetime.fromisoformat(wait_until)-policy.now()).total_seconds()
                if delay>0:
                    time.sleep(min(delay,30,remaining));continue
            run_id=uuid.uuid4().hex
            session.update(status='worker_running',launch_count=session['launch_count']+1,worker_run_id=run_id)
            session.pop('next_restart_at',None);write(OUT/'session.json',session)
            report.update(status='worker_running',restart_count=session['restart_count'])
            report.pop('next_restart_at',None)
            write(OUT/'latest.json',report)
            environment=os.environ.copy();environment['PATIENT_ARCHIVE_SUPERVISOR_RUN_ID']=run_id
            command=[*args.worker_args,'--through-date',session['through_date'],
                     '--max-runtime-hours',str(remaining/3600)]
            returncode=run_worker(command,environment,remaining)
            try:child_report=load(WORKER_REPORT)
            except (OSError,ValueError):child_report=None
            outcome='budget_exhausted' if returncode is None else classify(returncode,child_report,run_id)
            fresh=isinstance(child_report,dict) and child_report.get('supervisor_run_id')==run_id
            event=dict(at=policy.now().isoformat(),worker_exit_code=returncode,outcome=outcome,
                worker_status=child_report.get('status') if fresh else None,
                published_verified=child_report.get('published_verified',0) if fresh else 0)
            report['events'].append(event)
            report.update(worker_exit_code=returncode,worker_status=event['worker_status'],
                all_completed=outcome=='completed',published_verified=event['published_verified'])
            if outcome!='restart':report['status']=outcome;break
            if session['restart_count']>=args.max_restarts:
                report['status']='restart_limit_reached';break
            session['restart_count']+=1
            session.update(status='waiting_to_restart',next_restart_at=(policy.now()+dt.timedelta(seconds=args.restart_delay_seconds)).isoformat())
            report.update(status='waiting_to_restart',restart_count=session['restart_count'],next_restart_at=session['next_restart_at'])
            write(OUT/'session.json',session);write(OUT/'latest.json',report)
        session['status']=report['status'];session.pop('next_restart_at',None)
        write(OUT/'session.json',session)
    except Exception as exc:
        # No raw API/SQL exception text, patient identifiers or secrets in reports.
        report.update(status='supervisor_failed',error_type=type(exc).__name__,all_completed=False)
        operational_exit=1  # Native Task Scheduler restarts a broken supervisor.
    finally:
        report.update(finished_at=policy.now().isoformat(),operational_exit_code=operational_exit,
            operational_exit_is_not_clinical_completion=True)
        write(OUT/'latest.json',report)
        runs=OUT/'runs';runs.mkdir(exist_ok=True)
        write(runs/(policy.now().strftime('%Y%m%dT%H%M%S%fZ')+'.json'),report)
        mutex.close()
    return operational_exit

if __name__=='__main__':raise SystemExit(main())

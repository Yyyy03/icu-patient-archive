from datetime import date
import sys
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import audit_icu_coverage as audit


def row(day, start='', end='', text='', ordinal='', ward='重症医学科',number='example'):
    raw=f'病区：{ward} 住院号: {number}'
    if end:
        raw+=f' 出科时间：{end} 出科类型：转科'
    return audit.extract(dict(patient_info=raw,date=day,info_id=1,
                              operation_record=text,inspection_visit=ordinal,
                              history_illness=('入科时间：'+start if start else '')))


def profile(rows,*dates):
    return dict(records=rows,archived=list(dates),held=False,empty=[])


cut=date(2026,1,10)
a='2026-01-01'
b='2026-01-02'
c='2026-01-03'
entry=a+' 23:50:00'
exit_time=b+' 00:10:00'


def test_transfer_templates_preserve_only_explicit_event_times():
    for text in ['转入ICU 日期时间：2026 年1月1日23:50，后续处理',
                 '患者入科D1（2026-01-01 23:50转入ICU）。',
                 '于2026年1月1日23时50分转入ICU抢救治疗，转入后继续观察。']:
        x=audit.audit_patient(profile([row(a,text=text),row(b,end=exit_time)],a,b),cut)
        assert x['start']==entry and x['status']=='区间日期齐全'
        assert x['evidence'][0]['arrivals'][0][1]=='operation_record'
    for text in ['拟于2026年1月1日23时50分转入ICU抢救治疗，转入后观察。',
                 '既往患者入科D1（2026-01-01 23:50转入ICU）。',
                 '病程记录2026-01-01 23:50转入记录', '拟于2026-01-01转入ICU。']:
        x=row(a,text=text)
        assert not x['arrivals'] and not x['day_clues']


def test_history_clues_are_not_timestamps_or_extra_days():
    rec=row(a,text='患者于2026-01-01转入我科。')
    x=audit.audit_patient(profile([rec,rec,row(c,end=c+' 01:00:00')],c),cut)
    assert x['source_rows']==3 and x['source_days']==2 and x['pending_count']==1
    assert x['entry_day_clues']==[a] and not x['start'] and x['expected_days'] is None
    assert x['missing_archive']==a and x['gaps']==b
    assert [(d['day'],d['rows'],d['stored']) for d in x['timeline']]==[(a,2,False),(c,1,True)]


def test_recent_cohort_filters_ids_not_prior_source_days(monkeypatch,tmp_path):
    import parallel_archive_service as service
    import pytest
    class Fake:
        def __init__(self):
            self.queries=[]
        def cursor(self,*args):return self
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def close(self):pass
        def execute(self,sql,args=()):
            self.queries.append((sql,args))
        def fetchone(self):return {'ts':cut}
        def __iter__(self):
            if 'icu_daily_archive' in self.queries[-1][0]:
                return iter([dict(patient_id='example',archive_date=a,size=1,generation_status='imported')])
            return iter(dict(patient_id='example',date=d,patient_info='',info_id=i)
                        for i,d in enumerate([a,str(cut)]))
    conn=Fake()
    monkeypatch.setattr(service.job,'configure',lambda:None)
    monkeypatch.setattr(service.job.db,'connect_database',lambda:conn)
    monkeypatch.setattr(service.worker,'OUT',tmp_path)
    (tmp_path/'attempts.json').write_text('{}')
    monkeypatch.setattr(service.worker,'STATE',tmp_path/'blocked.json')
    service.worker.STATE.write_text('{"known_source_blocked_refs":[]}',encoding='utf8')
    result=audit.evaluate(audit.collect(cut,2))['example']
    assert result['timeline'][0]['imported'] and result['missing_archive']==str(cut)
    for sql,args in conn.queries[-2:]:
        assert 'patient_id IN (SELECT DISTINCT patient_id' in sql
        assert args==(cut,cut-audit.DAY,cut)
    with pytest.raises(ValueError):
        audit.collect(cut,0)


def test_midnight_and_correct_hospital_ward_parsing():
    r=row(a,entry,exit_time)
    assert r['numbers']==['example'] and r['wards']==['重症医学科']
    assert r['exits']==[exit_time]
    p=profile([r,row(b)],a,b)
    x=audit.audit_patient(p,cut)
    assert x['status']=='区间日期齐全' and x['expected_days']==2
    p['held']=True
    assert audit.audit_patient(p,cut)['status']=='需核对来源'


def test_icu_boundary_not_derived_from_note_or_first_record():
    r=row(a,end=exit_time,text='病程记录2026/01/01 23:59:00转入记录。',ordinal='入科D1，术后D0')
    p=profile([r,row(b)],a,b)
    x=audit.audit_patient(p,cut)
    assert x['status']=='起点线索吻合' and not x['start'] and x['expected_days'] is None
    p['records'][1]['ordinals']=[4]
    assert audit.audit_patient(p,cut)['status']=='需核对来源'


def test_source_missing_is_distinct_from_archive_missing():
    p=profile([row(a,entry,c+' 01:00:00'),row(c)],a)
    x=audit.audit_patient(p,cut)
    assert x['missing_source']==b and x['missing_archive']==c and x['gaps']==b
    assert x['status']=='区间缺来源'
    p['records'].append(row(b))
    assert audit.audit_patient(p,cut)['status']=='日档待补'


def test_discharge_date_after_source_without_known_entry():
    x=audit.audit_patient(profile([row(a,end=exit_time)],a),cut)
    assert x['exit_lag']==1 and x['status']=='疑有日期缺口'
    assert x['missing_source']=='' and not x['expected_days']


def test_different_admissions_must_not_be_joined():
    p=profile([row(a,entry,exit_time),row(c,c+' 02:00:00',c+' 03:00:00')],a,c)
    x=audit.audit_patient(p,cut)
    assert x['status']=='需核对来源' and not x['missing_source']
    assert not x['expected_days'] and len(x['exit_times'])==2


def test_invalid_times_non_icu_and_unverified_plan():
    for r in [row(a,entry,a+' 02:00:00'),row(a,entry,'2026-02-30 00:00:00'),
              row(a,entry,exit_time,ward='普通病房'),row(a,entry,'2026-01-11 01:00:00')]:
        assert audit.audit_patient(profile([r],a),cut)['status']=='需核对来源'
    for t in ('拟于','建议于','家属要求于','既往于'):
        assert not row(a,text=t+entry+'转入ICU。')['arrivals']
    assert row(a,text='患者于'+entry+'转入ICU。')['arrivals']


def test_duplicate_dates_and_blank_body():
    p=profile([row(a,entry,a+' 23:59:00')]*2,a)
    assert audit.audit_patient(p,cut)['expected_days']==1
    p['empty']=[a]
    assert audit.audit_patient(p,cut)['status']=='日档待补'
    p['archived'].append(a)
    assert audit.audit_patient(p,cut)['status']=='需核对来源'


def test_shared_hospital_reference_is_not_a_verified_stay():
    p=profile([row(a,entry,a+' 23:59:00')],a)
    res=audit.evaluate(dict(through=str(cut),profiles={'one':p,'two':p}))
    assert audit.summarize(res)['status']=={'需核对来源':2}


def test_verified_interval_requires_bound_source_and_keeps_conflicts(tmp_path):
    import pytest
    rows=[row(a),row(b,end=exit_time)]
    rows[1]['source']='2'
    p=profile(rows,a,b)
    snap=dict(through=str(cut),profiles={'one':p})
    file=tmp_path/'stays.csv'
    header='patient_id,icu_stay_id,info_id,icu_in,icu_out,source_ref\n'
    line=f'one,visit,1,{entry},{exit_time},system-row\n'
    file.write_text(header+line.replace('visit,1','visit,9'),encoding='utf8')
    with pytest.raises(ValueError):
        audit.attach_stays(snap,file)
    file.write_text(header+line+line,encoding='utf8')
    audit.attach_stays(snap,file)
    assert audit.evaluate(snap)['one']['status']=='区间日期齐全'
    rows[1]['exits']=[b+' 22:00:00']
    assert audit.evaluate(snap)['one']['status']=='需核对来源'
    rows[1]['exits']=[exit_time]
    file.write_text(header+line+line.replace('visit','visit2'),encoding='utf8')
    audit.attach_stays(snap,file)
    assert audit.evaluate(snap)['one']['status']=='需核对来源'


def test_export_keeps_local_source_references_and_escapes_formula_cells(tmp_path):
    import json
    import csv
    result=audit.audit_patient(profile([row(a,end=exit_time)],a),cut)
    audit.export_details(tmp_path,{'=1+1':result})
    saved=json.loads((tmp_path/'details.json').read_text('utf8'))
    assert saved['=1+1']['evidence'][0]['info_id']=='1'
    with (tmp_path/'patients.csv').open(encoding='utf-8-sig') as f:
        rows=list(csv.reader(f))
    assert rows[1][0]=="'=1+1" and len(rows[0])==len(rows[1])


def test_snapshot_restarts_only_for_transient_failure(monkeypatch):
    import pytest
    from pymysql.err import OperationalError
    attempts=[]
    def read(day):
        attempts.append(day)
        if len(attempts)==1:
            raise OperationalError(2013,'lost')
        return {'snapshot':'new'}
    monkeypatch.setattr(audit,'_snapshot',read)
    monkeypatch.setattr(audit.time,'sleep',lambda n:None)
    assert audit.collect(cut)=={'snapshot':'new'} and attempts==[cut,cut]
    def denied(day):
        attempts.append(day)
        raise OperationalError(1045,'denied')
    monkeypatch.setattr(audit,'_snapshot',denied)
    with pytest.raises(OperationalError):
        audit.collect(cut)
    assert len(attempts)==3

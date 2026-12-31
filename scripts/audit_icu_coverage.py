"""Read-only ICU calendar audit. Identified exports belong in the local ignored output directory."""
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
import argparse
import csv
import json
from pathlib import Path
import re
import time

from audit_icu_departures import ICU_WARD, read_fields

STAMP = r'(?<!\d)(?:19|20)\d{2}[-/年]\d{1,2}[-/月]\d{1,2}日?[ T]*\d{1,2}[:：时]\d{2}(?:[:：分]\d{2}秒?|分)?(?![\d:])'
ARRIVAL = re.compile(
    r'(?:^|[\n，,；;。 \t【])(?:入科|转入本科|转入ICU|入住ICU|入ICU|入重症医学科)时间\s*[:：]\s*(?P<label>'+STAMP+r')'
    r'|(?:^|[\n，,；;。])\s*(?:患者)?(?:已)?(?:于)?(?P<event>'+STAMP+r')\s*(?:已|正式)?'
    r'(?:转入|收入|入住|入)(?:[A-Z]?ICU|重症医学科|重症监护室)(?=$|[\s,，；;。])', re.I)
NOTE = re.compile(r'(?:^|[\r\n])\s*#*\s*病程记录[-：: ]*('+STAMP+r')\s*(?:转入记录|入科记录)')
# Distinguish an actual transfer from the timestamp of a transfer note.
# These are restricted to explicit event labels and observed completed-event forms.
ICU_EVENT = re.compile(
    r'(?:^|[\n，,；;。])\s*转入ICU\s*日期时间\s*[:：]\s*'
    r'(?P<label>'+STAMP.replace(r'\d{2}[-/年]',r'\d{2}\s*[-/年]')+r')(?=$|[，,。；;\s])'
    r'|(?:^|[\n，,；;。])\s*(?:患者)?于(?P<care>'+STAMP+r')\s*转入ICU'
    r'(?:抢救治疗|监护治疗|治疗)[，,。；;]\s*转入后'
    r'|(?:^|[\n，,；;。])\s*(?:患者)?入科\s*(?:D\d+|第\d+天)[（(](?P<inline>'+STAMP+r')\s*转入ICU[）)]',re.I)
DAY_CLUE = re.compile(
    r'(?:^|[\n，,；;。]|(?<!拟)(?<!计划)(?<!建议)(?<!既往)于)(20\d\d[-/年]\d{1,2}[-/月]\d{1,2})日?\s*(?:转入|收入|入)'
    r'(?:ICU|重症医学科|我科|本科|科)(?=$|[，,。；;\s]|治疗)',re.I)
ORDINAL = re.compile(r'(?:入科|入ICU|入住ICU)\s*(?:D\s*(\d{1,3})(?![0-9a-z])|第\s*(\d{1,3})\s*天)',re.I)
DAY = timedelta(days=1)


def stamp(value):
    try:
        text=re.sub('[年月/]', '-', value).replace('日',' ').replace('T',' ')
        text=re.sub('[时：分]',':',text.rstrip('分秒'))
        return datetime.strptime(text, '%Y-%m-%d %H:%M:%S' if text.count(':')==2 else '%Y-%m-%d %H:%M').isoformat(' ')
    except ValueError:
        return ''


def extract(row):
    """Reduce free text to evidence coordinates. Never save or print narrative."""
    # Some exports separate adjacent key/value pairs by a space only.
    master=re.sub(r'\s+(?=(?:住院号|出科时间|出科类型|病区)\s*[:：])','，',row['patient_info'] or '')
    f=read_fields(master)
    wards=f['病区']
    linked=len(wards)==1 and bool(ICU_WARD.search(next(iter(wards))))
    record=dict(day=str(row['date']),source=str(row['info_id']),icu=linked,
                numbers=sorted(f['住院号']),wards=sorted(wards),kinds=sorted(f['出科类型']),
                exits=sorted(stamp(v) for v in f['出科时间']),
                arrivals=[],notes=[],ordinals=[],day_clues=[])
    for field in ('patient_info','history_illness','operation_record','inspection_visit','chief_complaint'):
        text=row.get(field) or ''
        for m in ARRIVAL.finditer(text):
            record['arrivals'].append([stamp(m.group('label') or m.group('event')),field,m.start()])
        for m in ICU_EVENT.finditer(text):
            value=re.sub(r'\s+年','年',m[m.lastgroup])
            record['arrivals'].append([stamp(value),field,m.start()])
        for m in DAY_CLUE.finditer(text):
            try:
                day=datetime.strptime(re.sub('[年月/]','-',m[1]),'%Y-%m-%d').date()
            except ValueError:
                continue
            record['day_clues'].append(str(day))
        if field=='operation_record':
            record['notes']=sorted({stamp(m[1]) for m in NOTE.finditer(text)})
        if field=='inspection_visit':
            record['ordinals']=sorted({int(m[1] or m[2]) for m in ORDINAL.finditer(text)})
    return record


def collect(through, recent_days=None):
    from pymysql.err import OperationalError
    for attempt in range(3):
        try:
            return _snapshot(through) if recent_days is None else _snapshot(through,recent_days)
        except OperationalError as exc:
            if attempt==2 or exc.args[0] not in (2003,2006,2013,2055):
                raise
            # Never combine rows from before and after reconnecting.
            time.sleep(3*(attempt+1))


def _snapshot(through, recent_days=None):
    import parallel_archive_service as service
    from pymysql.cursors import SSDictCursor
    job=service.job
    job.configure()
    worker=service.worker
    ledger=json.loads((worker.OUT/'attempts.json').read_text('utf8'))
    holds=worker.source_holds(ledger)|worker.readback_holds(ledger)
    c=job.db.connect_database()
    profiles=defaultdict(lambda:dict(records=[],archived=[],empty=[],held=False,imported=[]))
    # Keep the snapshot consistent with the archive while publication continues.
    try:
        with c.cursor() as cur:
            cur.execute('SET TRANSACTION READ ONLY')
            cur.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
            cur.execute('SELECT NOW() AS ts')
            ts=str(cur.fetchone()['ts'])
        scope=''
        args=(through,)
        if recent_days is not None:
            if recent_days<1:
                raise ValueError('recent_days must be positive')
            # Only cohort selection is time boxed. Both detail queries include earlier dates.
            scope=""" AND patient_id IN (SELECT DISTINCT patient_id FROM patient_info
                     WHERE date BETWEEN %s AND %s AND TRIM(patient_id)<>'')"""
            args=(through,through-(recent_days-1)*DAY,through)
        with c.cursor(SSDictCursor) as cur:
            cur.execute("""SELECT patient_id,archive_date,generation_status,
                COALESCE(LENGTH(TRIM(CONCAT_WS('',orders_execution,rounds_record,progress_record,
                    abnormal_labs_summary,monitoring_data))),0) AS size
                FROM icu_daily_archive WHERE archive_date<=%s"""+scope,args)
            for r in cur:
                pid=r['patient_id']
                if not pid:
                    continue
                profiles[pid]['archived'].append(str(r['archive_date']))
                if r['generation_status']=='imported':
                    profiles[pid]['imported'].append(str(r['archive_date']))
                if not r['size']:
                    profiles[pid]['empty'].append(str(r['archive_date']))
            # Prefilter long fields on the server. Never infer admission from row creation.
            cols=['patient_id','info_id','date','patient_info']
            for field in ('operation_record','inspection_visit','history_illness','chief_complaint'):
                terms=['转入','入科','ICU','重症','入我科','入本科']
                conditions=' OR '.join(f"LOCATE('{t}', {field})>0" for t in terms)
                cols.append(f"CASE WHEN {conditions} THEN {field} END AS {field}")
            sql="SELECT "+','.join(cols)+" FROM patient_info WHERE date<=%s AND patient_id IS NOT NULL"
            cur.execute(sql+scope,args)
            for r in cur:
                pid=r['patient_id']
                if pid:
                    profiles[pid]['records'].append(extract(r))
    finally:
        c.close()
    for pid,p in profiles.items():
        p['held']=job.sync.patient_log_reference(pid) in holds
    return dict(through=str(through),snapshot=ts,profiles=profiles)


def day_ranges(days):
    """Inclusive date runs. Never bridge a day of unknown membership."""
    spans=[]
    for d in sorted(set(days)):
        if spans and d-spans[-1][1]==DAY:
            spans[-1][1]=d
        else:
            spans.append([d,d])
    return '、'.join(str(a) if a==b else f'{a} 至 {b}' for a,b in spans)


def interval(start, end):
    return {start+i*DAY for i in range((end-start).days+1)}


def flatten(records, key):
    return {item for r in records for item in r[key]}


def attach_stays(snapshot, path):
    """Optional local source export. Refuse unbound, ambiguous or edited links."""
    profiles=snapshot['profiles']
    owners={}
    bound=defaultdict(list)
    with Path(path).open(encoding='utf-8-sig',newline='') as f:
        fields={'patient_id','icu_stay_id','info_id','icu_in','icu_out','source_ref'}
        reader=csv.DictReader(f)
        if set(reader.fieldnames or [])!=fields or len(reader.fieldnames)!=len(fields):
            raise ValueError('ICU来源映射表头不符')
        for i,r in enumerate(reader,2):
            pid=r['patient_id']
            rows=profiles.get(pid,{}).get('records',[])
            start=stamp(r['icu_in'] or '')
            end=stamp(r['icu_out'] or '')
            hits=[x for x in rows if x['source']==r['info_id']]
            if (None in r or not all((s or '').strip() for s in r.values())
                    or len(hits)!=1 or not hits[0]['icu'] or not start or not end or end<start
                    or not start[:10]<=hits[0]['day']<=end[:10]
                    or owners.setdefault(r['icu_stay_id'],pid)!=pid):
                raise ValueError(f'第{i}行的 ICU 来源、事件或时间无法对应')
            if r not in bound[pid]:
                bound[pid].append(r)
    for pid,items in bound.items():
        profiles[pid]['stays']=items


def audit_patient(profile, through, shared=()):
    records=profile['records']
    source={date.fromisoformat(r['day']) for r in records}
    archived=set(map(date.fromisoformat,profile['archived']))
    first,last=min(source),max(source)
    internal=interval(first,last)-source
    flags=[]
    numbers=flatten(records,'numbers')
    wards=flatten(records,'wards')
    icu={date.fromisoformat(r['day']) for r in records if r['icu'] and len(r['numbers'])==1}
    if len(numbers)!=1 or numbers.intersection(shared):
        flags.append('住院号缺失或映射不唯一')
    if len(wards)!=1 or source-icu:
        flags.append('病区或住院号未逐日对应')
    exits=flatten(records,'exits')
    arrivals={v[0] for r in records for v in r['arrivals']}
    day_clues={v for r in records for v in r.get('day_clues',[])}
    stays=profile.get('stays',[])
    if len(stays)>1:
        flags.append('多个ICU来源区间，须分次核对')
    for stay in stays:
        arrivals.add(stamp(stay['icu_in']))
        exits.add(stamp(stay['icu_out']))
    notes=flatten(records,'notes')
    note_days={s[:10] for s in notes if s}
    if '' in exits|arrivals|notes:
        flags.append('时间格式异常')
    if len(exits)>1 or len(arrivals)>1 or len(note_days)>1:
        flags.append('多个入出科或转入记录日')
    if len(flatten(records,'kinds'))>1:
        flags.append('出科类型不一致')
    start=datetime.fromisoformat(next(iter(arrivals))) if len(arrivals)==1 and '' not in arrivals else None
    end=datetime.fromisoformat(next(iter(exits))) if len(exits)==1 and '' not in exits else None
    if any((r['exits'] or r['arrivals']) and (not r['icu'] or len(r['numbers'])!=1) for r in records):
        flags.append('边界未绑定重症病区')
    if start and end and end<start:
        flags.append('出科早于入科')
    if (start and first<start.date()) or (end and last>end.date()):
        flags.append('来源日期超出边界')
    if end and end.date()>through:
        flags.append('出科超过核验截止日')
    if note_days and note_days!={str(start.date() if start else first)}:
        flags.append('转入记录日与起点不同')
    ordinal_days={date.fromisoformat(r['day'])-(n-1)*DAY for r in records for n in r['ordinals'] if n>0}
    if ordinal_days and ordinal_days!={start.date() if start else first}:
        flags.append('入科日序与起点不符')
    if any(0 in r['ordinals'] for r in records):
        flags.append('存在入科D0')
    if profile['held']:
        flags.append('来源或回读挂起')
    if len(archived)!=len(profile['archived']):
        flags.append('同日多条日档')
    if archived-source:
        flags.append('有日档无对应来源')
    # Calendar coverage uses both boundary days. Midnight discharge still
    # requires an explicit disposition record, never a synthetic daily entry.
    expected=None
    if start and end and not flags:
        expected=interval(start.date(),end.date())
    absent=expected-source if expected is not None else set()
    pending=source-archived
    empty=set(map(date.fromisoformat,profile['empty']))
    hints=[]
    if internal:
        hints.append('首末记录间断')
    if end and last<end.date():
        hints.append('末记录早于出科')
    if start and first>start.date():
        hints.append('首记录晚于入科')
    if not start and not arrivals:
        hints.append('缺明确入科时间')
    if not end and not exits:
        hints.append('缺明确出科时间')
    if empty:
        hints.append('五类正文为空')
    if pending:
        hints.append('有源未入库')
    if flags:
        status='需核对来源'
    elif absent:
        status='区间缺来源'
    elif empty or pending:
        status='日档待补'
    elif expected is not None:
        status='区间日期齐全'
    elif internal or (end and last<end.date()) or (start and first>start.date()):
        status='疑有日期缺口'
    elif end and note_days=={str(first)} and ordinal_days=={first}:
        status='起点线索吻合'
    elif not end:
        status='出科待核'
    else:
        status='入科待核'
    if status=='区间日期齐全':
        assert source==expected==archived
    refs=[]
    for r in sorted(records,key=lambda x:(x['day'],x['source'])):
        if r['arrivals'] or r['exits'] or r['notes'] or r['ordinals'] or r.get('day_clues'):
            refs.append(dict(info_id=r['source'],day=r['day'],arrivals=r['arrivals'],exits=r['exits'],
                             transfer_notes=r['notes'],ordinal=r['ordinals'],day_clues=r.get('day_clues',[])))
    edge_days={first,last}
    for d in internal:
        edge_days.update((d-DAY,d+DAY))
    edges=sorted({(r['day'],r['source']) for r in records if date.fromisoformat(r['day']) in edge_days})
    counts=Counter(r['day'] for r in records)
    imported=set(profile.get('imported',()))
    timeline=[dict(day=str(d),rows=counts[str(d)],stored=d in archived,
                   imported=str(d) in imported,empty=d in empty) for d in sorted(source)]
    return dict(status=status,issues='、'.join(flags+hints),first=str(first),last=str(last),
                anchors=edges,stays=stays,timeline=timeline,
                source_days=len(source),covered_days=len(source&archived),held=profile['held'],
                source_rows=len(records),source_ranges=day_ranges(source),entry_day_clues=sorted(day_clues),
                start=str(start) if start else '',end=str(end) if end else '',
                expected_days=len(expected) if expected is not None else None,
                missing_source=day_ranges(absent),missing_archive=day_ranges(pending),empty=day_ranges(empty),
                pending_count=len(pending),gap_count=len(internal),gaps=day_ranges(internal),
                exit_lag=(end.date()-last).days if end else None,
                note_days='、'.join(sorted(note_days)),ordinals=day_ranges(ordinal_days),
                exit_times=sorted(exits),arrival_times=sorted(arrivals),evidence=refs)


def evaluate(snapshot):
    profiles=snapshot['profiles']
    through=date.fromisoformat(snapshot['through'])
    numbers=Counter(n for p in profiles.values() for n in flatten(p['records'],'numbers'))
    shared={n for n,count in numbers.items() if count>1}
    return {key:audit_patient(p,through,shared) for key,p in profiles.items() if p['records']}


def summarize(results):
    return dict(patients=len(results),status=dict(Counter(x['status'] for x in results.values())),
                source_days=sum(x['source_days'] for x in results.values()),
                covered_days=sum(x['covered_days'] for x in results.values()),
                without_daily_gaps=sum(not x['pending_count'] for x in results.values()),
                pending_days=sum(x['pending_count'] for x in results.values()),
                with_internal_breaks=sum(bool(x['gap_count']) for x in results.values()),
                with_later_exit=sum((x['exit_lag'] or 0)>0 for x in results.values()))


def export_details(folder, results):
    """Only write local patient-level files with the explicit CLI option."""
    (folder/'details.json').write_text(json.dumps(results,ensure_ascii=False),'utf8')
    with (folder/'patients.csv').open('w',encoding='utf-8-sig',newline='') as f:
        writer=csv.writer(f)
        writer.writerow(['病历号','结论','核查事项','首记录日','末记录日','来源天数','已入库天数',
                         '入科时间','出科时间','区间应有天数','明确区间缺来源','有来源未入库',
                         '首末之间空缺','空白日档','转入记录日','查房日序推算起点','多次出科时间',
                         '原始行数','全部来源日期段','病程入科日期线索（待核）'])
        for pid,x in sorted(results.items(),key=lambda kv:kv[1]['last'],reverse=True):
            safe=("'"+pid if pid.lstrip().startswith(('=','+','-','@')) else pid)
            writer.writerow([safe,x['status'],x['issues'],x['first'],x['last'],x['source_days'],
                             x['covered_days'],x['start'],x['end'],x['expected_days'],x['missing_source'],
                             x['missing_archive'],x['gaps'],x['empty'],x['note_days'],x['ordinals'],
                             '、'.join(x['exit_times']) if len(x['exit_times'])>1 else '',
                             x['source_rows'],x['source_ranges'],'、'.join(x['entry_day_clues'])])


def main():
    import parallel_archive_service as service
    cli=argparse.ArgumentParser(description=__doc__)
    cutoff=service.cutoff(service.worker.policy.now().astimezone(service.worker.policy.TZ))
    cli.add_argument('--through',type=date.fromisoformat,default=cutoff)
    cli.add_argument('--recent-days',type=int,help='按最近若干日筛选病历号，再核查该病历号全部历史日')
    cli.add_argument('--identified',action='store_true',help='本地明细附病历号及来源行号')
    cli.add_argument('--stay-map',type=Path,help='可选，来源系统导出的 ICU 入出科事件 CSV')
    args=cli.parse_args()
    if args.through>cutoff:
        cli.error('超过每日建档截止日期')
    snapshot=collect(args.through,args.recent_days)
    if args.stay_map:
        attach_stays(snapshot,args.stay_map)
    results=evaluate(snapshot)
    report=dict(through=snapshot['through'],snapshot=snapshot['snapshot'],recent_days=args.recent_days,**summarize(results))
    folder=Path('output/outputs')/datetime.now().strftime('icu_level2_%Y%m%d_%H%M%S_%f')
    folder.mkdir(parents=True)
    (folder/'summary.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),'utf8')
    if args.identified:
        export_details(folder,results)
    print(json.dumps(report,ensure_ascii=False))
    print(folder)


if __name__=='__main__':
    try:
        main()
    except Exception as exc:
        # Database and CSV exceptions may include private record values.
        code=str(exc.args[0]) if exc.args and isinstance(exc.args[0],int) else ''
        raise SystemExit('ICU 日期核验未完成，请检查数据源和输入文件（'+type(exc).__name__+code+'）') from None

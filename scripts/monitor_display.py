"""Publish reversible monitoring display rows only. Never update clinical source or chapter tables."""
import argparse
import datetime as dt
import hashlib
import re

import sync_patient_archives_db as sync

TABLE = "icu_monitor_display_v1"
VIEW = "icu_daily_archive_readable"
DDL = f"""CREATE TABLE IF NOT EXISTS {TABLE} (
 archive_id BIGINT UNSIGNED NOT NULL,
 original_digest CHAR(64) CHARACTER SET ascii NOT NULL,
 monitor_digest CHAR(64) CHARACTER SET ascii NOT NULL,
 display_digest CHAR(64) CHARACTER SET ascii NOT NULL,
 display_text LONGTEXT NOT NULL,
 created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
 PRIMARY KEY(archive_id, original_digest)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""
VIEW_SQL = f"""CREATE SQL SECURITY INVOKER VIEW {VIEW} AS
SELECT a.id,a.patient_id,a.archive_date,a.daily_overview,a.orders_execution,
 a.rounds_record,a.progress_record,a.abnormal_labs_summary,
 COALESCE(m.display_text,a.monitoring_data) AS monitoring_data,
 a.source_info_ids,a.source_row_count,a.source_docx,a.source_sha256,
 a.content_sha256 AS original_content_sha256,m.display_digest AS monitor_display_sha256,
 a.origin,a.model_name,a.prompt_version,a.generation_status,a.generated_at,a.created_at,a.updated_at
FROM icu_daily_archive a LEFT JOIN {TABLE} m ON a.id=m.archive_id
 AND BINARY a.content_sha256=BINARY m.original_digest
 AND SHA2(a.monitoring_data,256)=m.monitor_digest
 AND SHA2(m.display_text,256)=m.display_digest"""


def digest(text):
    return hashlib.sha256(text.encode('utf8')).hexdigest()


def verify(raw, display):
    """Independently expand every changed sequence and compare in order."""
    old = iter(raw.split('\n'))
    clocks = []
    points = 0
    current = next(old, None)
    for line in display.split('\n'):
        if line == current:
            current = next(old, None)
            clocks = []
            continue
        if line.startswith('监测时间：') and line.endswith('。'):
            clocks = line[5:-1].split('、')
            continue
        if not clocks or current is None or not line.endswith('。'):
            raise ValueError('Missing timeline')
        name, rule = line[:-1].split('：', 1)
        if rule.startswith('均为'):
            values = [rule[2:]] * len(clocks)
        elif rule.startswith('依次为'):
            values = rule[3:].split('；')
        else:
            raise ValueError('Unsupported display')
        label, body = re.split('[：:]', current, maxsplit=1)
        if label.strip()!=name or len(values)!=len(clocks):
            raise ValueError('Label or point count changed')
        parts = re.split('[；;]', body.strip().rstrip('。；;'))
        if len(parts)!=len(clocks):
            raise ValueError('Point count changed')
        for clock, value, literal in zip(clocks, values, parts):
            literal = re.sub(r'^次日[ \t　]+','次日',literal.strip())
            if re.split('[ \t　]+',literal,maxsplit=1)!=[clock,value]:
                raise ValueError('Point changed')
            points += 1
        current = next(old, None)
    if current is not None or (raw != display and not points):
        raise ValueError('Incomplete conversion')
    return points


def install(q):
    q.execute(DDL)
    q.execute("SELECT 1 FROM information_schema.views WHERE table_schema=DATABASE() AND table_name=%s",(VIEW,))
    if not q.fetchone():
        q.execute(VIEW_SQL)


def run(c, end, apply=False):
    with c.cursor() as q:
        if apply:
            install(q)
            c.commit()
        q.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT" if apply else "START TRANSACTION READ ONLY")
        q.execute("""SELECT DISTINCT patient_id FROM patient_info
          WHERE date >= %s AND date < %s AND TRIM(patient_id)<>''""",
          (end-dt.timedelta(days=29),end+dt.timedelta(days=1)))
        patients = [r['patient_id'] for r in q.fetchall()]
        if not patients:
            raise ValueError('Empty source cohort')
        where = " WHERE patient_id IN (" + ",".join(["%s"]*len(patients)) + ") AND archive_date<=%s"
        args = (*patients,end)
        q.execute("SELECT id,patient_id,content_sha256,monitoring_data FROM icu_daily_archive"+where,args)
        rows = q.fetchall()
        changes = {}
        points = 0
        for r in rows:
            raw = r['monitoring_data']
            text = sync.compact_monitor(raw)
            if text == raw:
                continue
            points += verify(raw,text)
            changes[r['id']] = (r['id'],r['content_sha256'],digest(raw),digest(text),text)
        print(dict(cohort=len(patients),days=len(rows),patients=len({r['patient_id'] for r in rows if r['id'] in changes}),
                   changes=len(changes),points=points,
                   saved=sum(len(r['monitoring_data'])-len(changes[r['id']][-1]) for r in rows if r['id'] in changes)),flush=True)
        if not apply:
            c.rollback()
            return
        sql = f"""INSERT INTO {TABLE}
          (archive_id,original_digest,monitor_digest,display_digest,display_text)
          VALUES (%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE archive_id=archive_id"""
        q.executemany(sql,list(changes.values()))
        print('inserted',q.rowcount,flush=True)
        def readback():
            q.execute(f"SELECT id,original_content_sha256,monitoring_data FROM {VIEW}"+where,args)
            found = {r['id']:r for r in q.fetchall()}
            for r in rows:
                actual = found[r['id']]
                expected = changes[r['id']][-1] if r['id'] in changes else r['monitoring_data']
                if actual['monitoring_data']!=expected or actual['original_content_sha256']!=r['content_sha256']:
                    raise ValueError('Readback mismatch')
        readback()
        c.commit()
        readback()
        print('verified',len(rows))


if __name__ == '__main__':
    import backfill_patient_archives_db as job
    import parallel_archive_service as service
    job.configure()
    cli = argparse.ArgumentParser()
    cli.add_argument('--apply',action='store_true')
    args = cli.parse_args()
    conn = None
    try:
        conn = job.db.connect_database()
        now = dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
        run(conn,service.cutoff(now),args.apply)
    except Exception as exc:
        print(type(exc).__name__,exc.args[0] if exc.args and isinstance(exc.args[0],int) else '')
        raise SystemExit(1)
    finally:
        if conn:
            conn.close()

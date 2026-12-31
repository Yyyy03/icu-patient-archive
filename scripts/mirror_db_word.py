"""Read-only MySQL to Word mirror. Run from repo root; --apply enables writes."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import time

import docx
import import_patient_archives_to_db as parser

STATE = Path.home() / ".icu-word-sync"
FIELDS = ["daily_overview", *parser.DAILY_SECTION_FIELDS.values()]
SUMMARY = ["first_section_type", "transfer_before_or_reason",
           "post_transfer_condition", "transfer_exam_results"]


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def values(row, keys):
    return tuple(str(row.get(k) or "").replace("\r\n", "\n").strip() for k in keys)


def ids(row):
    raw = row["source_info_ids"]
    if isinstance(raw, str):
        raw = json.loads(raw or "[]")
    return list(map(str, raw or []))


def match(parsed, days, summary):
    if not parsed.is_valid or not parsed.summary_row or len(parsed.daily_rows) != len(days):
        return False
    return (values(parsed.summary_row, SUMMARY) == values(summary, SUMMARY)
            and all(values(a, ["archive_date", *FIELDS]) == values(b, ["archive_date", *FIELDS])
                    and ids(a) == ids(b) and a["source_row_count"] == b["source_row_count"]
                    for a, b in zip(parsed.daily_rows, days)))


def render(path, target, days, summary, changed):
    doc = docx.Document(path)
    body = doc._element.body
    sections = [p for p in doc.paragraphs if p.style.name == "Heading 1"]
    if len(sections) != 5 or sections[-1].text.strip() != parser.SECTION5_HEADING:
        raise ValueError("template")
    # Keep original front matter and unchanged daily tables.
    old = {}
    key = None
    for el in list(body)[body.index(sections[2]._p)+1:body.index(sections[3]._p)]:
        if el.tag == parser.P_TAG:
            hit = parser.DAILY_HEADING_RE.match(parser._paragraph_text(el, doc))
            if hit:
                key = hit[1]
        if key:
            old.setdefault(key, []).append(el)
    for el in list(body)[body.index(sections[2]._p)+1:]:
        if el.tag != docx.oxml.ns.qn("w:sectPr"):
            body.remove(el)
    for n, row in enumerate(days, 1):
        date = str(row["archive_date"])
        heading = f"3.{n} {date} 每日档案"
        if date in old and date not in changed:
            for el in old[date]:
                body.insert_element_before(el, "w:sectPr")
            docx.text.paragraph.Paragraph(old[date][0], doc).text = heading
            continue
        doc.add_heading(heading, 2)
        doc.add_paragraph("每日概览").runs[0].bold = True
        doc.add_paragraph(row["daily_overview"] or "")
        for label, field in parser.DAILY_SECTION_FIELDS.items():
            doc.add_heading(label, 3)
            doc.add_paragraph(row[field] or "")
    doc.add_heading(sections[3].text, 1)
    for row in days:
        refs = "、".join(ids(row)) or "未记录"
        doc.add_paragraph(f"{row['archive_date']}｜原始 {row['source_row_count']} 行｜info_id：{refs}")
    doc.add_heading(parser.SECTION5_HEADING, 1)
    for title, field in zip([summary["first_section_type"], parser.POST_TRANSFER_HEADING,
                             parser.EXAM_HEADING], SUMMARY[1:]):
        doc.add_heading(title, 2)
        doc.add_paragraph(summary[field])
    doc.save(target)


def sync(args):
    path, days, summary, previous, apply = args
    tmp = None
    try:
        before = parser.sha256_file(path)
        pid = summary["patient_id"]
        if previous and previous != before:
            return "local_edit", None
        parsed = parser.parse_patient_archive(path, path.parent.parent)
        if parsed.patient_id != pid or not parsed.is_valid:
            return "local_conflict", None
        if match(parsed, days, summary):
            return "same", before
        if (not days or str(summary["summary_through_date"]) != str(days[-1]["archive_date"])
                or not all(values(summary, SUMMARY))
                or summary["first_section_type"] not in parser.FIRST_SECTION_TYPES
                or summary["generation_status"] != "generated"
                or any(r["patient_id"] != pid or r["generation_status"] not in
                       ("generated", "imported") for r in days)):
            return "incomplete", None
        if not previous and any(r.get("source_sha256") and r["origin"] == "docx" and r["source_sha256"] != before for r in days):
            return "local_edit", None
        old = {str(r["archive_date"]): r for r in parsed.daily_rows}
        if old.keys() - {str(r["archive_date"]) for r in days}:
            return "local_extra", None
        changed = set()
        for row in days:
            date = str(row["archive_date"])
            if date in old and values(old[date], FIELDS) != values(row, FIELDS):
                if row["origin"] == "docx" or any(a and not b for a,b in zip(
                        values(old[date], FIELDS), values(row, FIELDS))):
                    return "daily_conflict", None
                changed.add(date)
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name.split("_")[0]+"_", suffix=".tmp", delete=False) as f:
            tmp = Path(f.name)
        render(path, tmp, days, summary, changed)
        check = parser.parse_patient_archive(tmp, tmp.parent.parent)
        if check.patient_id != pid or not match(check, days, summary):
            return "verify_failed", None
        if not apply:
            return "ready", None
        backup = STATE / "backup" / (before + ".docx")
        backup.parent.mkdir(exist_ok=True)
        if not backup.exists():
            shutil.copyfile(path, backup)
        if parser.sha256_file(backup) != before or parser.sha256_file(path) != before:
            return "local_edit", None
        after = parser.sha256_file(tmp)
        os.replace(tmp, path)
        if parser.sha256_file(path) != after:
            return "readback_error", None
        return "updated", after
    except Exception as e:
        return type(e).__name__, None
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)


def write(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf8")
    tmp.replace(path)


def run(args):
    import bootstrap_patient_archive as bootstrap
    import run_deepseek_reviews as worker
    worker.p.settings.configure()
    root = bootstrap.configured_output_root().resolve()
    files = defaultdict(list)
    for path in root.rglob("*.docx"):
        if not path.name.startswith("~$") and path.resolve().is_relative_to(root):
            files[path.name.split("_")[0]].append(path)
    cache = STATE / "versions.json"
    versions = json.loads(cache.read_text()) if cache.exists() else {}
    report = STATE / ("latest.json" if args.apply else "preview.json")
    counts = Counter()
    pending = {}
    conn = worker.p.db.connect_database()
    try:
        q = conn.cursor()
        q.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        q.execute("START TRANSACTION READ ONLY")
        q.execute("SELECT patient_id,content_sha256,summary_through_date FROM icu_disease_summary ORDER BY updated_at DESC")
        summaries = {r["patient_id"]:str(r) for r in q.fetchall()}
        q.execute("SELECT COUNT(*) AS n FROM information_schema.views WHERE table_schema=DATABASE() AND table_name='icu_daily_archive_readable'")
        has_display = bool(q.fetchone()['n'])
        daily_table = 'icu_daily_archive_readable' if has_display else 'icu_daily_archive'
        if has_display:
            q.execute("SELECT patient_id,archive_date,original_content_sha256 AS content_sha256,monitor_display_sha256 FROM icu_daily_archive_readable ORDER BY patient_id,archive_date")
        else:
            q.execute("SELECT patient_id,archive_date,content_sha256 FROM icu_daily_archive ORDER BY patient_id,archive_date")
        hashes = defaultdict(list)
        for r in q.fetchall():
            if not r.get('monitor_display_sha256'):
                r.pop('monitor_display_sha256',None)
            hashes[r["patient_id"]].append(str(r))
        counts["local_only"] = len(files.keys()-hashes.keys())
        counts["no_summary"] = len(hashes.keys()-summaries.keys())
        todo = []
        for pid, sig in summaries.items():
            if pid not in hashes:
                counts["no_daily"] += 1
                continue
            if len(files.get(pid, [])) != 1:
                counts["missing_or_duplicate"] += 1
                continue
            key = digest(pid)
            token = digest(sig + "".join(hashes[pid]))
            path = files[pid][0]
            prev = versions.get(key, {})
            if prev.get("token") == token and prev.get("mtime") == path.stat().st_mtime_ns:
                counts["cached"] += 1
                continue
            todo.append((pid, path, token, prev.get("sha")))
        if args.limit:
            todo = todo[:args.limit]
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            for i in range(0, len(todo), 100):
                batch = todo[i:i+100]
                keys = tuple(b[0] for b in batch)
                where = " WHERE patient_id IN (" + ",".join(["%s"]*len(keys)) + ")"
                q.execute("SELECT * FROM icu_disease_summary"+where, keys)
                rows = {r["patient_id"]:r for r in q.fetchall()}
                q.execute("SELECT * FROM "+daily_table+where+" ORDER BY archive_date", keys)
                daily = defaultdict(list)
                for r in q.fetchall():
                    daily[r["patient_id"]].append(r)
                jobs = [(path, daily[pid], rows[pid], prev, args.apply)
                        for pid,path,token,prev in batch]
                for (pid,path,token,_),(status,sha) in zip(batch,pool.map(sync,jobs)):
                    counts[status] += 1
                    if sha:
                        versions[digest(pid)] = dict(token=token,sha=sha,mtime=path.stat().st_mtime_ns)
                    else:
                        pending[digest(pid)] = status
                if args.apply:
                    write(cache,versions)
                write(report,dict(counts=counts,remaining=len(todo)-i-len(batch),pending=pending))
        write(report,dict(counts=counts,remaining=0,pending=pending,finished=time.time()))
        print(dict(counts))
    finally:
        conn.close()


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("--apply", action="store_true")
    cli.add_argument("--limit",type=int,default=0)
    cli.add_argument("--workers",type=int,default=4)
    args = cli.parse_args()
    STATE.mkdir(mode=0o700,exist_ok=True)
    import msvcrt
    with (STATE/"sync.lock").open("a+b") as lock:
        msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        try:
            run(args)
        except Exception as exc:
            print(type(exc).__name__)
            raise SystemExit(1)

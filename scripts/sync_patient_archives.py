import argparse
import csv
import re
from concurrent.futures import ProcessPoolExecutor, as_completed
from copy import deepcopy
from pathlib import Path

from docx import Document

import build_patient_archive as archive

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
P_TAG = f"{{{W_NS}}}p"
T_TAG = f"{{{W_NS}}}t"
TBL_TAG = f"{{{W_NS}}}tbl"
TR_TAG = f"{{{W_NS}}}tr"
TC_TAG = f"{{{W_NS}}}tc"


def _para_text(element):
    return "".join(node.text or "" for node in element.iter(T_TAG))


def _find_body_child_index(doc, text_fragment):
    """Return index of the last body child paragraph matching 'text_fragment' exactly (anchored to start), or None."""
    body = doc.element.body
    result = None
    for i, child in enumerate(body):
        if child.tag == P_TAG and _para_text(child).startswith(text_fragment):
            result = i
    return result


def _first_table_element(doc):
    """Return the first <w:tbl> element in the document body, or None."""
    body = doc.element.body
    for child in body:
        if child.tag == TBL_TAG:
            return child
    return None


def _insert_body_children_before(target_doc, source_doc, insert_index):
    """Insert all body children from source_doc into target_doc before insert_index."""
    body = target_doc.element.body
    children = list(source_doc.element.body)
    for child in reversed(children):
        body.insert(insert_index, deepcopy(child))


DAILY_HEADING_RE = re.compile(r"3\.\S+\s+(\d{4}-\d{2}-\d{2})\s+每日档案")


def _renumber_daily_headings(body):
    """Re-number all '3.X YYYY-MM-DD 每日档案' headings starting from 3.1."""
    counter = 0
    for child in body:
        if child.tag != P_TAG:
            continue
        text = _para_text(child)
        match = DAILY_HEADING_RE.search(text)
        if not match:
            continue
        counter += 1
        date_str = match.group(1)
        for run_elem in child.iter(f"{{{W_NS}}}r"):
            t_elem = run_elem.find(f"{{{W_NS}}}t")
            if t_elem is not None and t_elem.text and DAILY_HEADING_RE.search(t_elem.text):
                t_elem.text = DAILY_HEADING_RE.sub(
                    f"3.{counter} {date_str} 每日档案",
                    t_elem.text,
                    count=1,
                )
                break


def _update_master_table(doc, new_date_end, new_post_count, new_daily_days):
    """Update '建档日期范围' and '数据记录数' rows in the first table."""
    table_elem = _first_table_element(doc)
    if table_elem is None:
        return
    rows = table_elem.findall(TR_TAG)
    for row in rows:
        cells = row.findall(TC_TAG)
        if len(cells) < 2:
            continue
        label = _para_text(cells[0])
        value_cell = cells[1]
        if "建档日期范围" in label:
            for t_elem in value_cell.iter(T_TAG):
                if t_elem.text and re.search(r"\d{4}-\d{2}-\d{2}", t_elem.text):
                    old_start = re.search(r"(\d{4}-\d{2}-\d{2})", t_elem.text)
                    start = old_start.group(1) + " " if old_start else ""
                    t_elem.text = f"{start}至 {new_date_end}"
                    break
        elif "数据记录数" in label:
            for t_elem in value_cell.iter(T_TAG):
                if not t_elem.text:
                    continue
                t_elem.text = re.sub(
                    r"入科后原始 \d+ 条",
                    f"入科后原始 {new_post_count} 条",
                    t_elem.text,
                )
                t_elem.text = re.sub(
                    r"同日归并后 \d+ 天",
                    f"同日归并后 {new_daily_days} 天",
                    t_elem.text,
                )
                break


def _append_traceability(doc, daily_rows):
    """Append new traceability lines after existing ones in section 4."""
    body = doc.element.body
    append_at = len(body)
    for i in range(len(body) - 1, -1, -1):
        if body[i].tag == P_TAG and "info_id" in _para_text(body[i]):
            append_at = i + 1
            break
    for row_data in reversed(daily_rows):
        source_ids = "、".join(row_data.get("_source_info_ids", [])) or "未记录"
        date_str = row_data.get("date", "")[:10]
        text = f"{date_str}｜原始 {row_data.get('_source_row_count', 1)} 行｜info_id：{source_ids}"
        temp_doc = Document()
        para = archive.add_para(temp_doc, text, size=8.7, after=2)
        body.insert(append_at, deepcopy(para._element))


def _sync_one(task):
    """Incrementally sync one patient's .docx. task = (patient_id, index_row, output_dir, pre_rows, all_post_rows)."""
    patient_id, index_row, output_dir, pre_rows, all_post = task
    date_end = index_row.get("date_end", "")

    new_rows = [r for r in all_post if r.get("date", "")[:10] > date_end]
    if not new_rows:
        return patient_id, "no_new_data", index_row.get("docx_path", "")

    existing = sorted(Path(output_dir).glob(f"{patient_id}_*.docx"), key=lambda p: p.stat().st_mtime)
    if not existing:
        out_path, _ = archive.build_document_from_rows(
            patient_id, pre_rows, all_post, Path(output_dir)
        )
        return patient_id, "created_full", str(out_path)

    docx_path = str(existing[-1])
    try:
        doc = Document(docx_path)

        new_daily = archive.merge_post_rows_by_date(new_rows)
        operation_by_date = archive.index_operation_records_by_calendar_date(new_rows)
        lab_groups_by_date = archive.index_lab_groups_by_calendar_date(new_rows)
        new_advice = "\n".join(
            r.get("doctor_advice", "") for r in new_rows if r.get("doctor_advice")
        )
        timed_orders = archive.deduplicate_clinical_orders(new_advice, "")

        temp_doc = Document()
        archive.configure_document(temp_doc)

        for row in new_daily:
            date_label = row.get("date", "")[:10]
            archive.add_heading(temp_doc, f"3.X {date_label} 每日档案", 2)

            date_ops = operation_by_date.get(date_label, "")
            order_timeline = archive.build_daily_order_timeline(
                row.get("doctor_advice", ""),
                date_ops,
                date_label,
                timed_order_source=timed_orders,
            )

            daily_labs = lab_groups_by_date.get(date_label, [])
            monitor_series, monitor_flags = archive.monitor_findings(row.get("monitor", ""))

            rounds = archive.build_daily_rounds_summary(
                row.get("inspection_visit", ""),
                date_ops,
                date_label,
            )
            progress_text = archive.build_daily_progress_summary(date_ops, date_label)

            summary_rows = [
                (
                    "检验异常",
                    f"原始异常 {sum(len(g['abnormal_items']) for g in archive.abnormal_lab_groups(daily_labs, {}))} 项，正文仅列临床重点",
                ),
                (
                    "监测项目",
                    f"{len(monitor_series)} 项，识别重要变化/异常 {len(monitor_flags)} 条，正文仅列重点",
                ),
                ("医嘱/执行记录", archive.summarize_order_timeline(order_timeline)),
                ("医生查房记录", f"{len(rounds)} 个去重时间点" if rounds else "未见记录"),
                ("病程记录", "有记录" if progress_text else "未见记录"),
            ]
            archive.add_kv_table(temp_doc, summary_rows, widths=(3.6, 12.4), header="每日概览")

            archive.add_heading(temp_doc, "医嘱/执行记录", 3)
            archive.add_record_list(temp_doc, order_timeline, "未见经清洗后需展示的医嘱/执行记录。")

            archive.add_rounds_section(temp_doc, rounds)

            archive.add_heading(temp_doc, "病程记录", 3)
            if progress_text:
                archive.add_para(temp_doc, progress_text, size=9.2, after=4)
            else:
                archive.add_para(temp_doc, "未见本日有效病程记录。", size=9.6, color=archive.MUTED, italic=True)

            archive.add_heading(temp_doc, "检验异常摘要", 3)
            archive.add_lab_section(temp_doc, daily_labs, {}, row.get("llm_day_summary", ""))

            archive.add_heading(temp_doc, "监测数据", 3)
            archive.add_monitor_section(temp_doc, row)

        insert_idx = _find_body_child_index(doc, "4. 追溯索引")
        if insert_idx is None:
            insert_idx = len(doc.element.body)
        _insert_body_children_before(doc, temp_doc, insert_idx)

        all_dates = [r.get("date", "")[:10] for r in all_post if r.get("date")]
        _update_master_table(
            doc,
            max(all_dates) if all_dates else "",
            len(all_post),
            len(set(all_dates)),
        )
        _append_traceability(doc, new_daily)
        _renumber_daily_headings(doc.element.body)

        doc.save(docx_path)
        return patient_id, "synced", docx_path
    except Exception as exc:
        return patient_id, f"failed: {exc}", docx_path


def _read_index(output_dir):
    """Return (index_rows, fieldnames) from patient_archive_index.csv."""
    index_path = Path(output_dir) / "patient_archive_index.csv"
    with index_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames or []
        rows = list(reader)
    return rows, fieldnames, index_path


def _write_index(index_path, rows, fieldnames):
    """Write updated index rows back to CSV."""
    with index_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description="Incrementally sync patient archives from latest patient_info.xlsx.")
    parser.add_argument("output_dir")
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()

    output_dir = Path(args.output_dir)
    index_rows, fieldnames, index_path = _read_index(output_dir)

    pre_map = archive.load_all_rows(archive.PRE_FILE)
    post_map = archive.load_all_rows(archive.POST_FILE)

    tasks = []
    row_map = {}
    for row in index_rows:
        pid = row["patient_id"]
        row_map[pid] = row
        if row.get("status") not in ("created", "skipped_existing"):
            continue
        tasks.append((pid, row, str(output_dir), pre_map.get(pid, []), post_map.get(pid, [])))

    if not tasks:
        print("No eligible patients to sync.")
        return

    synced = 0
    skipped = 0
    failed = 0
    processed = 0

    def record_result(pid, status, docx_path):
        nonlocal synced, skipped, failed, processed
        if status == "synced" or status == "created_full":
            synced += 1
            if docx_path:
                row_map[pid]["docx_path"] = docx_path
            row_map[pid]["post_rows"] = len(post_map.get(pid, []))
            dates = [r.get("date", "")[:10] for r in post_map.get(pid, []) if r.get("date")]
            row_map[pid]["daily_days"] = len(set(dates))
            row_map[pid]["date_end"] = max(dates) if dates else row_map[pid].get("date_end", "")
        elif status == "no_new_data":
            skipped += 1
        else:
            failed += 1
        processed += 1
        if processed % 50 == 0 or processed == len(tasks):
            _write_index(index_path, index_rows, fieldnames)
            print(
                f"sync {processed}/{len(tasks)} synced={synced} skipped={skipped} failed={failed}",
                flush=True,
            )

    workers = max(1, int(args.workers or 1))
    if workers == 1:
        for task in tasks:
            pid, status, path = _sync_one(task)
            record_result(pid, status, path)
    else:
        with ProcessPoolExecutor(max_workers=workers) as executor:
            futures = {
                executor.submit(_sync_one, task): task[0]
                for task in tasks
            }
            for future in as_completed(futures):
                pid, status, path = future.result()
                record_result(pid, status, path)

    print(f"\nDone. synced={synced} skipped={skipped} failed={failed}")
    _write_index(index_path, index_rows, fieldnames)


if __name__ == "__main__":
    main()

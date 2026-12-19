# 增量同步患者档案 — 实现计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 新增 `sync_patient_archives.py` 脚本，基于索引 CSV 追踪最大日期，从新的 `patient_info.xlsx` 增量追加每日档案到已有 .docx 中。

**Architecture:** 直接操作 `python-docx` 底层 XML。对于每个患者：打开已有 .docx → 用新行在临时 Document 上构建每日档案 → 通过 `deepcopy` 将临时内容插入"追溯索引"段之前 → 重编号 → 更新主档表格 → 追加索引行 → 保存。

**Tech Stack:** Python + python-docx + openpyxl + lxml (python-docx 内建) + deepcopy

---

### Task 1: 统一文件名为 `patient_info.xlsx`

**Files:**
- Modify: `scripts/build_patient_archive.py:21`

- [ ] **Step 1: 修改 POST_FILE 常量**

把第 21 行的文件名从 `patient_info (8).xlsx` 改为 `patient_info.xlsx`：

```python
# 改前
POST_FILE = WORKSPACE / "patient_info (8).xlsx"
# 改后
POST_FILE = WORKSPACE / "patient_info.xlsx"
```

- [ ] **Step 2: 同步修改 validate_patient_archives.py**

检查 `scripts/validate_patient_archives.py` 是否引用了旧文件名。当前版本不引用（只读取 .docx 和 index CSV），确认无误即可。

- [ ] **Step 3: 验证**

运行已有测试确保不改坏：

```bash
python -m pytest tests/ -v
```

期望：全部通过。

---

### Task 2: 创建 `scripts/sync_patient_archives.py` — 核心脚本

**Files:**
- Create: `scripts/sync_patient_archives.py`

- [ ] **Step 1: 写入导入和常量**

```python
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
```

- [ ] **Step 2: 写入 XML 工具函数**

```python
def _para_text(element):
    return "".join(node.text or "" for node in element.iter(T_TAG))


def _find_body_child_index(doc, text_fragment):
    """Return index of the last body child paragraph containing text_fragment, or None."""
    body = doc.element.body
    result = None
    for i, child in enumerate(body):
        if child.tag == P_TAG and text_fragment in _para_text(child):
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
```

- [ ] **Step 3: 写入重编号函数**

```python
DAILY_HEADING_RE = re.compile(r"3\.\d+\s+(\d{4}-\d{2}-\d{2})\s+每日档案")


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
```

- [ ] **Step 4: 写入主档表格更新函数**

```python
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
                    start = old_start.group(1) if old_start else ""
                    t_elem.text = f"{start} 至 {new_date_end}"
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
```

- [ ] **Step 5: 写入追溯索引追加函数**

```python
def _append_traceability(doc, daily_rows):
    """Append new traceability lines after existing ones in section 4."""
    body = doc.element.body
    # Find the last existing trace entry (which is a paragraph after '追溯索引' heading)
    # Trace entries have format: "YYYY-MM-DD｜原始 N 行｜info_id：..."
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
```

- [ ] **Step 6: 写入单患者同步函数**

```python
def _sync_one(task):
    """Incrementally sync one patient's .docx. task = (patient_id, index_row, output_dir, pre_rows, all_post_rows)."""
    patient_id, index_row, output_dir, pre_rows, all_post = task
    date_end = index_row.get("date_end", "")

    new_rows = [r for r in all_post if r.get("date", "")[:10] > date_end]
    if not new_rows:
        return patient_id, "no_new_data", index_row.get("docx_path", "")

    existing = sorted(Path(output_dir).glob(f"{patient_id}_*.docx"))
    if not existing:
        out_path, _ = archive.build_document_from_rows(
            patient_id, pre_rows, all_post, Path(output_dir)
        )
        return patient_id, "created_full", str(out_path)

    docx_path = existing[0]
    doc = Document(str(docx_path))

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

    insert_idx = _find_body_child_index(doc, "追溯索引")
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

    doc.save(str(docx_path))
    return patient_id, "synced", str(docx_path)
```

- [ ] **Step 7: 写入索引更新和 main 入口**

```python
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

    workers = max(1, int(args.workers or 1))
    if workers == 1:
        for task in tasks:
            pid, status, _ = _sync_one(task)
            if status == "synced":
                synced += 1
            elif status == "no_new_data":
                skipped += 1
            else:
                failed += 1
                print(f"  failed: {pid} status={status}")
            print(f"sync {synced + skipped + failed}/{len(tasks)} synced={synced} skipped={skipped} failed={failed}", flush=True)
    else:
        with ProcessPoolExecutor(max_workers=workers) as executor:
            futures = {
                executor.submit(_sync_one, task): task[0]
                for task in tasks
            }
            for future in as_completed(futures):
                pid, status, _ = future.result()
                if status == "synced":
                    synced += 1
                elif status == "no_new_data":
                    skipped += 1
                else:
                    failed += 1
                total = synced + skipped + failed
                if total % 10 == 0 or total == len(tasks):
                    print(
                        f"sync {total}/{len(tasks)} synced={synced} skipped={skipped} failed={failed}",
                        flush=True,
                    )

    print(f"\nDone. synced={synced} skipped={skipped} failed={failed}")

    # Update index with new post counts and date ranges
    pre_map = archive.load_all_rows(archive.PRE_FILE)
    post_map = archive.load_all_rows(archive.POST_FILE)
    for row in index_rows:
        pid = row["patient_id"]
        post_rows = post_map.get(pid, [])
        dates = [r.get("date", "")[:10] for r in post_rows if r.get("date")]
        row["post_rows"] = len(post_rows)
        row["daily_days"] = len(set(dates))
        row["date_end"] = max(dates) if dates else row.get("date_end", "")
    _write_index(index_path, index_rows, fieldnames)


if __name__ == "__main__":
    main()
```

- [ ] **Step 8: 验证脚本可导入**

```bash
python -c "import importlib.util; spec = importlib.util.spec_from_file_location('sync', 'scripts/sync_patient_archives.py'); mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); print('OK')"
```

期望：`OK`（无 ImportError）

---

### Task 3: 写入测试

**Files:**
- Create: `tests/test_sync_patient_archives.py`

- [ ] **Step 1: 写入测试文件 — 导入和工具测试**

```python
import importlib.util
import tempfile
import unittest
from pathlib import Path

from docx import Document

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "build_patient_archive.py"
SPEC = importlib.util.spec_from_file_location("build_patient_archive", SCRIPT_PATH)
archive = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(archive)

SYNC_PATH = Path(__file__).resolve().parents[1] / "scripts" / "sync_patient_archives.py"
SYNC_SPEC = importlib.util.spec_from_file_location("sync_patient_archives", SYNC_PATH)
sync_mod = importlib.util.module_from_spec(SYNC_SPEC)
SYNC_SPEC.loader.exec_module(sync_mod)


class ReNumberTests(unittest.TestCase):
    def test_renumber_daily_headings(self):
        doc = Document()
        archive.add_heading(doc, "3.5 2025-04-17 每日档案", 2)
        archive.add_heading(doc, "3.7 2025-04-18 每日档案", 2)
        archive.add_heading(doc, "3.9 2025-04-19 每日档案", 2)

        sync_mod._renumber_daily_headings(doc.element.body)

        texts = [
            sync_mod._para_text(p)
            for p in doc.element.body
            if p.tag == sync_mod.P_TAG and "每日档案" in sync_mod._para_text(p)
        ]
        self.assertEqual(texts, [
            "3.1 2025-04-17 每日档案",
            "3.2 2025-04-18 每日档案",
            "3.3 2025-04-19 每日档案",
        ])
```

- [ ] **Step 2: 运行重编号测试**

```bash
python -m pytest tests/test_sync_patient_archives.py::ReNumberTests -v
```

期望：PASS

- [ ] **Step 3: 写入插入和查找测试**

```python
class InsertTests(unittest.TestCase):
    def test_find_body_child_index(self):
        doc = Document()
        doc.add_paragraph("some text")
        doc.add_paragraph("包含 追溯索引 的段落")
        doc.add_paragraph("after")

        idx = sync_mod._find_body_child_index(doc, "追溯索引")
        self.assertEqual(idx, 1)

    def test_insert_before_marker(self):
        doc = Document()
        doc.add_paragraph("before")
        doc.add_paragraph("4. 追溯索引")
        doc.add_paragraph("after")

        source = Document()
        source.add_paragraph("new para 1")
        source.add_paragraph("new para 2")

        idx = sync_mod._find_body_child_index(doc, "追溯索引")
        sync_mod._insert_body_children_before(doc, source, idx)

        texts = [
            sync_mod._para_text(p) for p in doc.element.body if p.tag == sync_mod.P_TAG
        ]
        self.assertEqual(texts, ["before", "new para 1", "new para 2", "4. 追溯索引", "after"])
```

- [ ] **Step 4: 运行插入测试**

```bash
python -m pytest tests/test_sync_patient_archives.py::InsertTests -v
```

期望：PASS

- [ ] **Step 5: 写入完整同步集成测试**

```python
class SyncIntegrationTests(unittest.TestCase):
    def _make_base_docx(self, path, patient_id="P1"):
        pre_rows = [{"pre_info_id": "1", "patient_id": patient_id, "pre_summary": "无。", "pre_check": ""}]
        post_rows = [
            {
                "patient_id": patient_id, "date": "2025-04-17 00:00:00", "info_id": "101",
                "patient_info": "患者信息：姓名：测试，性别：男，年龄：50岁",
                "doctor_advice": "###医嘱：氯化钠注射液 100ml",
                "monitor": "",
                "llm_day_summary": "",
                "inspection_visit": "",
                "operation_record": "",
                "checkout": "",
                "instrument_test": "",
                "chief_complaint": "",
                "history_illness": "",
            },
            {
                "patient_id": patient_id, "date": "2025-04-18 00:00:00", "info_id": "102",
                "patient_info": "患者信息：姓名：测试，性别：男，年龄：50岁",
                "doctor_advice": "",
                "monitor": "",
            },
        ]
        archive.build_document_from_rows(patient_id, pre_rows, post_rows, path)
        return Path(path) / next(Path(path).glob(f"{patient_id}_*.docx")).name

    def test_new_rows_appended_to_existing_docx(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "sync_test"
            out_dir.mkdir()
            docx_path = self._make_base_docx(out_dir, "P1")

            doc = Document(str(docx_path))
            body_texts = [sync_mod._para_text(p) for p in doc.element.body if p.tag == sync_mod.P_TAG]
            daily_count_before = sum(1 for t in body_texts if "每日档案" in t)
            self.assertEqual(daily_count_before, 2)

            # Simulate sync: add new rows
            new_rows = [
                {
                    "patient_id": "P1", "date": "2025-04-19 00:00:00", "info_id": "103",
                    "patient_info": "患者信息：姓名：测试，性别：男，年龄：50岁",
                    "doctor_advice": "###医嘱：头孢哌酮 2g 静滴",
                    "monitor": "",
                    "llm_day_summary": "",
                    "inspection_visit": "",
                    "operation_record": "",
                    "checkout": "",
                    "instrument_test": "",
                    "chief_complaint": "",
                    "history_illness": "",
                },
            ]

            new_daily = archive.merge_post_rows_by_date(new_rows)
            operation_by_date = archive.index_operation_records_by_calendar_date(new_rows)
            lab_groups_by_date = archive.index_lab_groups_by_calendar_date(new_rows)

            temp_doc = Document()
            archive.configure_document(temp_doc)
            for row in new_daily:
                date_label = row.get("date", "")[:10]
                archive.add_heading(temp_doc, f"3.X {date_label} 每日档案", 2)
                date_ops = operation_by_date.get(date_label, "")
                order_timeline = archive.build_daily_order_timeline(
                    row.get("doctor_advice", ""), date_ops, date_label,
                    timed_order_source=archive.deduplicate_clinical_orders(
                        row.get("doctor_advice", ""), ""
                    ),
                )
                summary_rows = [
                    ("检验异常", "无"),
                    ("监测项目", "无"),
                    ("医嘱/执行记录", archive.summarize_order_timeline(order_timeline)),
                    ("医生查房记录", "未见记录"),
                    ("病程记录", "未见记录"),
                ]
                archive.add_kv_table(temp_doc, summary_rows, widths=(3.6, 12.4), header="每日概览")
                archive.add_heading(temp_doc, "医嘱/执行记录", 3)
                archive.add_record_list(temp_doc, order_timeline, "无。")
                archive.add_heading(temp_doc, "病程记录", 3)
                archive.add_para(temp_doc, "未见本日有效病程记录。", size=9.6, color=archive.MUTED, italic=True)
                archive.add_heading(temp_doc, "检验异常摘要", 3)
                archive.add_lab_section(temp_doc, [], {}, "")
                archive.add_heading(temp_doc, "监测数据", 3)
                archive.add_monitor_section(temp_doc, row)

            insert_idx = sync_mod._find_body_child_index(doc, "追溯索引")
            self.assertIsNotNone(insert_idx)
            sync_mod._insert_body_children_before(doc, temp_doc, insert_idx)
            sync_mod._append_traceability(doc, new_daily)
            sync_mod._renumber_daily_headings(doc.element.body)

            doc.save(str(docx_path))

            # Verify
            doc2 = Document(str(docx_path))
            final_texts = [sync_mod._para_text(p) for p in doc2.element.body if p.tag == sync_mod.P_TAG]
            daily_count_after = sum(1 for t in final_texts if "每日档案" in t)
            self.assertEqual(daily_count_after, 3)
            self.assertIn("3.1 2025-04-17 每日档案", final_texts)
            self.assertIn("3.2 2025-04-18 每日档案", final_texts)
            self.assertIn("3.3 2025-04-19 每日档案", final_texts)
            self.assertIn("头孢哌酮", " ".join(final_texts))

    def test_preserves_section_4_after_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "sync_test2"
            out_dir.mkdir()
            docx_path = self._make_base_docx(out_dir, "P2")

            doc = Document(str(docx_path))
            texts_before = [sync_mod._para_text(p) for p in doc.element.body if p.tag == sync_mod.P_TAG]
            self.assertTrue(any("4. 追溯索引" in t for t in texts_before))

            # Sync new row
            new_rows = [{
                "patient_id": "P2", "date": "2025-04-19 00:00:00", "info_id": "201",
                "patient_info": "患者信息：姓名：测试2，性别：女，年龄：40岁",
                "doctor_advice": "", "monitor": "",
            }]
            new_daily = archive.merge_post_rows_by_date(new_rows)

            temp_doc = Document()
            archive.configure_document(temp_doc)
            for row in new_daily:
                archive.add_heading(temp_doc, f"3.X {row.get('date','')[:10]} 每日档案", 2)
                archive.add_kv_table(temp_doc, [], widths=(3.6, 12.4))
                archive.add_para(temp_doc, "无。", size=9.6, color=archive.MUTED, italic=True)

            insert_idx = sync_mod._find_body_child_index(doc, "追溯索引")
            sync_mod._insert_body_children_before(doc, temp_doc, insert_idx)
            sync_mod._append_traceability(doc, new_daily)
            sync_mod._renumber_daily_headings(doc.element.body)
            doc.save(str(docx_path))

            doc2 = Document(str(docx_path))
            texts_after = [sync_mod._para_text(p) for p in doc2.element.body if p.tag == sync_mod.P_TAG]
            self.assertTrue(any("4. 追溯索引" in t for t in texts_after))
            # Traceability should appear AFTER section 4 heading
            trace_idx = next(i for i, t in enumerate(texts_after) if "4. 追溯索引" in t)
            after_trace = texts_after[trace_idx:]
            self.assertTrue(any("2025-04-19" in t for t in after_trace),
                            "New date should appear in traceability section after heading")
```

- [ ] **Step 6: 运行集成测试**

```bash
python -m pytest tests/test_sync_patient_archives.py::SyncIntegrationTests -v
```

期望：PASS

---

### Task 4: 全量验证

**Files:**
- 无新建/修改

- [ ] **Step 1: 运行所有测试**

```bash
python -m pytest tests/ -v
```

期望：全部 PASS

- [ ] **Step 2: 提交**

```bash
git add scripts/build_patient_archive.py scripts/sync_patient_archives.py tests/test_sync_patient_archives.py docs/superpowers/
git commit -m "feat: add incremental sync script for patient archives"
```

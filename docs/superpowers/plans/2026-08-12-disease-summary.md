# 病情发展摘要（LLM 生成）实现计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 新增 `scripts/build_disease_summaries.py`，调用大模型为每个患者档案生成"病情发展摘要"并写入 .docx 第 5 节。

**Architecture:** 独立脚本 + 复用 `build_patient_archive` 的清洗函数生成每日纯文本，调用 OpenAI 兼容接口（qwen3-235b-thinking-2507）生成摘要，用 `python-docx` 底层 XML 在文档末尾追加/替换第 5 节。ThreadPoolExecutor 有界并发 + 指数退避重试 + 断点续跑。

**Tech Stack:** Python + openai + python-docx + openpyxl + json + ThreadPoolExecutor

---

### Task 1: 配置文件 config.json + 加载函数

**Files:**
- Create: `config.json`
- Modify: `.gitignore`
- Create: `scripts/build_disease_summaries.py`（骨架 + load_config）

- [ ] **Step 1: 写入 config.json**

```json
{
  "base_url": "https://openai.seu.edu.cn/v1",
  "api_key": "YOUR_API_KEY",
  "model": "qwen3-235b-thinking-2507"
}
```

- [ ] **Step 2: 将 config.json 加入 .gitignore**

在 `.gitignore` 末尾追加一行：

```
# --- 大模型配置 ---
config.json
```

- [ ] **Step 3: 创建脚本骨架和 load_config**

创建 `scripts/build_disease_summaries.py`：

```python
import argparse
import csv
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from docx import Document
from openai import OpenAI

import build_patient_archive as archive

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
P_TAG = f"{{{W_NS}}}p"
T_TAG = f"{{{W_NS}}}t"
TBL_TAG = f"{{{W_NS}}}tbl"

CONFIG_PATH = Path.cwd() / "config.json"
SECTION5_HEADING = "5. 病情发展摘要"


def load_config():
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        config = json.load(f)
    for key in ("base_url", "api_key", "model"):
        if not config.get(key):
            raise SystemExit(f"config.json 缺少字段：{key}")
    return config
```

- [ ] **Step 4: 验证 load_config 可用**

```bash
python -c "import sys; sys.path.insert(0, 'scripts'); import importlib.util; spec = importlib.util.spec_from_file_location('summ', 'scripts/build_disease_summaries.py'); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); print(m.load_config()['model'])"
```

期望输出：`qwen3-235b-thinking-2507`

- [ ] **Step 5: 提交（config.json 已 gitignore，不提交）**

```bash
git add .gitignore scripts/build_disease_summaries.py
git commit -m "feat: add config loading and skeleton for disease summary script"
```

注意：`config.json` 含真实 API key，已加入 `.gitignore`，不会被提交。

---

### Task 2: 每日文本生成函数 build_daily_text_summary

**Files:**
- Modify: `scripts/build_patient_archive.py`（在 `build_document_from_rows` 之后追加）

- [ ] **Step 1: 写入函数**

在 `build_document_from_rows` 函数（约 2766 行）之后、`build_document` 之前插入：

```python
def build_daily_text_summary(patient_id, pre_rows, post_rows):
    """Build a plain-text digest of the cleaned daily archive content for LLM input."""
    raw_post_rows = sorted(post_rows, key=lambda r: r.get("date", ""))
    daily_rows = merge_post_rows_by_date(raw_post_rows)
    master = extract_patient_master(raw_post_rows, pre_rows, patient_id)

    lines = [
        f"患者：{master.get('姓名', patient_id)}，性别：{master.get('性别', '')}，"
        f"年龄：{master.get('年龄', '')}，床位：{master.get('床位号', '')}，"
        f"病区：{master.get('病区', '')}",
    ]

    operation_records_by_date = index_operation_records_by_calendar_date(raw_post_rows)
    lab_groups_by_date = index_lab_groups_by_calendar_date(raw_post_rows)
    all_doctor_advice = "\n".join(
        row.get("doctor_advice", "") for row in raw_post_rows if row.get("doctor_advice")
    )
    all_timed_alias_orders = deduplicate_clinical_orders(all_doctor_advice, "")
    lab_history = {}

    for idx, row in enumerate(daily_rows, 1):
        date_label = row.get("date", "")[:10] or f"第{idx}天"
        lines.append("")
        lines.append(f"【{date_label}】")

        daily_operation_records = operation_records_by_date.get(date_label, "")
        order_timeline = build_daily_order_timeline(
            row.get("doctor_advice", ""),
            daily_operation_records,
            date_label,
            timed_order_source=all_timed_alias_orders,
        )
        if order_timeline:
            lines.append("医嘱/执行：")
            lines.extend(f"- {item}" for item in order_timeline)

        daily_lab_groups = lab_groups_by_date.get(date_label, [])
        lab_groups = abnormal_lab_groups(daily_lab_groups, lab_history)
        if lab_groups:
            lab_summaries, _ = summarize_abnormal_lab_items(lab_groups)
            lines.append("检验异常：" + "；".join(lab_summaries))

        rounds = build_daily_rounds_summary(
            row.get("inspection_visit", ""),
            daily_operation_records,
            date_label,
        )
        for round_event in rounds:
            lines.append(
                f"查房({round_event['time']})：问题：{round_event['problems']}"
                f"；计划：{round_event['plan']}"
            )

        progress_text = build_daily_progress_summary(daily_operation_records, date_label)
        if progress_text:
            lines.append(f"病程：{progress_text}")

        series, findings = monitor_findings(row.get("monitor", ""))
        if findings:
            monitor_summaries, _ = summarize_monitor_findings(findings)
            lines.append("监测变化：" + "；".join(monitor_summaries))

    return "\n".join(lines)
```

- [ ] **Step 2: 验证函数可调用**

```bash
python -c "import importlib.util; spec = importlib.util.spec_from_file_location('a', 'scripts/build_patient_archive.py'); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); t = m.build_daily_text_summary('P1', [], [{'patient_id':'P1','date':'2025-04-17 00:00:00','info_id':'1','patient_info':'患者信息：姓名：测试，性别：男，年龄：50岁','doctor_advice':'###医嘱：氯化钠注射液 100ml','monitor':'','inspection_visit':'','operation_record':''}]); print(t[:80])"
```

期望：打印出含 `患者：测试` 和 `【2025-04-17】` 的文本

- [ ] **Step 3: 提交**

```bash
git add scripts/build_patient_archive.py
git commit -m "feat: add build_daily_text_summary for LLM input"
```

---

### Task 3: LLM 客户端 + 提示词 + JSON 解析

**Files:**
- Modify: `scripts/build_disease_summaries.py`

- [ ] **Step 1: 写入系统提示词和提示词构建函数**

在 `load_config` 之后追加：

```python
SYSTEM_PROMPT = (
    "你是重症医学科主任医师，请根据患者入科以来的每日记录，"
    "总结患者当前状况和病情发展趋势。\n\n"
    "要求：\n"
    "1. 先写一段“病情发展摘要”（150-300字），概括患者当前状况\n"
    "2. 再列 3-6 个“关键趋势要点”，每条一句话\n"
    "3. 客观、基于记录，不臆测记录中没有的信息\n"
    "4. 内容精简，总篇幅控制在 500 字以内\n\n"
    "输出格式（严格 JSON，不要输出其他任何内容）：\n"
    '{"summary": "……", "trend_points": ["……", "……"]}'
)


def build_messages(old_summary, daily_text):
    user_parts = []
    if old_summary:
        user_parts.append(
            "以下是上次生成的病情发展摘要，请在此基础上结合新增记录更新：\n"
            + old_summary
        )
    user_parts.append("患者入科以来的每日记录如下：\n" + daily_text)
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "\n\n".join(user_parts)},
    ]
```

- [ ] **Step 2: 写入 LLM 调用函数（带重试退避）**

```python
def call_llm(client, model, messages, max_retries=3):
    last_error = None
    for attempt in range(1, max_retries + 1):
        try:
            response = client.chat.completions.create(
                model=model,
                messages=messages,
                temperature=0.3,
            )
            content = response.choices[0].message.content or ""
            if not content:
                content = getattr(
                    response.choices[0].message, "reasoning_content", ""
                ) or ""
            return content
        except Exception as exc:
            last_error = exc
            if attempt < max_retries:
                time.sleep(2 ** attempt)
    raise last_error
```

- [ ] **Step 3: 写入 JSON 解析函数**

```python
def parse_summary_response(text):
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("response has no JSON object")
    data = json.loads(text[start:end + 1])
    summary = str(data.get("summary", "")).strip()
    trend_points = data.get("trend_points", [])
    if not isinstance(trend_points, list):
        trend_points = []
    trend_points = [str(p).strip() for p in trend_points if str(p).strip()]
    if not summary and not trend_points:
        raise ValueError("empty summary")
    return summary, trend_points
```

- [ ] **Step 4: 提交**

```bash
git add scripts/build_disease_summaries.py
git commit -m "feat: add LLM client, prompt builder and response parser"
```

---

### Task 4: Word 第 5 节定位/提取/写入

**Files:**
- Modify: `scripts/build_disease_summaries.py`

- [ ] **Step 1: 写入 XML 工具和第 5 节函数**

追加：

```python
def _para_text(element):
    return "".join(node.text or "" for node in element.iter(T_TAG))


def find_section5_heading(doc):
    body = doc.element.body
    for i, child in enumerate(body):
        if child.tag == P_TAG and _para_text(child).startswith(SECTION5_HEADING):
            return i
    return None


def extract_old_summary(doc):
    idx = find_section5_heading(doc)
    if idx is None:
        return ""
    body = doc.element.body
    texts = []
    for child in list(body)[idx:]:
        if child.tag == P_TAG:
            texts.append(_para_text(child))
    return "\n".join(texts)


def _remove_section5(doc):
    idx = find_section5_heading(doc)
    if idx is None:
        return
    body = doc.element.body
    for child in list(body)[idx:]:
        body.remove(child)


def write_section5(doc, summary, trend_points):
    _remove_section5(doc)
    archive.add_heading(doc, SECTION5_HEADING, 1)
    archive.add_para(doc, f"【摘要】{summary}", size=10, after=6)
    archive.add_heading(doc, "【发展趋势】", 2)
    for point in trend_points:
        archive.add_para(doc, f"• {point}", size=9.5, after=3)
```

- [ ] **Step 2: 验证第 5 节函数（用临时 docx）**

```bash
python -c "import sys; sys.path.insert(0, 'scripts'); import importlib.util; spec = importlib.util.spec_from_file_location('s', 'scripts/build_disease_summaries.py'); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); from docx import Document; d = Document(); m.archive.add_heading(d, '4. 追溯索引', 1); m.write_section5(d, '患者病情稳定', ['趋势一', '趋势二']); d.save('tmp_section5.docx'); d2 = Document('tmp_section5.docx'); print(m.find_section5_heading(d2)); print(m.extract_old_summary(d2)[:50]); import os; os.remove('tmp_section5.docx')"
```

期望：打印 `None` 之前的 find 结果为 `1`（第 5 节标题索引），extract 结果含 `【摘要】患者病情稳定`

- [ ] **Step 3: 提交**

```bash
git add scripts/build_disease_summaries.py
git commit -m "feat: add section 5 locate/extract/write for disease summary"
```

---

### Task 5: 单患者处理 + CLI 入口

**Files:**
- Modify: `scripts/build_disease_summaries.py`

- [ ] **Step 1: 写入单患者处理函数**

追加：

```python
def process_patient(task):
    client, patient_id, output_dir, config, pre_rows, post_rows, overwrite = task
    output_dir = Path(output_dir)
    existing = sorted(output_dir.glob(f"{patient_id}_*.docx"))
    if not existing:
        return patient_id, "no_docx"
    docx_path = str(existing[0])
    try:
        doc = Document(docx_path)
        if not overwrite and find_section5_heading(doc) is not None:
            return patient_id, "skipped_existing"

        daily_text = archive.build_daily_text_summary(patient_id, pre_rows, post_rows)
        old_summary = extract_old_summary(doc)

        messages = build_messages(old_summary, daily_text)
        raw = call_llm(client, config["model"], messages)
        summary, trend_points = parse_summary_response(raw)

        write_section5(doc, summary, trend_points)
        doc.save(docx_path)
        return patient_id, "summarized"
    except Exception as exc:
        return patient_id, f"failed: {exc}"
```

- [ ] **Step 2: 写入 main 入口**

追加：

```python
def main():
    parser = argparse.ArgumentParser(
        description="Generate disease summary (LLM) for patient archives."
    )
    parser.add_argument("output_dir")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--patient-id", default=None)
    args = parser.parse_args()

    config = load_config()
    output_dir = Path(args.output_dir)

    pre_map = archive.load_all_rows(archive.PRE_FILE)
    post_map = archive.load_all_rows(archive.POST_FILE)

    index_path = output_dir / "patient_archive_index.csv"
    if index_path.exists():
        with index_path.open("r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        patient_ids = [
            r["patient_id"] for r in rows
            if r.get("status") in ("created", "skipped_existing")
        ]
    else:
        patient_ids = sorted(set(post_map) | set(pre_map))

    if args.patient_id:
        patient_ids = [args.patient_id]

    client = OpenAI(base_url=config["base_url"], api_key=config["api_key"])

    tasks = [
        (
            client,
            pid,
            str(output_dir),
            config,
            pre_map.get(pid, []),
            post_map.get(pid, []),
            args.overwrite,
        )
        for pid in patient_ids
    ]

    summarized = 0
    skipped = 0
    failed = 0

    workers = max(1, int(args.workers or 1))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(process_patient, task): task[1] for task in tasks}
        for future in as_completed(futures):
            pid = futures[future]
            _, status = future.result()
            if status == "summarized":
                summarized += 1
            elif status == "skipped_existing":
                skipped += 1
            else:
                failed += 1
                print(f"  failed: {pid} {status}")
            total = summarized + skipped + failed
            if total % 50 == 0 or total == len(tasks):
                print(
                    f"progress {total}/{len(tasks)} summarized={summarized} "
                    f"skipped={skipped} failed={failed}",
                    flush=True,
                )

    print(f"\nDone. summarized={summarized} skipped={skipped} failed={failed}")


if __name__ == "__main__":
    main()
```

- [ ] **Step 3: 验证脚本 --help 可用**

```bash
python scripts/build_disease_summaries.py --help
```

期望：打印 usage 信息，无报错

- [ ] **Step 4: 提交**

```bash
git add scripts/build_disease_summaries.py
git commit -m "feat: add per-patient processing and CLI for disease summary"
```

---

### Task 6: 测试

**Files:**
- Create: `tests/test_build_disease_summaries.py`

- [ ] **Step 1: 写入测试文件**

```python
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

from docx import Document

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

ARCHIVE_PATH = SCRIPTS_DIR / "build_patient_archive.py"
ARCHIVE_SPEC = importlib.util.spec_from_file_location("build_patient_archive", ARCHIVE_PATH)
archive = importlib.util.module_from_spec(ARCHIVE_SPEC)
ARCHIVE_SPEC.loader.exec_module(archive)

SCRIPT_PATH = SCRIPTS_DIR / "build_disease_summaries.py"
SPEC = importlib.util.spec_from_file_location("build_disease_summaries", SCRIPT_PATH)
summ = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(summ)


class FakeMessage:
    def __init__(self, content):
        self.content = content
        self.reasoning_content = None


class FakeChoice:
    def __init__(self, content):
        self.message = FakeMessage(content)


class FakeResponse:
    def __init__(self, content):
        self.choices = [FakeChoice(content)]


class FakeCompletions:
    def __init__(self, content):
        self._content = content

    def create(self, **kwargs):
        return FakeResponse(self._content)


class FakeChat:
    def __init__(self, content):
        self.completions = FakeCompletions(content)


class FakeClient:
    def __init__(self, content):
        self.chat = FakeChat(content)


class ParseSummaryResponseTests(unittest.TestCase):
    def test_parses_plain_json(self):
        summary, points = summ.parse_summary_response(
            '{"summary": "患者病情稳定", "trend_points": ["体温正常", "血压平稳"]}'
        )
        self.assertEqual(summary, "患者病情稳定")
        self.assertEqual(points, ["体温正常", "血压平稳"])

    def test_parses_code_fenced_json(self):
        summary, points = summ.parse_summary_response(
            '```json\n{"summary": "稳定", "trend_points": ["a"]}\n```'
        )
        self.assertEqual(summary, "稳定")
        self.assertEqual(points, ["a"])

    def test_raises_on_non_json(self):
        with self.assertRaises(ValueError):
            summ.parse_summary_response("这不是 JSON")


class BuildMessagesTests(unittest.TestCase):
    def test_includes_old_summary_when_present(self):
        messages = summ.build_messages("旧摘要内容", "每日记录")
        user = messages[1]["content"]
        self.assertIn("旧摘要内容", user)
        self.assertIn("每日记录", user)
        self.assertEqual(messages[0]["role"], "system")

    def test_omits_old_summary_when_empty(self):
        messages = summ.build_messages("", "每日记录")
        user = messages[1]["content"]
        self.assertNotIn("上次生成", user)
        self.assertIn("每日记录", user)


class Section5Tests(unittest.TestCase):
    def _make_doc(self):
        doc = Document()
        archive.add_heading(doc, "4. 追溯索引", 1)
        archive.add_para(doc, "2025-04-17｜原始 1 行｜info_id：1", size=8.7, after=2)
        return doc

    def test_write_and_find_section5(self):
        doc = self._make_doc()
        summ.write_section5(doc, "患者病情稳定", ["体温正常", "血压平稳"])
        idx = summ.find_section5_heading(doc)
        self.assertIsNotNone(idx)

    def test_replace_section5_on_rewrite(self):
        doc = self._make_doc()
        summ.write_section5(doc, "第一版摘要", ["要点一"])
        summ.write_section5(doc, "第二版摘要", ["要点二"])
        old = summ.extract_old_summary(doc)
        self.assertIn("第二版摘要", old)
        self.assertNotIn("第一版摘要", old)

    def test_extract_old_summary_returns_empty_when_absent(self):
        doc = self._make_doc()
        self.assertEqual(summ.extract_old_summary(doc), "")


class ProcessPatientTests(unittest.TestCase):
    def test_process_patient_summarizes_and_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            post_rows = [{
                "patient_id": "P1", "date": "2025-04-17 00:00:00", "info_id": "1",
                "patient_info": "患者信息：姓名：测试，性别：男，年龄：50岁",
                "doctor_advice": "###医嘱：氯化钠注射液 100ml",
                "monitor": "", "inspection_visit": "", "operation_record": "",
                "llm_day_summary": "",
            }]
            archive.build_document_from_rows("P1", [], post_rows, out_dir)

            client = FakeClient('{"summary": "患者病情稳定", "trend_points": ["体温正常"]}')
            config = {"base_url": "x", "api_key": "x", "model": "m"}
            task = (client, "P1", str(out_dir), config, [], post_rows, False)

            pid, status = summ.process_patient(task)
            self.assertEqual(status, "summarized")

            docx_path = next(out_dir.glob("P1_*.docx"))
            doc = Document(str(docx_path))
            self.assertIsNotNone(summ.find_section5_heading(doc))
            self.assertIn("患者病情稳定", summ.extract_old_summary(doc))

    def test_process_patient_skips_existing_without_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            post_rows = [{
                "patient_id": "P1", "date": "2025-04-17 00:00:00", "info_id": "1",
                "patient_info": "患者信息：姓名：测试，性别：男，年龄：50岁",
                "doctor_advice": "", "monitor": "",
            }]
            archive.build_document_from_rows("P1", [], post_rows, out_dir)
            docx_path = next(out_dir.glob("P1_*.docx"))
            doc = Document(str(docx_path))
            summ.write_section5(doc, "已有摘要", ["已有要点"])
            doc.save(str(docx_path))

            client = FakeClient('{"summary": "新", "trend_points": ["x"]}')
            config = {"base_url": "x", "api_key": "x", "model": "m"}
            task = (client, "P1", str(out_dir), config, [], post_rows, False)

            pid, status = summ.process_patient(task)
            self.assertEqual(status, "skipped_existing")

    def test_process_patient_reports_no_docx(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = FakeClient("{}")
            config = {"base_url": "x", "api_key": "x", "model": "m"}
            task = (client, "NOPE", str(tmp), config, [], [], False)
            pid, status = summ.process_patient(task)
            self.assertEqual(status, "no_docx")
```

- [ ] **Step 2: 运行测试**

```bash
python -m pytest tests/test_build_disease_summaries.py -v
```

期望：全部 PASS

- [ ] **Step 3: 提交**

```bash
git add tests/test_build_disease_summaries.py
git commit -m "test: add disease summary unit tests"
```

---

### Task 7: 全量验证

**Files:**
- 无新建/修改

- [ ] **Step 1: 运行所有测试**

```bash
python -m pytest tests/ -v
```

期望：全部 PASS

- [ ] **Step 2: 对单个真实患者试跑（可选，需联网）**

```bash
python scripts/build_disease_summaries.py output/patient_archives --patient-id ZY000000000001 --overwrite
```

期望：该患者 .docx 末尾出现第 5 节

- [ ] **Step 3: 提交**

```bash
git add docs/superpowers/plans/2026-08-12-disease-summary.md
git commit -m "docs: add disease summary implementation plan"
```

"""Repair section 5 post-transfer summaries and export corrected DOCX to Markdown.

The source tree is never modified.  Each source document is copied to a new
output tree, only the ``转入后病情`` subsection is replaced, and a Markdown
version is written beside the batch's DOCX tree.
"""

import argparse
import csv
import json
import os
import re
import shutil
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from pathlib import Path

from docx import Document
from docx.document import Document as _Document
from docx.oxml.table import CT_Tbl
from docx.oxml.text.paragraph import CT_P
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph
try:
    from openai import OpenAI
except ModuleNotFoundError:  # --local uses no model client.
    OpenAI = None

import build_post_transfer_summaries as post


WORD_DIR_NAME = "修复后Word"
MARKDOWN_DIR_NAME = "Markdown"
GROUP_NAMES = ("带入科前记录", "不带入科前记录")
DEFAULT_OUTPUT_ROOT = (
    Path.cwd() / "output" / "patient_archives_template_style_20260909_repaired_20260912"
)

BATCH_REPAIR_PROMPT = (
    post.REPAIR_PROMPT
    + "\n你将同时收到多个彼此独立的病例。每个病例都用CASE标识包围。必须逐个处理，"
    "绝对不得把不同病例的日期、数值、病情或治疗互相混用。对每个病例严格按以下"
    "结构输出，标识行必须原样保留：\n"
    "<<<CASE:病例标识>>>\n"
    "YYYY-MM-DD：每日一句。\n"
    "病情发展趋势：一段总结。\n"
    "<<<END_CASE>>>\n"
    "除这些病例块外不要输出任何内容。"
)
BATCH_CASE_RE = re.compile(
    r"<<<CASE:([A-Z0-9_-]+)>>>(.*?)<<<END_CASE>>>",
    re.S,
)


def iter_block_items(parent):
    """Yield paragraphs and tables in document order."""
    if isinstance(parent, _Document):
        parent_element = parent.element.body
        parent_obj = parent
    elif isinstance(parent, _Cell):
        parent_element = parent._tc
        parent_obj = parent
    else:
        raise TypeError(f"unsupported parent type: {type(parent)!r}")
    for child in parent_element.iterchildren():
        if isinstance(child, CT_P):
            yield Paragraph(child, parent_obj)
        elif isinstance(child, CT_Tbl):
            yield Table(child, parent_obj)


def _escape_markdown_cell(value):
    text = re.sub(r"\s*\n\s*", "<br>", value or "").strip()
    return text.replace("\\", "\\\\").replace("|", "\\|")


def _table_markdown(table):
    rows = [
        [_escape_markdown_cell(cell.text) for cell in row.cells]
        for row in table.rows
    ]
    if not rows:
        return []
    width = max(len(row) for row in rows)
    rows = [row + [""] * (width - len(row)) for row in rows]
    result = [
        "| " + " | ".join(rows[0]) + " |",
        "| " + " | ".join(["---"] * width) + " |",
    ]
    result.extend("| " + " | ".join(row) + " |" for row in rows[1:])
    return result


def document_to_markdown(doc):
    """Convert the body structure used by these archives to readable Markdown."""
    lines = []
    for block in iter_block_items(doc):
        if isinstance(block, Table):
            table_lines = _table_markdown(block)
            if table_lines:
                if lines and lines[-1] != "":
                    lines.append("")
                lines.extend(table_lines)
                lines.append("")
            continue
        text = block.text.strip()
        if not text:
            continue
        style_id = (block.style.style_id if block.style is not None else "").casefold()
        style_name = (block.style.name if block.style is not None else "").casefold()
        level = None
        for value in (style_id, style_name.replace(" ", "")):
            match = re.fullmatch(r"(?:heading|标题)([1-6])", value)
            if match:
                level = int(match.group(1))
                break
        prefix = "#" * level + " " if level else ""
        for index, part in enumerate(text.splitlines()):
            part = part.strip()
            if part:
                lines.append((prefix if index == 0 else "") + part)
        lines.append("")
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines) + "\n"


def _digest_from_existing_section(doc):
    lines = post._section_lines_after_heading(doc, post.POST_TRANSFER_LABEL)
    blocks = []
    for line in lines:
        match = re.match(r"^(\d{4}-\d{2}-\d{2})[：:](.*)$", line, re.S)
        if match:
            blocks.append(f"【{match.group(1)}】\n现有摘要：{match.group(2).strip()}")
    return "\n".join(blocks)


def _digest_chunks(digest, max_chars, max_days=24):
    blocks = [
        (date_label, "【" + date_label + "】\n" + "\n".join(lines))
        for date_label, lines in post.daily_digest_blocks(digest)
    ]
    if not blocks:
        return []
    chunks = []
    current = []
    current_chars = 0
    for date_label, block in blocks:
        if current and (
            current_chars + len(block) + 2 > max_chars or len(current) >= max_days
        ):
            chunks.append("\n\n".join(current))
            current = []
            current_chars = 0
        if len(block) > max_chars:
            block = post.summ.truncate_daily_text(block, max_chars=max_chars)
        current.append(block)
        current_chars += len(block) + 2
    if current:
        chunks.append("\n\n".join(current))
    return chunks


def _expected_dates(digest):
    return [date_label for date_label, _ in post.daily_digest_blocks(digest)]


def _retry_messages(messages, raw, error):
    return messages + [
        {"role": "assistant", "content": raw or ""},
        {
            "role": "user",
            "content": (
                f"上次输出未通过质控：{error}。请从头重新输出，严格遵守日期覆盖、"
                "每日一句、删除文书元数据、禁止截断和最后一行趋势等全部要求。"
            ),
        },
    ]


def _call_combined(client, config, digest, attempts=2):
    dates = _expected_dates(digest)
    messages = post.build_repair_messages(digest)
    request_config = dict(config)
    request_config["max_tokens"] = min(
        int(config.get("max_tokens", 8192)),
        max(2048, len(dates) * 300 + 800),
    )
    last_error = None
    raw = ""
    for _ in range(attempts):
        try:
            raw = post.call_llm_robust(client, request_config, messages, retries=2)
            daily_lines, trend = post.normalize_repaired_section(raw)
            return post.validate_repaired_section(daily_lines, trend, dates)
        except Exception as exc:
            last_error = exc
            messages = _retry_messages(messages, raw, exc)
    raise last_error


def _call_chunked(client, config, chunks):
    all_daily = []
    for chunk in chunks:
        dates = _expected_dates(chunk)
        messages = post.build_daily_messages(chunk)
        raw = ""
        last_error = None
        for _ in range(2):
            try:
                raw = post.call_llm_robust(client, config, messages, retries=2)
                daily = post.normalize_daily_lines(raw)
                daily = post.validate_repaired_daily_lines(daily, dates)
                all_daily.extend(daily)
                last_error = None
                break
            except Exception as exc:
                last_error = exc
                messages = _retry_messages(messages, raw, exc)
        if last_error is not None:
            raise last_error
    raw_trend = post.call_llm_robust(
        client,
        config,
        post.build_trend_messages(all_daily),
        retries=2,
    )
    trend = raw_trend.strip()
    return post.validate_repaired_section(
        all_daily,
        trend,
        [line[:10] for line in all_daily],
    )


def call_model_repair(client, config, digest):
    chunks = _digest_chunks(digest, int(config.get("max_input_chars", 40000)))
    if not chunks:
        raise ValueError("文档中没有可识别的逐日记录")
    if len(chunks) == 1:
        return _call_combined(client, config, chunks[0])
    return _call_chunked(client, config, chunks)


def _force_one_sentence(line):
    match = re.match(r"^(\d{4}-\d{2}-\d{2})[：:](.*)$", line or "", re.S)
    if not match:
        return line
    date_label, body = match.groups()
    body = post._clean_summary_item(body)
    body = re.sub(r"[。！？!?]+", "；", body).strip(" ；;，,")
    body = re.sub(r"[；;]{2,}", "；", body).strip(" ；;")
    if len(body) > 220:
        clauses = [part.strip() for part in re.split(r"[；;]", body) if part.strip()]
        selected = []
        for clause in clauses:
            candidate = "；".join(selected + [clause])
            if selected and len(candidate) > 220:
                break
            if len(clause) > 220:
                comma_parts = [
                    part.strip() for part in re.split(r"[，,]", clause) if part.strip()
                ]
                compact = []
                for part in comma_parts:
                    value = "，".join(compact + [part])
                    if compact and len(value) > 220:
                        break
                    compact.append(part)
                clause = "，".join(compact)
            selected.append(clause)
        body = "；".join(selected) or body
    body = body or "当日记录未提供可归纳的病情变化"
    return post.normalize_daily_sentence(f"{date_label}：{body}")


def model_digest_from_local_draft(digest):
    """Give the model concise, source-grounded candidates instead of raw long notes."""
    lines = [_force_one_sentence(line) for line in post.build_local_daily_lines(digest)]
    return "\n".join(
        f"【{line[:10]}】\n待润色摘要：{line[11:]}"
        for line in lines
        if re.match(r"^\d{4}-\d{2}-\d{2}[：:]", line)
    )


def _prepare_case(record):
    doc = Document(str(record["source_path"]))
    if post.find_post_transfer_heading(doc) is None:
        raise ValueError("未找到“转入后病情”标题")
    digest = post.build_digest_from_document(doc) or _digest_from_existing_section(doc)
    dates = _expected_dates(digest)
    if not dates:
        raise ValueError("未找到任何逐日日期")
    prepared = dict(record)
    prepared.update(
        {
            "digest": digest,
            "compact_digest": model_digest_from_local_draft(digest),
            "dates": dates,
        }
    )
    return prepared


def _write_case(prepared, daily_lines, trend):
    source_path = prepared["source_path"]
    word_path = prepared["word_path"]
    markdown_path = prepared["markdown_path"]
    word_path.parent.mkdir(parents=True, exist_ok=True)
    markdown_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = word_path.with_suffix(word_path.suffix + ".tmp")
    shutil.copy2(str(source_path), str(tmp_path))
    try:
        doc = Document(str(tmp_path))
        if not post.replace_post_transfer_section(doc, daily_lines + [trend]):
            raise ValueError("写回“转入后病情”失败")
        doc.save(str(tmp_path))
        os.replace(str(tmp_path), str(word_path))
        markdown_path.write_text(document_to_markdown(doc), encoding="utf-8")
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise


def _batch_messages(prepared_cases):
    blocks = []
    for case in prepared_cases:
        blocks.append(
            f"<<<INPUT_CASE:{case['case_id']}>>>\n"
            f"{case['compact_digest']}\n"
            "<<<END_INPUT_CASE>>>"
        )
    return [
        {"role": "system", "content": BATCH_REPAIR_PROMPT},
        {
            "role": "user",
            "content": "请分别重写以下病例，严禁病例间信息混用：\n\n" + "\n\n".join(blocks),
        },
    ]


def _call_batch_model(client, config, prepared_cases):
    total_days = sum(len(case["dates"]) for case in prepared_cases)
    request_config = dict(config)
    request_config["max_tokens"] = min(
        int(config.get("max_tokens", 16384)),
        max(4096, total_days * 220 + len(prepared_cases) * 500),
    )
    raw = post.call_llm_robust(
        client,
        request_config,
        _batch_messages(prepared_cases),
        retries=2,
    )
    return {case_id: content.strip() for case_id, content in BATCH_CASE_RE.findall(raw)}


def repair_group(records, client, config, use_local=False):
    """Repair several independent documents with one isolated multi-case call."""
    group_started = time.perf_counter()
    results = []
    prepared_cases = []
    for record in records:
        try:
            prepared_cases.append(_prepare_case(record))
        except Exception as exc:
            results.append(
                {
                    **record,
                    "status": "failed",
                    "method": "",
                    "days": 0,
                    "seconds": round(time.perf_counter() - group_started, 2),
                    "model_error": "",
                    "error": str(exc),
                }
            )

    batch_candidates = [case for case in prepared_cases if len(case["dates"]) <= 24]
    long_cases = [case for case in prepared_cases if len(case["dates"]) > 24]
    model_sections = {}
    batch_error = ""
    if batch_candidates and not use_local:
        try:
            model_sections = _call_batch_model(client, config, batch_candidates)
        except Exception as exc:
            batch_error = str(exc)

    for case in prepared_cases:
        method = "local"
        model_error = batch_error
        try:
            if use_local:
                daily, trend = local_repair(case["digest"])
            elif case in long_cases:
                try:
                    daily, trend = call_model_repair(client, config, case["compact_digest"])
                    method = "single_model"
                except Exception as exc:
                    model_error = str(exc)
                    daily, trend = local_repair(case["digest"])
                    method = "local_fallback"
            else:
                content = model_sections.get(case["case_id"], "")
                try:
                    if not content:
                        raise ValueError("批量模型响应缺少病例块")
                    daily, trend = post.normalize_repaired_section(content)
                    daily, trend = post.validate_repaired_section(
                        daily,
                        trend,
                        case["dates"],
                    )
                    method = "batch_model"
                except Exception as exc:
                    model_error = str(exc) if not batch_error else batch_error + " | " + str(exc)
                    daily, trend = local_repair(case["digest"])
                    method = "local_fallback"
            _write_case(case, daily, trend)
            status = "updated"
            error = ""
        except Exception as exc:
            status = "failed"
            error = str(exc)
            method = ""
            daily = []
        results.append(
            {
                **case,
                "status": status,
                "method": method,
                "days": len(daily),
                "seconds": round(time.perf_counter() - group_started, 2),
                "model_error": model_error,
                "error": error,
            }
        )
    return results


def local_repair(digest):
    dates = _expected_dates(digest)
    daily = [_force_one_sentence(line) for line in post.build_local_daily_lines(digest)]
    daily = post.validate_repaired_daily_lines(daily, dates)
    trend = post.build_local_trend(daily, [])
    try:
        return post.validate_repaired_section(daily, trend, dates)
    except ValueError:
        first, last = dates[0], dates[-1]
        trend = (
            f"{post.TREND_LABEL}患者自{first}起接受ICU监护治疗，住院期间病情和"
            f"治疗经过见上述逐日记录；截至{last}，末次病情以原始记录为准。"
        )
        return post.validate_repaired_section(daily, trend, dates)


def repair_one(source_path, word_path, markdown_path, client, config, use_local=False):
    started = time.perf_counter()
    tmp_path = word_path.with_suffix(word_path.suffix + ".tmp")
    word_path.parent.mkdir(parents=True, exist_ok=True)
    markdown_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(str(source_path), str(tmp_path))
    model_error = ""
    try:
        doc = Document(str(tmp_path))
        if post.find_post_transfer_heading(doc) is None:
            raise ValueError("未找到“转入后病情”标题")
        digest = post.build_digest_from_document(doc) or _digest_from_existing_section(doc)
        if not _expected_dates(digest):
            os.replace(str(tmp_path), str(word_path))
            markdown_path.write_text(document_to_markdown(doc), encoding="utf-8")
            return {
                "status": "updated",
                "method": "passthrough_no_daily",
                "days": 0,
                "model_error": "",
                "error": "",
                "seconds": round(time.perf_counter() - started, 2),
            }
        method = "local"
        if not use_local:
            try:
                compact_digest = model_digest_from_local_draft(digest)
                daily_lines, trend = call_model_repair(client, config, compact_digest)
                method = "model"
            except Exception as exc:
                model_error = str(exc)
                daily_lines, trend = local_repair(digest)
                method = "local_fallback"
        else:
            daily_lines, trend = local_repair(digest)
        if not post.replace_post_transfer_section(
            doc,
            daily_lines + [trend],
        ):
            raise ValueError("写回“转入后病情”失败")
        doc.save(str(tmp_path))
        os.replace(str(tmp_path), str(word_path))
        markdown_path.write_text(document_to_markdown(doc), encoding="utf-8")
        return {
            "status": "updated",
            "method": method,
            "days": len(daily_lines),
            "model_error": model_error,
            "seconds": round(time.perf_counter() - started, 2),
        }
    except Exception as exc:
        if tmp_path.exists():
            tmp_path.unlink()
        return {
            "status": "failed",
            "method": "",
            "days": 0,
            "model_error": model_error,
            "error": str(exc),
            "seconds": round(time.perf_counter() - started, 2),
        }


def repair_local_record(record, config):
    """Repair one document in a worker process without parsing it twice."""
    result = repair_one(
        record["source_path"],
        record["word_path"],
        record["markdown_path"],
        None,
        config,
        use_local=True,
    )
    return {**record, **result}


def discover(source_root):
    tasks = []
    for group in GROUP_NAMES:
        folder = source_root / group
        if folder.is_dir():
            tasks.extend(
                (group, path)
                for path in sorted(folder.glob("*.docx"))
                if not path.name.startswith("~$")
            )
    return tasks


def failed_patient_ids(report_path):
    payload = json.loads(Path(report_path).read_text(encoding="utf-8"))
    return {
        row.get("file", "").split("_", 1)[0]
        for row in payload.get("results", [])
        if row.get("status") == "failed" and row.get("file")
    }


def _write_reports(output_root, results):
    fields = (
        "group",
        "patient_id",
        "file",
        "status",
        "method",
        "days",
        "seconds",
        "model_error",
        "error",
        "word_path",
        "markdown_path",
    )
    csv_path = output_root / "repair_report.csv"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(results)
    summary = {
        "total": len(results),
        "updated": sum(row["status"] == "updated" for row in results),
        "failed": sum(row["status"] == "failed" for row in results),
        "model": sum(
            row.get("method") in {"model", "batch_model", "single_model"}
            for row in results
        ),
        "batch_model": sum(row.get("method") == "batch_model" for row in results),
        "single_model": sum(row.get("method") == "single_model" for row in results),
        "local_fallback": sum(row.get("method") == "local_fallback" for row in results),
        "local": sum(row.get("method") == "local" for row in results),
        "passthrough_no_daily": sum(
            row.get("method") == "passthrough_no_daily" for row in results
        ),
        "days": sum(int(row.get("days") or 0) for row in results),
        "by_group": {
            group: sum(row["group"] == group for row in results)
            for group in GROUP_NAMES
        },
    }
    json_path = output_root / "repair_report.json"
    json_path.write_text(
        json.dumps({"summary": summary, "results": results}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return csv_path, json_path, summary


def main():
    parser = argparse.ArgumentParser(
        description="Repair post-transfer summaries and export corrected archives to Markdown."
    )
    parser.add_argument("source_root")
    parser.add_argument("--output-root", default=str(DEFAULT_OUTPUT_ROOT))
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument(
        "--batch-size",
        type=int,
        default=5,
        help="Number of isolated patient cases per API request.",
    )
    parser.add_argument("--patient-id", action="append", default=None)
    parser.add_argument(
        "--failed-from",
        default=None,
        help="Only process patient IDs marked failed in a validation JSON report.",
    )
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--max-tokens", type=int, default=8192)
    parser.add_argument("--max-input-chars", type=int, default=40000)
    parser.add_argument("--local", action="store_true")
    args = parser.parse_args()

    source_root = Path(args.source_root)
    output_root = Path(args.output_root)
    tasks = discover(source_root)
    wanted = set(args.patient_id or [])
    if args.failed_from:
        wanted.update(failed_patient_ids(args.failed_from))
    if wanted:
        tasks = [item for item in tasks if item[1].name.split("_")[0] in wanted]
    if args.limit is not None:
        tasks = tasks[: max(0, args.limit)]

    if args.local:
        config = {
            "model": "local-deterministic",
            "max_tokens": args.max_tokens,
            "max_input_chars": args.max_input_chars,
        }
        client = None
    else:
        config = post.load_config()
        if args.model:
            config["model"] = args.model
        config["max_tokens"] = args.max_tokens
        config["max_input_chars"] = args.max_input_chars
        if OpenAI is None:
            raise SystemExit("非本地模式需要安装 openai SDK")
        client = OpenAI(base_url=config["base_url"], api_key=config["api_key"])

    print(
        f"source={source_root} output={output_root} tasks={len(tasks)} "
        f"workers={args.workers} batch_size={args.batch_size} model={config['model']}",
        flush=True,
    )
    results = []
    counts = {
        "updated": 0,
        "failed": 0,
        "model": 0,
        "batch_model": 0,
        "single_model": 0,
        "local_fallback": 0,
        "local": 0,
        "passthrough_no_daily": 0,
    }
    records = []
    for index, (group, source_path) in enumerate(tasks, 1):
        records.append(
            {
                "case_id": f"CASE{index:06d}",
                "group": group,
                "patient_id": source_path.name.split("_")[0],
                "file": source_path.name,
                "source_path": source_path,
                "word_path": output_root / WORD_DIR_NAME / group / source_path.name,
                "markdown_path": (
                    output_root
                    / MARKDOWN_DIR_NAME
                    / group
                    / source_path.with_suffix(".md").name
                ),
            }
        )
    batch_size = max(1, int(args.batch_size or 1))
    if args.local:
        executor_class = ProcessPoolExecutor
        work_items = records
    else:
        executor_class = ThreadPoolExecutor
        work_items = [
            records[index:index + batch_size]
            for index in range(0, len(records), batch_size)
        ]
    with executor_class(max_workers=max(1, args.workers)) as executor:
        if args.local:
            futures = {
                executor.submit(repair_local_record, record, config): record
                for record in work_items
            }
        else:
            futures = {
                executor.submit(
                    repair_group,
                    batch,
                    client,
                    config,
                    False,
                ): batch
                for batch in work_items
            }
        for future in as_completed(futures):
            value = future.result()
            rows = [value] if args.local else value
            for row in rows:
                row["word_path"] = str(row["word_path"])
                row["markdown_path"] = str(row["markdown_path"])
                row.pop("source_path", None)
                row.pop("digest", None)
                row.pop("compact_digest", None)
                row.pop("dates", None)
                row.pop("case_id", None)
                row["error"] = row.get("error", "")
                results.append(row)
                counts[row["status"]] += 1
                method = row.get("method")
                if method in counts:
                    counts[method] += 1
                if method in {"model", "batch_model", "single_model"}:
                    counts["model"] += 1
                if row["status"] == "failed":
                    print(f"failed {row['file']}: {row['error']}", flush=True)
            done = len(results)
            if done // 20 != (done - len(rows)) // 20 or done == len(tasks):
                print(
                    f"progress {done}/{len(tasks)} updated={counts['updated']} "
                    f"failed={counts['failed']} model={counts['model']} "
                    f"fallback={counts['local_fallback']}",
                    flush=True,
                )

    results.sort(key=lambda row: (row["group"], row["file"]))
    output_root.mkdir(parents=True, exist_ok=True)
    csv_path, json_path, summary = _write_reports(output_root, results)
    print(
        f"done summary={json.dumps(summary, ensure_ascii=False)} "
        f"csv={csv_path} json={json_path}",
        flush=True,
    )


if __name__ == "__main__":
    main()

"""Validate repaired DOCX/Markdown archive pairs without modifying them."""

import argparse
import csv
import json
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

from docx import Document

import build_post_transfer_summaries as post
import repair_post_transfer_archives as repair


def _paragraph_texts_outside_post_section(doc):
    paragraphs = doc.paragraphs
    start = next(
        (index for index, paragraph in enumerate(paragraphs)
         if paragraph.text.strip() == post.POST_TRANSFER_LABEL),
        None,
    )
    if start is None:
        return None, None
    end = len(paragraphs)
    for index in range(start + 1, len(paragraphs)):
        style_name = (paragraphs[index].style.name or "").casefold()
        if style_name.startswith("heading"):
            end = index
            break
    prefix = [paragraph.text for paragraph in paragraphs[: start + 1]]
    suffix = [paragraph.text for paragraph in paragraphs[end:]]
    return prefix, suffix


def validate_one(source_path, word_path, markdown_path):
    errors = []
    try:
        source_doc = Document(str(source_path))
    except Exception as exc:
        return [f"源Word无法读取：{exc}"], 0
    try:
        repaired_doc = Document(str(word_path))
    except Exception as exc:
        return [f"修复版Word无法读取：{exc}"], 0

    source_digest = post.build_digest_from_document(source_doc)
    expected_dates = [date for date, _ in post.daily_digest_blocks(source_digest)]
    source_daily_lines = post.build_local_daily_lines(source_digest)
    repaired_lines = post._section_lines_after_heading(
        repaired_doc,
        post.POST_TRANSFER_LABEL,
    )
    daily_lines = [line for line in repaired_lines if post.DATE_LINE_RE.match(line)]
    trend_lines = [line for line in repaired_lines if line.startswith(post.TREND_LABEL)]
    if len(trend_lines) != 1:
        errors.append(f"病情发展趋势数量错误：{len(trend_lines)}")
    if repaired_lines and trend_lines and repaired_lines[-1] != trend_lines[0]:
        errors.append("病情发展趋势不在转入后病情末尾")
    try:
        post.validate_repaired_section(
            daily_lines,
            trend_lines[0] if len(trend_lines) == 1 else "",
            expected_dates,
        )
    except Exception as exc:
        errors.append(str(exc))

    expected_death_dates = {
        line[:10]
        for line in source_daily_lines
        if post._has_confirmed_death(line[11:])
    }
    repaired_death_dates = {
        line[:10]
        for line in daily_lines
        if post._has_confirmed_death(line[11:])
    }
    if repaired_death_dates != expected_death_dates:
        errors.append(
            "死亡转归与源记录的明确证据不一致："
            f"源={','.join(sorted(expected_death_dates)) or '无'}，"
            f"修复版={','.join(sorted(repaired_death_dates)) or '无'}"
        )

    source_prefix, source_suffix = _paragraph_texts_outside_post_section(source_doc)
    repaired_prefix, repaired_suffix = _paragraph_texts_outside_post_section(repaired_doc)
    if source_prefix != repaired_prefix:
        errors.append("转入后病情之前的段落发生变化")
    if source_suffix != repaired_suffix:
        errors.append("转入后病情之后的段落发生变化")

    if not markdown_path.exists():
        errors.append("缺少Markdown")
    else:
        try:
            markdown = markdown_path.read_text(encoding="utf-8")
            if "转入后病情" not in markdown:
                errors.append("Markdown缺少转入后病情标题")
            if daily_lines and daily_lines[0] not in markdown:
                errors.append("Markdown缺少首日摘要")
            if trend_lines and trend_lines[0] not in markdown:
                errors.append("Markdown缺少病情发展趋势")
        except Exception as exc:
            errors.append(f"Markdown无法读取：{exc}")
    return errors, len(daily_lines)


def main():
    parser = argparse.ArgumentParser(description="Validate repaired archive DOCX/Markdown pairs.")
    parser.add_argument("source_root")
    parser.add_argument("repaired_root")
    parser.add_argument("--workers", type=int, default=16)
    args = parser.parse_args()

    source_root = Path(args.source_root)
    repaired_root = Path(args.repaired_root)
    tasks = repair.discover(source_root)
    rows = []
    with ProcessPoolExecutor(max_workers=max(1, args.workers)) as executor:
        futures = {}
        for group, source_path in tasks:
            word_path = repaired_root / repair.WORD_DIR_NAME / group / source_path.name
            markdown_path = (
                repaired_root
                / repair.MARKDOWN_DIR_NAME
                / group
                / source_path.with_suffix(".md").name
            )
            futures[
                executor.submit(validate_one, source_path, word_path, markdown_path)
            ] = (group, source_path, word_path, markdown_path)
        for future in as_completed(futures):
            group, source_path, word_path, markdown_path = futures[future]
            errors, days = future.result()
            rows.append(
                {
                    "group": group,
                    "file": source_path.name,
                    "status": "passed" if not errors else "failed",
                    "days": days,
                    "errors": " | ".join(errors),
                    "word_path": str(word_path),
                    "markdown_path": str(markdown_path),
                }
            )
            done = len(rows)
            if done % 100 == 0 or done == len(tasks):
                failed = sum(row["status"] == "failed" for row in rows)
                print(f"progress {done}/{len(tasks)} failed={failed}", flush=True)

    rows.sort(key=lambda row: (row["group"], row["file"]))
    summary = {
        "total": len(rows),
        "passed": sum(row["status"] == "passed" for row in rows),
        "failed": sum(row["status"] == "failed" for row in rows),
        "days": sum(row["days"] for row in rows),
    }
    csv_path = repaired_root / "validation_report.csv"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=rows[0].keys() if rows else ["status"])
        writer.writeheader()
        writer.writerows(rows)
    json_path = repaired_root / "validation_report.json"
    json_path.write_text(
        json.dumps({"summary": summary, "results": rows}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps(summary, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()

import argparse
import csv
import json
import re
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

from docx import Document

import build_post_transfer_summaries as post


DAILY_HEADING_RE = re.compile(
    r"^3\.\d+\s+(\d{4}-\d{2}-\d{2})\s+每日档案$"
)
DATE_RANGE_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}至\d{4}-\d{2}-\d{2}[：:]"
)


def _style_level(paragraph):
    style_id = (paragraph.style.style_id or "").casefold().replace(" ", "")
    style_name = (paragraph.style.name or "").casefold().replace(" ", "")
    if style_id in {"heading1", "1"} or style_name == "heading1":
        return 1
    if style_id in {"heading2", "2"} or style_name == "heading2":
        return 2
    return None


def _section_paragraphs(doc, heading_text):
    paragraphs = doc.paragraphs
    start = next(
        (index for index, paragraph in enumerate(paragraphs)
         if paragraph.text.strip() == heading_text),
        None,
    )
    if start is None:
        return None
    result = []
    for paragraph in paragraphs[start + 1:]:
        if _style_level(paragraph) in {1, 2}:
            break
        if paragraph.text.strip():
            result.append(paragraph.text.strip())
    return result


def validate_one(category, path):
    errors = []
    try:
        doc = Document(str(path))
    except Exception as exc:
        return [f"DOCX无法打开：{exc}"]

    heading2 = [
        paragraph.text.strip() for paragraph in doc.paragraphs
        if _style_level(paragraph) == 2
    ]
    expected_first = "转入前病情及转入原因" if category == "带入科前记录" else "转入原因"
    if expected_first not in heading2:
        errors.append(f"缺少分类对应标题：{expected_first}")
    if category == "不带入科前记录" and "转入前病情及转入原因" in heading2:
        errors.append("无入科前资料病例误设“转入前病情及转入原因”")

    source_dates = []
    for paragraph in doc.paragraphs:
        if _style_level(paragraph) != 2:
            continue
        match = DAILY_HEADING_RE.match(paragraph.text.strip())
        if match:
            source_dates.append(match.group(1))
    source_dates = sorted(set(source_dates))

    post_lines = _section_paragraphs(doc, post.POST_TRANSFER_LABEL)
    if post_lines is None:
        errors.append("缺少“转入后病情”标题")
    else:
        dated = [line for line in post_lines if post.DATE_LINE_RE.match(line)]
        returned_dates = [line[:10] for line in dated]
        if returned_dates != source_dates:
            missing = sorted(set(source_dates) - set(returned_dates))
            extra = sorted(set(returned_dates) - set(source_dates))
            errors.append(
                "逐日日期不一致"
                + (f"，缺少：{','.join(missing[:8])}" if missing else "")
                + (f"，多出：{','.join(extra[:8])}" if extra else "")
            )
        if len(returned_dates) != len(set(returned_dates)):
            errors.append("转入后病情存在重复日期")
        if any(DATE_RANGE_RE.match(line) for line in post_lines):
            errors.append("转入后病情存在合并日期范围")
        trend_indexes = [
            index for index, line in enumerate(post_lines)
            if line.startswith(post.TREND_LABEL)
        ]
        if len(trend_indexes) != 1:
            errors.append(f"病情发展趋势段数量异常：{len(trend_indexes)}")
        elif trend_indexes[0] != len(post_lines) - 1:
            errors.append("病情发展趋势段不在转入后病情末尾")

    exam_lines = _section_paragraphs(
        doc, "转入科室的问诊、体检及重要检查结果"
    )
    if exam_lines is None:
        errors.append("缺少转入科室问诊/体检/重要检查标题")
    else:
        required_labels = (
            "转入/转出时问诊、查体及关键检验摘要：",
            "转出时最近记录：",
            post.EXAM_LABEL,
        )
        for label in required_labels:
            if exam_lines.count(label) != 1:
                errors.append(f"标签数量异常：{label}{exam_lines.count(label)}")
        if post.EXAM_LABEL in exam_lines:
            result_lines = exam_lines[exam_lines.index(post.EXAM_LABEL) + 1:]
            if not result_lines:
                errors.append("重要检查结果为空")
            elif not (
                all(post.EXAM_LINE_RE.match(line) for line in result_lines)
                or result_lines == [post.NO_EXAM_TEXT]
            ):
                errors.append("重要检查结果存在未按日期起行的内容")

    if post.has_order_list_numbering(doc):
        errors.append("每日医嘱/执行记录仍存在列表编号")
    return errors


def main():
    parser = argparse.ArgumentParser(
        description="Validate template-style patient archive output."
    )
    parser.add_argument("root")
    parser.add_argument("--workers", type=int, default=12)
    args = parser.parse_args()

    root = Path(args.root)
    tasks = []
    for category in ("带入科前记录", "不带入科前记录"):
        category_dir = root / category
        if category_dir.is_dir():
            tasks.extend(
                (category, path)
                for path in category_dir.glob("*.docx")
                if not path.name.startswith("~$")
            )

    rows = []
    with ProcessPoolExecutor(max_workers=max(1, args.workers)) as executor:
        futures = {
            executor.submit(validate_one, category, path): (category, path)
            for category, path in tasks
        }
        for future in as_completed(futures):
            category, path = futures[future]
            errors = future.result()
            rows.append(
                {
                    "category": category,
                    "file": path.name,
                    "status": "failed" if errors else "ok",
                    "errors": "；".join(errors),
                }
            )

    rows.sort(key=lambda row: (row["category"], row["file"]))
    failed = [row for row in rows if row["status"] == "failed"]
    counts = {
        category: sum(row["category"] == category for row in rows)
        for category in ("带入科前记录", "不带入科前记录")
    }
    temp_files = [str(path) for path in root.rglob("*.tmp")]
    summary = {
        "root": str(root),
        "total": len(rows),
        "counts": counts,
        "ok": len(rows) - len(failed),
        "failed": len(failed),
        "temporary_files": temp_files,
        "failures": failed,
    }

    json_path = root / "template_style_validation_report.json"
    csv_path = root / "template_style_validation_report.csv"
    root.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    with csv_path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(
            stream, fieldnames=("category", "file", "status", "errors")
        )
        writer.writeheader()
        writer.writerows(rows)

    print(json.dumps({key: value for key, value in summary.items() if key != "failures"}, ensure_ascii=False))
    print(f"json={json_path}")
    print(f"csv={csv_path}")
    raise SystemExit(1 if failed or temp_files else 0)


if __name__ == "__main__":
    main()

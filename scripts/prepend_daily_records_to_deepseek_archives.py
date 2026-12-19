#!/usr/bin/env python3
"""Prepend legacy daily one-line records to the QC DeepSeek chapter 5.

The existing DeepSeek post-transfer summary is kept verbatim.  Only the
date-prefixed daily records that precede the legacy ``病情发展趋势`` marker are
copied from the original archive and inserted before that summary.  The
original and QC input trees are never modified.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from docx import Document


SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import build_disease_summaries as disease  # noqa: E402
import import_patient_archives_to_db as archive_parser  # noqa: E402
import regenerate_deepseek_fifth_chapters as generator  # noqa: E402


DEFAULT_SOURCE_ROOT = generator.DEFAULT_SOURCE_ROOT
DEFAULT_ENHANCED_ROOT = Path(
    "output/patient_archives_deepseek_chapter5_qc_20260918"
)
DEFAULT_OUTPUT_ROOT = Path(
    "output/patient_archives_deepseek_chapter5_qc_with_daily_20260919"
)
DEFAULT_WORKERS = 24

TREND_MARKER_RE = re.compile(r"(?m)^\s*病情发展趋势\s*[：:]")
DATE_RECORD_RE = re.compile(r"(?m)^\s*\d{4}-\d{2}-\d{2}\s*[：:]")


def normalize_newlines(text: str) -> str:
    return str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def extract_daily_records(legacy_condition: str) -> str:
    """Return only the legacy date-prefixed daily block, excluding its trend."""

    text = normalize_newlines(legacy_condition)
    marker = TREND_MARKER_RE.search(text)
    daily = text[: marker.start()] if marker else text
    daily = daily.strip()
    if not daily:
        raise RuntimeError("legacy_daily_records_empty")
    if not DATE_RECORD_RE.search(daily):
        raise RuntimeError("legacy_daily_records_missing_date")
    return daily


def daily_records_or_empty(legacy_condition: str) -> str:
    """Allow the explicit legacy no-daily case without inventing content."""

    try:
        return extract_daily_records(legacy_condition)
    except RuntimeError as exc:
        text = normalize_newlines(legacy_condition)
        if (
            str(exc) == "legacy_daily_records_empty"
            and TREND_MARKER_RE.match(text)
            and not DATE_RECORD_RE.search(text)
        ):
            return ""
        raise


def combine_daily_and_enhanced_summary(daily: str, enhanced_summary: str) -> str:
    daily = normalize_newlines(daily)
    summary = normalize_newlines(enhanced_summary)
    if not daily:
        raise RuntimeError("daily_records_empty")
    if not summary:
        raise RuntimeError("enhanced_summary_empty")
    if TREND_MARKER_RE.match(summary):
        return f"{daily}\n{summary}"
    return f"{daily}\n病情发展趋势：{summary}"


def split_combined_condition(text: str) -> tuple[str, str]:
    normalized = normalize_newlines(text)
    marker = TREND_MARKER_RE.search(normalized)
    if marker is None:
        raise RuntimeError("combined_condition_missing_trend_marker")
    daily = normalized[: marker.start()].strip()
    summary = normalized[marker.end() :].strip()
    return daily, summary


def _section5_parts(path: Path) -> dict[str, str]:
    document = Document(str(path))
    parts = disease.extract_section5_parts(document)
    if not parts:
        raise RuntimeError("missing_section5")
    return parts


def _summary_row(path: Path, root: Path) -> dict[str, Any]:
    parsed = archive_parser.parse_patient_archive(path, root)
    if not parsed.is_valid or not parsed.summary_row:
        issues = "|".join(parsed.errors[:8]) if parsed.errors else "unknown"
        raise RuntimeError("archive_validation_failed:" + issues)
    return parsed.summary_row


def write_section5_with_daily_records(
    document: Document,
    parts: dict[str, str],
    *,
    daily: str,
    enhanced_summary: str,
) -> None:
    """Rewrite section 5 while preserving every source paragraph boundary."""

    insert_at = disease._remove_section5(document)
    if insert_at is None:
        insert_at = disease._default_section5_insert_index(document)

    new_elements = [
        disease.archive.add_heading(
            document,
            disease.SECTION5_HEADING,
            1,
        )._element
    ]
    for label in disease.SECTION5_PARTS:
        content = normalize_newlines(parts.get(label, ""))
        if label == disease.POST_TRANSFER_PART:
            content = combine_daily_and_enhanced_summary(daily, enhanced_summary)
        if not content:
            continue
        new_elements.append(
            disease.archive.add_heading(document, label, 2)._element
        )
        for line in content.splitlines():
            line = line.strip()
            if line:
                new_elements.append(
                    disease.archive.add_para(
                        document,
                        line,
                        size=9.5,
                        after=4,
                    )._element
                )

    body = document.element.body
    for element in new_elements:
        body.remove(element)
    for offset, element in enumerate(new_elements):
        body.insert(insert_at + offset, element)


def _validate_parts(
    *,
    source_path: Path,
    enhanced_path: Path,
    output_path: Path,
    source_root: Path,
    enhanced_root: Path,
    output_root: Path,
) -> dict[str, Any]:
    source_row = _summary_row(source_path, source_root)
    enhanced_row = _summary_row(enhanced_path, enhanced_root)
    output_row = _summary_row(output_path, output_root)

    legacy_condition = source_row.get("post_transfer_condition", "")
    enhanced_condition = enhanced_row.get("post_transfer_condition", "")
    output_condition = output_row.get("post_transfer_condition", "")
    expected_daily = daily_records_or_empty(legacy_condition)
    if expected_daily:
        actual_daily, actual_summary = split_combined_condition(output_condition)
        if actual_daily != expected_daily:
            raise RuntimeError("written_daily_records_mismatch")
        if actual_summary != normalize_newlines(enhanced_condition):
            raise RuntimeError("written_enhanced_summary_changed")
    elif normalize_newlines(output_condition) != normalize_newlines(
        enhanced_condition
    ):
        raise RuntimeError("written_no_daily_archive_changed")

    for field in ("transfer_before_or_reason", "transfer_exam_results"):
        if normalize_newlines(output_row.get(field, "")) != normalize_newlines(
            enhanced_row.get(field, "")
        ):
            raise RuntimeError(f"written_section5_part_changed:{field}")
    if output_path.stat().st_size <= 0:
        raise RuntimeError("written_archive_empty")

    return {
        "daily_record_count": len(DATE_RECORD_RE.findall(expected_daily)),
        "daily_chars": len(expected_daily),
        "enhanced_summary_chars": len(normalize_newlines(enhanced_condition)),
        "output_sha256": archive_parser.sha256_file(output_path),
    }


def write_combined_archive(
    task: generator.ArchiveTask,
    *,
    source_root: Path,
    enhanced_root: Path,
    output_root: Path,
) -> dict[str, Any]:
    source_path = task.source_path
    enhanced_path = enhanced_root / task.category / source_path.name
    output_path = task.output_path
    if not enhanced_path.exists():
        raise RuntimeError("enhanced_archive_missing")

    source_row = _summary_row(source_path, source_root)
    enhanced_row = _summary_row(enhanced_path, enhanced_root)
    enhanced_parts = _section5_parts(enhanced_path)
    legacy_condition = source_row.get("post_transfer_condition", "")
    enhanced_condition = enhanced_row.get("post_transfer_condition", "")
    daily = daily_records_or_empty(legacy_condition)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = output_path.with_name(f"{output_path.stem}.daily_tmp.docx")
    if temp_path.exists():
        temp_path.unlink()
    try:
        shutil.copy2(enhanced_path, temp_path)
        if daily:
            document = Document(str(temp_path))
            parts = disease.extract_section5_parts(document)
            if not parts:
                raise RuntimeError("enhanced_archive_missing_section5")
            first_label = (
                disease.MERGED_TRANSFER_PART
                if disease.MERGED_TRANSFER_PART in parts
                else disease.REASON_ONLY_PART
            )
            parts[first_label] = enhanced_row.get("transfer_before_or_reason", "")
            parts[disease.EXAM_PART] = enhanced_row.get(
                "transfer_exam_results", ""
            )
            write_section5_with_daily_records(
                document,
                parts,
                daily=daily,
                enhanced_summary=enhanced_condition,
            )
            document.save(str(temp_path))
        generator.repair_missing_section_properties(enhanced_path, temp_path)

        validation = _validate_parts(
            source_path=source_path,
            enhanced_path=enhanced_path,
            output_path=temp_path,
            source_root=source_root,
            enhanced_root=enhanced_root,
            output_root=output_root,
        )
        os.replace(temp_path, output_path)
        validation["output_sha256"] = archive_parser.sha256_file(output_path)
        return validation
    finally:
        if temp_path.exists():
            temp_path.unlink()


def process_task(
    task: generator.ArchiveTask,
    *,
    source_root: Path,
    enhanced_root: Path,
    output_root: Path,
    overwrite: bool,
) -> dict[str, Any]:
    started = time.perf_counter()
    row: dict[str, Any] = {
        "patient_ref": task.patient_ref,
        "category": task.category,
    }
    try:
        enhanced_path = enhanced_root / task.category / task.source_path.name
        if task.output_path.exists() and not overwrite:
            validation = _validate_parts(
                source_path=task.source_path,
                enhanced_path=enhanced_path,
                output_path=task.output_path,
                source_root=source_root,
                enhanced_root=enhanced_root,
                output_root=output_root,
            )
            row.update(status="already_completed", **validation)
        else:
            validation = write_combined_archive(
                task,
                source_root=source_root,
                enhanced_root=enhanced_root,
                output_root=output_root,
            )
            row.update(status="completed", **validation)
    except Exception as exc:  # noqa: BLE001 - batch manifest must record failures
        row.update(
            status="failed",
            error_type=type(exc).__name__,
            error_message=re.sub(r"\s+", " ", str(exc)).strip()[:300],
        )
    row["elapsed_seconds"] = round(time.perf_counter() - started, 3)
    row["recorded_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    return row


def _atomic_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(temp, path)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Copy legacy daily one-line records before the QC DeepSeek "
            "post-transfer summary without changing the summary body."
        )
    )
    parser.add_argument("--source-root", type=Path, default=DEFAULT_SOURCE_ROOT)
    parser.add_argument("--enhanced-root", type=Path, default=DEFAULT_ENHANCED_ROOT)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--patient-ref", action="append", default=[])
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()

    source_root = args.source_root.resolve()
    enhanced_root = args.enhanced_root.resolve()
    output_root = args.output_root.resolve()
    if not source_root.is_dir():
        raise SystemExit(f"source root does not exist: {source_root}")
    if not enhanced_root.is_dir():
        raise SystemExit(f"enhanced root does not exist: {enhanced_root}")
    if output_root in {source_root, enhanced_root}:
        raise SystemExit("output root must differ from both input roots")

    tasks = generator.discover_tasks(
        source_root,
        output_root,
        limit=args.limit,
    )
    if args.patient_ref:
        requested = set(args.patient_ref)
        tasks = [task for task in tasks if task.patient_ref in requested]
        found = {task.patient_ref for task in tasks}
        missing = requested - found
        if missing:
            raise SystemExit("unknown patient_ref: " + ",".join(sorted(missing)))
    if not tasks:
        raise SystemExit("no archives matched")

    output_root.mkdir(parents=True, exist_ok=True)
    manifest_path = output_root / "daily_prepend_manifest.jsonl"
    summary_path = output_root / "daily_prepend_summary.json"
    counts: Counter[str] = Counter()
    rows: list[dict[str, Any]] = []
    started = time.perf_counter()
    workers = max(1, args.workers)

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(
                process_task,
                task,
                source_root=source_root,
                enhanced_root=enhanced_root,
                output_root=output_root,
                overwrite=args.overwrite,
            ): task
            for task in tasks
        }
        for index, future in enumerate(as_completed(futures), 1):
            row = future.result()
            rows.append(row)
            counts[row["status"]] += 1
            if index == 1 or index % 25 == 0 or index == len(tasks):
                elapsed = max(time.perf_counter() - started, 0.001)
                print(
                    f"progress={index}/{len(tasks)} counts={dict(counts)} "
                    f"rate={index / elapsed * 60:.2f}/min",
                    flush=True,
                )

    rows.sort(key=lambda item: (item["category"], item["patient_ref"]))
    manifest_temp = manifest_path.with_suffix(manifest_path.suffix + ".tmp")
    with manifest_temp.open("w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    os.replace(manifest_temp, manifest_path)

    status = "complete" if counts.get("failed", 0) == 0 else "completed_with_failures"
    summary = {
        "status": status,
        "source_root": str(source_root),
        "enhanced_root": str(enhanced_root),
        "output_root": str(output_root),
        "total": len(tasks),
        "counts": dict(counts),
        "proxy_environment_used": False,
        "model_calls": 0,
        "elapsed_seconds": round(time.perf_counter() - started, 3),
    }
    _atomic_json(summary_path, summary)
    if counts.get("failed", 0):
        raise SystemExit(1)


if __name__ == "__main__":
    main()

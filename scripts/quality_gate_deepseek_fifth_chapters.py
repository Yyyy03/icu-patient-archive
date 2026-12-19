#!/usr/bin/env python3
"""Audit and selectively repair DeepSeek-generated fifth chapters.

The command compares each generated fifth chapter with a deterministic fact
ledger extracted from the original archive.  Existing results that pass are
copied to a new output tree.  Only missing or failed results call the model.
The original archives and the first DeepSeek output tree are never modified.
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

import compare_deepseek_five_cases as blind  # noqa: E402
import import_patient_archives_to_db as archive_parser  # noqa: E402
import regenerate_deepseek_fifth_chapters as generator  # noqa: E402


DEFAULT_SOURCE_ROOT = generator.DEFAULT_SOURCE_ROOT
DEFAULT_EXISTING_ROOT = generator.DEFAULT_OUTPUT_ROOT
DEFAULT_OUTPUT_ROOT = Path(
    "output/patient_archives_deepseek_chapter5_qc_20260918"
)


def _error_chain(exc: BaseException) -> list[dict[str, str]]:
    chain: list[dict[str, str]] = []
    current: Optional[BaseException] = exc
    while current is not None and len(chain) < 4:
        item = {"type": type(current).__name__}
        message = re.sub(r"\s+", " ", str(current)).strip()
        if message:
            item["message"] = message[:240]
        chain.append(item)
        current = current.__cause__
    return chain


def read_existing_result(
    prepared: generator.PreparedCase,
    existing_path: Path,
    existing_root: Path,
) -> dict[str, str]:
    parsed = archive_parser.parse_patient_archive(existing_path, existing_root)
    if not parsed.is_valid or not parsed.summary_row:
        issues = "|".join(parsed.errors[:8]) if parsed.errors else "unknown"
        raise RuntimeError("existing_archive_invalid:" + issues)
    result = {
        "post_transfer_condition": blind.anonymize_text(
            parsed.summary_row.get("post_transfer_condition", ""),
            (),
            prepared.anchor,
        ),
        "transfer_exam_results": blind.anonymize_text(
            parsed.summary_row.get("transfer_exam_results", ""),
            (),
            prepared.anchor,
        ),
    }
    if not all(result.values()):
        raise RuntimeError("existing_summary_empty")
    return {
        key: re.sub(r"\s+", " ", value).strip()
        for key, value in result.items()
    }


def atomic_copy_archive(
    source_path: Path,
    output_path: Path,
    original_source_path: Path,
) -> str:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = output_path.with_name(f"{output_path.stem}.qc_copy_tmp.docx")
    if temp_path.exists():
        temp_path.unlink()
    try:
        shutil.copy2(source_path, temp_path)
        generator.repair_missing_section_properties(original_source_path, temp_path)
        document = Document(str(temp_path))
        if document.element.body.sectPr is None:
            raise RuntimeError("copied_archive_missing_section_properties")
        os.replace(temp_path, output_path)
        return archive_parser.sha256_file(output_path)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def audit_task(
    task: generator.ArchiveTask,
    *,
    source_root: Path,
    existing_root: Path,
) -> dict[str, Any]:
    started = time.perf_counter()
    existing_path = existing_root / task.category / task.source_path.name
    try:
        prepared = generator.prepare_case(task, source_root)
        if not existing_path.exists():
            return {
                "patient_ref": task.patient_ref,
                "category": task.category,
                "status": "missing_existing",
                "issues": ["missing_existing_output"],
                "elapsed_seconds": round(time.perf_counter() - started, 3),
            }
        result = read_existing_result(prepared, existing_path, existing_root)
        issues = generator.validate_summary_quality(prepared, result)
        return {
            "patient_ref": task.patient_ref,
            "category": task.category,
            "status": "valid" if not issues else "needs_repair",
            "issues": issues,
            "daily_count": len(generator.build_quality_ledger(prepared)["daily_days"]),
            "elapsed_seconds": round(time.perf_counter() - started, 3),
        }
    except Exception as exc:  # noqa: BLE001 - isolate each archive
        return {
            "patient_ref": task.patient_ref,
            "category": task.category,
            "status": "failed",
            "error_chain": _error_chain(exc),
            "elapsed_seconds": round(time.perf_counter() - started, 3),
        }


def repair_task(
    task: generator.ArchiveTask,
    *,
    source_root: Path,
    existing_root: Path,
    output_root: Path,
    config: dict[str, Any],
    model: str,
    max_input_chars: int,
    timeout_seconds: float,
    max_retries: int,
    max_tokens: int,
    overwrite: bool,
    checkpoint_dir: Path,
) -> dict[str, Any]:
    started = time.perf_counter()
    existing_path = existing_root / task.category / task.source_path.name
    checkpoint_path = checkpoint_dir / f"{task.patient_ref}.json"
    try:
        prepared = generator.prepare_case(task, source_root)
        current: Optional[dict[str, str]] = None
        issues = ["missing_existing_output"]
        resume_path = task.output_path if task.output_path.exists() and not overwrite else None
        candidate_path = resume_path or (existing_path if existing_path.exists() else None)
        candidate_root = output_root if resume_path is not None else existing_root
        if candidate_path is not None:
            try:
                current = read_existing_result(prepared, candidate_path, candidate_root)
                issues = generator.validate_summary_quality(prepared, current)
            except Exception as exc:  # noqa: BLE001 - fall back to regeneration
                issues = ["existing_result_unreadable:" + type(exc).__name__]
        initial_issues = list(issues)

        if current is not None and not issues:
            if resume_path is not None:
                digest = archive_parser.sha256_file(task.output_path)
                status = "skipped_existing_valid"
            else:
                digest = atomic_copy_archive(
                    existing_path,
                    task.output_path,
                    task.source_path,
                )
                status = "copied_valid"
            model_calls = 0
        elif current is not None:
            repaired, model_calls = generator.enforce_summary_quality(
                prepared,
                current,
                config=config,
                model=model,
                timeout_seconds=timeout_seconds,
                max_retries=max_retries,
                max_tokens=max_tokens,
            )
            digest = generator.write_archive(prepared, repaired, output_root)
            status = "repaired" if model_calls else "facts_injected"
        else:
            regenerated, model_calls = generator.generate_summary(
                prepared,
                config=config,
                model=model,
                max_input_chars=max_input_chars,
                timeout_seconds=timeout_seconds,
                max_retries=max_retries,
                max_tokens=max_tokens,
                checkpoint_path=checkpoint_path,
            )
            digest = generator.write_archive(prepared, regenerated, output_root)
            status = "regenerated"

        if checkpoint_path.exists():
            checkpoint_path.unlink()
        return {
            "patient_ref": task.patient_ref,
            "category": task.category,
            "status": status,
            "initial_issues": initial_issues,
            "model_calls": model_calls,
            "output_sha256": digest,
            "elapsed_seconds": round(time.perf_counter() - started, 3),
        }
    except Exception as exc:  # noqa: BLE001 - isolate each archive
        return {
            "patient_ref": task.patient_ref,
            "category": task.category,
            "status": "failed",
            "initial_issues": issues if "issues" in locals() else [],
            "error_chain": _error_chain(exc),
            "elapsed_seconds": round(time.perf_counter() - started, 3),
        }


def _write_run_summary(
    path: Path,
    *,
    status: str,
    mode: str,
    counts: Counter[str],
    issue_counts: Counter[str],
    total: int,
    completed: int,
    model_calls: int,
    started: float,
    args: argparse.Namespace,
) -> None:
    generator._atomic_json(
        path,
        {
            "status": status,
            "mode": mode,
            "model": args.model if mode == "repair" else None,
            "proxy_environment_used": False,
            "source_root": str(args.source_root.resolve()),
            "existing_root": str(args.existing_root.resolve()),
            "output_root": str(args.output_root.resolve()),
            "total": total,
            "completed": completed,
            "counts": dict(counts),
            "issue_counts": dict(issue_counts.most_common()),
            "model_calls": model_calls,
            "elapsed_seconds": round(time.perf_counter() - started, 3),
        },
    )


def run(args: argparse.Namespace) -> int:
    source_root = args.source_root.resolve()
    existing_root = args.existing_root.resolve()
    output_root = args.output_root.resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    for category in generator.CATEGORIES:
        (output_root / category).mkdir(parents=True, exist_ok=True)
    checkpoint_dir = output_root / ".checkpoints"
    checkpoint_dir.mkdir(parents=True, exist_ok=True)

    tasks = generator.discover_tasks(
        source_root,
        output_root,
        patient_id=args.patient_id,
        limit=args.limit,
    )
    if args.patient_ref:
        requested_refs = set(args.patient_ref)
        tasks = [task for task in tasks if task.patient_ref in requested_refs]
        found_refs = {task.patient_ref for task in tasks}
        missing_refs = requested_refs.difference(found_refs)
        if missing_refs:
            raise SystemExit(
                "unknown patient_ref: " + ",".join(sorted(missing_refs))
            )
    mode = "repair" if args.repair else "audit"
    config = generator.load_config(args.config) if args.repair else None
    subset_suffix = "_subset" if args.patient_ref else ""
    manifest_path = output_root / f"quality_{mode}{subset_suffix}_manifest.jsonl"
    summary_path = output_root / f"quality_{mode}{subset_suffix}_summary.json"
    counts: Counter[str] = Counter()
    issue_counts: Counter[str] = Counter()
    model_calls = 0
    started = time.perf_counter()

    if args.repair:
        options = {
            "source_root": source_root,
            "existing_root": existing_root,
            "output_root": output_root,
            "config": config,
            "model": args.model,
            "max_input_chars": args.max_input_chars,
            "timeout_seconds": args.timeout_seconds,
            "max_retries": args.max_retries,
            "max_tokens": args.max_tokens,
            "overwrite": args.overwrite,
            "checkpoint_dir": checkpoint_dir,
        }
        worker = repair_task
    else:
        options = {"source_root": source_root, "existing_root": existing_root}
        worker = audit_task

    with manifest_path.open("w", encoding="utf-8") as manifest:
        with ThreadPoolExecutor(max_workers=args.workers) as executor:
            futures = {executor.submit(worker, task, **options): task for task in tasks}
            for completed, future in enumerate(as_completed(futures), 1):
                result = future.result()
                counts[result["status"]] += 1
                model_calls += int(result.get("model_calls", 0))
                for issue in result.get("issues", result.get("initial_issues", [])):
                    issue_counts[str(issue).split(":", 1)[0]] += 1
                result["recorded_at"] = datetime.now().astimezone().isoformat(
                    timespec="seconds"
                )
                manifest.write(json.dumps(result, ensure_ascii=False) + "\n")
                manifest.flush()
                if completed == 1 or completed % 25 == 0 or completed == len(tasks):
                    elapsed = max(time.perf_counter() - started, 0.001)
                    print(
                        f"mode={mode} progress={completed}/{len(tasks)} "
                        f"counts={dict(counts)} model_calls={model_calls} "
                        f"rate={completed / elapsed * 60:.2f}/min",
                        flush=True,
                    )
                    _write_run_summary(
                        summary_path,
                        status="running" if completed < len(tasks) else "complete",
                        mode=mode,
                        counts=counts,
                        issue_counts=issue_counts,
                        total=len(tasks),
                        completed=completed,
                        model_calls=model_calls,
                        started=started,
                        args=args,
                    )
    return 0 if counts["failed"] == 0 else 2


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=DEFAULT_SOURCE_ROOT)
    parser.add_argument("--existing-root", type=Path, default=DEFAULT_EXISTING_ROOT)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument("--config", type=Path, default=Path("config.json"))
    parser.add_argument("--model", default=generator.DEFAULT_MODEL)
    parser.add_argument("--workers", type=int, default=generator.DEFAULT_WORKERS)
    parser.add_argument("--max-input-chars", type=int, default=generator.DEFAULT_MAX_INPUT_CHARS)
    parser.add_argument("--max-tokens", type=int, default=generator.DEFAULT_MAX_TOKENS)
    parser.add_argument("--timeout-seconds", type=float, default=600.0)
    parser.add_argument("--max-retries", type=int, default=2)
    parser.add_argument("--patient-id")
    parser.add_argument("--patient-ref", action="append")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--repair", action="store_true")
    parser.add_argument("--overwrite", action="store_true")
    return parser.parse_args(argv)


if __name__ == "__main__":
    raise SystemExit(run(parse_args()))

import argparse
import csv
import json
import shutil
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from pathlib import Path

from docx import Document
from openai import OpenAI

import build_disease_summaries as summaries
import build_patient_archive as archive


WITH_PRE_DIRNAME = "带入科前记录"
WITHOUT_PRE_DIRNAME = "不带入科前记录"


def patient_id_from_path(path):
    return path.name.split("_", 1)[0]


def has_effective_pre_rows(pre_rows):
    return bool(summaries.build_pre_transfer_context(pre_rows))


def ensure_backup(source_dir, backup_dir):
    source_files = list(source_dir.glob("*.docx"))
    if backup_dir.exists():
        backup_files = list(backup_dir.glob("*.docx"))
        if len(backup_files) != len(source_files):
            raise RuntimeError(
                f"现有备份不完整：源病例{len(source_files)}份，备份{len(backup_files)}份"
            )
        return "existing", len(backup_files)
    backup_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source_dir, backup_dir, copy_function=shutil.copy2)
    return "created", len(source_files)


def is_completed_document(path, expects_pre_transfer):
    if not path.exists():
        return False
    try:
        doc = Document(str(path))
        parts = summaries.extract_section5_parts(doc)
        summaries.validate_summary_parts(
            parts,
            require_pre_transfer=expects_pre_transfer,
        )
        trend = parts.get(summaries.POST_TRANSFER_PART, "")
        first_label = (
            summaries.MERGED_TRANSFER_PART
            if expects_pre_transfer
            else summaries.REASON_ONLY_PART
        )
        first = parts.get(first_label, "")
        return (
            "转入ICU原因：" in first
            and "转入时呼吸情况：" in first
            and trend.startswith(summaries.TREND_LABEL)
            and summaries.CURRENT_STATUS_LABEL in trend
        )
    except Exception:
        return False


def write_index(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=("patient_id", "filename", "category", "status"),
        )
        writer.writeheader()
        writer.writerows(rows)


def select_source_files(source_dir, patient_ids=None, limit_per_category=None, pre_map=None):
    files = sorted(source_dir.glob("*.docx"))
    if patient_ids:
        requested = set(patient_ids)
        files = [path for path in files if patient_id_from_path(path) in requested]
    if not limit_per_category:
        return files

    selected = []
    counts = {True: 0, False: 0}
    for path in files:
        patient_id = patient_id_from_path(path)
        has_pre = has_effective_pre_rows((pre_map or {}).get(patient_id, []))
        if counts[has_pre] >= limit_per_category:
            continue
        selected.append(path)
        counts[has_pre] += 1
        if all(count >= limit_per_category for count in counts.values()):
            break
    return selected


def process_one(task):
    (
        client,
        source_path,
        destination_dir,
        config,
        pre_rows,
        post_rows,
        expects_pre_transfer,
        use_llm,
        overwrite_completed,
    ) = task
    patient_id = patient_id_from_path(source_path)
    destination_path = destination_dir / source_path.name
    destination_dir.mkdir(parents=True, exist_ok=True)

    if (
        not overwrite_completed
        and is_completed_document(destination_path, expects_pre_transfer)
    ):
        return patient_id, source_path.name, "already_completed"
    if overwrite_completed or not destination_path.exists():
        shutil.copy2(source_path, destination_path)

    if use_llm:
        _, status = summaries.process_patient(
            (
                client,
                patient_id,
                str(destination_dir),
                config,
                pre_rows,
                post_rows,
                True,
            )
        )
    else:
        _, status = summaries.process_patient_local_progress(
            (patient_id, str(destination_dir), pre_rows, post_rows)
        )
    if status == "summarized" and not is_completed_document(
        destination_path,
        expects_pre_transfer,
    ):
        status = "failed: generated document did not pass section 5 checks"
    return patient_id, source_path.name, status


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Back up patient archives, rewrite chapter 5 in progress-note style, "
            "and split outputs by availability of pre-ICU records."
        )
    )
    parser.add_argument(
        "--source-dir",
        default="output/patient_archives",
    )
    parser.add_argument(
        "--backup-dir",
        default="output/patient_archives_backup_20260907_before_progress_style_summary",
    )
    parser.add_argument(
        "--output-root",
        default="output/patient_archives_progress_style_20260907",
    )
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument(
        "--use-llm",
        action="store_true",
        help="Use the configured API instead of deterministic local trend aggregation.",
    )
    parser.add_argument(
        "--overwrite-completed",
        action="store_true",
        help="Recopy source documents and regenerate chapter 5 even when an output exists.",
    )
    parser.add_argument("--patient-id", action="append", default=[])
    parser.add_argument("--limit-per-category", type=int, default=None)
    args = parser.parse_args()

    source_dir = Path(args.source_dir).resolve()
    backup_dir = Path(args.backup_dir).resolve()
    output_root = Path(args.output_root).resolve()
    if not source_dir.is_dir():
        raise SystemExit(f"源病例目录不存在：{source_dir}")
    if backup_dir == source_dir or output_root == source_dir:
        raise SystemExit("备份目录和输出目录不得与源病例目录相同")

    backup_status, backup_count = ensure_backup(source_dir, backup_dir)
    print(
        f"backup {backup_status}: {backup_dir} docx={backup_count}",
        flush=True,
    )

    config = summaries.load_config() if args.use_llm else {}
    pre_map = archive.load_all_rows(archive.PRE_FILE)
    post_map = archive.load_all_rows(archive.POST_FILE)
    source_files = select_source_files(
        source_dir,
        patient_ids=args.patient_id,
        limit_per_category=args.limit_per_category,
        pre_map=pre_map,
    )
    if not source_files:
        raise SystemExit("没有匹配的病例文档")

    with_pre_dir = output_root / WITH_PRE_DIRNAME
    without_pre_dir = output_root / WITHOUT_PRE_DIRNAME
    output_root.mkdir(parents=True, exist_ok=True)
    client = (
        OpenAI(base_url=config["base_url"], api_key=config["api_key"])
        if args.use_llm
        else None
    )

    tasks = []
    categories = {}
    for source_path in source_files:
        patient_id = patient_id_from_path(source_path)
        pre_rows = pre_map.get(patient_id, [])
        has_pre = has_effective_pre_rows(pre_rows)
        destination_dir = with_pre_dir if has_pre else without_pre_dir
        categories[patient_id] = WITH_PRE_DIRNAME if has_pre else WITHOUT_PRE_DIRNAME
        tasks.append(
            (
                client,
                source_path,
                destination_dir,
                config,
                pre_rows,
                post_map.get(patient_id, []),
                has_pre,
                args.use_llm,
                args.overwrite_completed,
            )
        )

    results = []
    completed = skipped = failed = 0
    workers = max(1, args.workers)
    executor_class = ThreadPoolExecutor if args.use_llm else ProcessPoolExecutor
    with executor_class(max_workers=workers) as executor:
        futures = {executor.submit(process_one, task): task[1] for task in tasks}
        for future in as_completed(futures):
            source_path = futures[future]
            try:
                patient_id, filename, status = future.result()
            except Exception as exc:
                patient_id = patient_id_from_path(source_path)
                filename = source_path.name
                status = f"failed: {exc}"
            if status == "summarized":
                completed += 1
            elif status == "already_completed":
                skipped += 1
            else:
                failed += 1
                print(f"failed: {patient_id} {status}", flush=True)
            results.append(
                {
                    "patient_id": patient_id,
                    "filename": filename,
                    "category": categories[patient_id],
                    "status": status,
                }
            )
            total = completed + skipped + failed
            if total % 20 == 0 or total == len(tasks):
                print(
                    f"progress {total}/{len(tasks)} summarized={completed} "
                    f"skipped={skipped} failed={failed}",
                    flush=True,
                )

    results.sort(key=lambda row: row["patient_id"])
    with_pre_rows = [row for row in results if row["category"] == WITH_PRE_DIRNAME]
    without_pre_rows = [
        row for row in results if row["category"] == WITHOUT_PRE_DIRNAME
    ]
    write_index(output_root / "带入科前记录索引.csv", with_pre_rows)
    write_index(output_root / "不带入科前记录索引.csv", without_pre_rows)
    report = {
        "source_dir": str(source_dir),
        "backup_dir": str(backup_dir),
        "backup_status": backup_status,
        "output_root": str(output_root),
        "total": len(results),
        "summarized": completed,
        "already_completed": skipped,
        "failed": failed,
        "with_pre": len(with_pre_rows),
        "without_pre": len(without_pre_rows),
        "results": results,
    }
    report_path = output_root / "progress_style_summary_report.json"
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(
        f"done total={len(results)} summarized={completed} skipped={skipped} "
        f"failed={failed} report={report_path}",
        flush=True,
    )
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()

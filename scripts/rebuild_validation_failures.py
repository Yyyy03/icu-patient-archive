import argparse
import csv
import json
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import build_patient_archive as archive


def update_batch_index(output_dir, results):
    index_path = output_dir / "patient_archive_index.csv"
    if not index_path.exists():
        return

    with index_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        fieldnames = reader.fieldnames or []
        rows = list(reader)

    changed = False
    for row in rows:
        result = results.get(row.get("patient_id", ""))
        if result is None:
            continue
        out_path, status = result
        row["docx_path"] = out_path if status == "created" else ""
        row["status"] = status
        changed = True

    if not changed:
        return

    temp_path = index_path.with_suffix(".csv.tmp")
    with temp_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    temp_path.replace(index_path)


def main():
    parser = argparse.ArgumentParser(
        description="Rebuild patients listed in a batch validation report."
    )
    parser.add_argument("output_dir")
    parser.add_argument("--report", default=None)
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()

    output_dir = Path(args.output_dir)
    report_path = (
        Path(args.report)
        if args.report
        else output_dir / "batch_validation_report.json"
    )
    report = json.loads(report_path.read_text(encoding="utf-8"))
    patient_ids = sorted(report.get("issues", {}))
    if not patient_ids:
        print("No validation failures to rebuild.")
        return

    pre_map = archive.load_all_rows(archive.PRE_FILE)
    post_map = archive.load_all_rows(archive.POST_FILE)
    tasks = [
        (
            sequence,
            patient_id,
            pre_map.get(patient_id, []),
            post_map.get(patient_id, []),
            str(output_dir),
        )
        for sequence, patient_id in enumerate(patient_ids, 1)
    ]

    failed = []
    results = {}
    with ProcessPoolExecutor(max_workers=max(1, args.workers)) as executor:
        futures = {
            executor.submit(archive._build_patient_archive_task, task): task[1]
            for task in tasks
        }
        completed = 0
        for future in as_completed(futures):
            patient_id = futures[future]
            sequence, out_path, status = future.result()
            completed += 1
            results[patient_id] = (out_path, status)
            if status != "created":
                failed.append((patient_id, status))
            print(
                f"rebuild {completed}/{len(tasks)} patient_id={patient_id} "
                f"status={status} path={out_path}",
                flush=True,
            )
    update_batch_index(output_dir, results)
    if failed:
        raise SystemExit(f"Rebuild failures: {failed}")


if __name__ == "__main__":
    main()

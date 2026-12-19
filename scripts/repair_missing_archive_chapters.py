import argparse
import json
import os
import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from docx import Document

import build_disease_summaries as summaries
import build_patient_archive as archive


W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
T_TAG = f"{{{W_NS}}}t"
P_TAG = f"{{{W_NS}}}p"


def has_base_chapters(path):
    try:
        with ZipFile(path) as package:
            root = ET.fromstring(package.read("word/document.xml"))
    except Exception:
        return False
    paragraphs = [
        "".join(node.text or "" for node in paragraph.iter(T_TAG)).strip()
        for paragraph in root.iter(P_TAG)
    ]
    return (
        "3. 建档后按天展示" in paragraphs
        and "4. 追溯索引" in paragraphs
    )


def has_section5_after_base_chapters(path):
    try:
        doc = Document(str(path))
    except Exception:
        return False
    headings = {
        paragraph.text.strip(): index
        for index, paragraph in enumerate(doc.paragraphs)
        if paragraph.text.strip() in {
            "3. 建档后按天展示",
            "4. 追溯索引",
            summaries.SECTION5_HEADING,
        }
    }
    required = (
        "3. 建档后按天展示",
        "4. 追溯索引",
        summaries.SECTION5_HEADING,
    )
    if any(label not in headings for label in required):
        return False
    return headings[required[0]] < headings[required[1]] < headings[required[2]]


def patient_id_from_name(path):
    return path.name.split("_", 1)[0]


def repair_one(task):
    path, patient_id, pre_rows, post_rows, temp_root, reorder_only = task
    patient_temp = Path(tempfile.mkdtemp(prefix=f"{patient_id}_", dir=temp_root))
    try:
        current_doc = Document(str(path))
        section5_parts = summaries.extract_section5_parts(current_doc)
        missing = [
            label
            for label in summaries.SECTION5_REQUIRED_PARTS
            if not section5_parts.get(label)
        ]
        if missing:
            return patient_id, "missing_section5_parts: " + "、".join(missing)

        if reorder_only:
            rebuilt_doc = current_doc
            status = "reordered"
        else:
            rebuilt_path, _ = archive.build_document_from_rows(
                patient_id,
                pre_rows,
                post_rows,
                patient_temp,
            )
            rebuilt_doc = Document(str(rebuilt_path))
            status = "repaired"
        summaries.write_section5(
            rebuilt_doc,
            section5_parts,
            force_default_position=True,
        )
        final_temp = patient_temp / f"{patient_id}_repaired.docx"
        rebuilt_doc.save(str(final_temp))
        os.replace(final_temp, path)
        return patient_id, status
    except Exception as exc:
        return patient_id, f"failed: {exc}"
    finally:
        shutil.rmtree(patient_temp, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser(
        description="Rebuild DOCX files whose chapters 3/4 were removed, preserving section 5."
    )
    parser.add_argument("output_dir")
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()

    output_dir = Path(args.output_dir)
    candidates = []
    for path in sorted(output_dir.glob("*.docx")):
        has_base = has_base_chapters(path)
        if not has_base or not has_section5_after_base_chapters(path):
            candidates.append((path, has_base))
    pre_map = archive.load_all_rows(archive.PRE_FILE)
    post_map = archive.load_all_rows(archive.POST_FILE)

    temp_root = Path(
        tempfile.mkdtemp(prefix="chapter_rebuild_", dir=output_dir.parent)
    )
    tasks = [
        (
            path,
            patient_id_from_name(path),
            pre_map.get(patient_id_from_name(path), []),
            post_map.get(patient_id_from_name(path), []),
            temp_root,
            has_base,
        )
        for path, has_base in candidates
    ]
    repaired = 0
    failed = 0
    results = []
    try:
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as executor:
            futures = {
                executor.submit(repair_one, task): task[1]
                for task in tasks
            }
            for future in as_completed(futures):
                patient_id = futures[future]
                _, status = future.result()
                results.append({"patient_id": patient_id, "status": status})
                if status in {"repaired", "reordered"}:
                    repaired += 1
                else:
                    failed += 1
                    print(f"  failed: {patient_id} {status}")
                total = repaired + failed
                if total % 25 == 0 or total == len(tasks):
                    print(
                        f"progress {total}/{len(tasks)} repaired={repaired} failed={failed}",
                        flush=True,
                    )
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)

    report_path = output_dir / "chapter_repair_report.json"
    report_path.write_text(
        json.dumps(
            {
                "total": len(tasks),
                "repaired": repaired,
                "failed": failed,
                "results": sorted(results, key=lambda row: row["patient_id"]),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(
        f"Done. total={len(tasks)} repaired={repaired} failed={failed} "
        f"report={report_path}"
    )
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()

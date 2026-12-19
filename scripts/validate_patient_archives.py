import argparse
import csv
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from zipfile import BadZipFile, ZipFile


W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
P_TAG = f"{{{W_NS}}}p"
T_TAG = f"{{{W_NS}}}t"
TBL_TAG = f"{{{W_NS}}}tbl"

DAILY_HEADING_RE = re.compile(r"\d+\.\d+\s+(\d{4}-\d{2}-\d{2})\s+每日档案")
LAB_TITLE_RE = re.compile(r"\d+\.\s+(\d{4}-\d{2}-\d{2})\s+\d{2}:\d{2}:\d{2}\s+\|")
DATED_ORDER_RE = re.compile(
    r"(\d{2}-\d{2})\s+\d{2}:\d{2}"
    r"(?:-\d{2}-\d{2}\s+\d{2}:\d{2})?｜"
)
FORBIDDEN_TEXT = (
    "知情同意书-",
    "doctor_advice",
    "inspection_visit",
    "operation_record",
)
ENCODED_BINARY_PREFIXES = (
    "jvber",
    "%pdf-",
    "uesdb",
    "ivbor",
    "/9j/",
    "r0lgod",
    "data:application/pdf;base64",
)


def paragraph_texts(root):
    for paragraph in root.iter(P_TAG):
        yield "".join(node.text or "" for node in paragraph.iter(T_TAG)).strip()


def resolve_docx_path(value, workspace):
    path = Path(value)
    if not path.is_absolute():
        path = workspace / path
    return path


def validate_docx(path, expected_days):
    issues = []
    try:
        with ZipFile(path) as package:
            corrupt_member = package.testzip()
            if corrupt_member:
                return [f"ZIP CRC failure: {corrupt_member}"]
            if "word/document.xml" not in package.namelist():
                return ["missing word/document.xml"]
            document_xml = package.read("word/document.xml")
    except (BadZipFile, OSError) as exc:
        return [f"cannot open DOCX: {exc}"]

    try:
        root = ET.fromstring(document_xml)
    except ET.ParseError as exc:
        return [f"invalid document.xml: {exc}"]

    texts = list(paragraph_texts(root))
    full_text = "\n".join(texts)
    lower_text = full_text.lower()
    for forbidden in FORBIDDEN_TEXT:
        if forbidden in full_text:
            issues.append(f"forbidden raw text present: {forbidden}")
    for text in texts:
        compact = re.sub(r"\s+", "", text).lower()
        long_base64 = re.search(r"[a-z0-9+/=]{160,}", compact)
        if any(prefix in compact[:100] for prefix in ENCODED_BINARY_PREFIXES) or (
            long_base64 and len(long_base64.group(0)) >= len(compact) * 0.7
        ):
            issues.append("encoded binary payload present")
            break
    if ":null" in lower_text or "：null" in lower_text:
        issues.append("embedded null present")

    daily_count = 0
    daily_dates = []
    seen_daily_dates = set()
    current_date = ""
    in_daily_section = False
    round_problem_seen = set()
    for text in texts:
        heading_match = DAILY_HEADING_RE.search(text)
        if heading_match:
            daily_count += 1
            current_date = heading_match.group(1)
            daily_dates.append(current_date)
            if current_date in seen_daily_dates:
                issues.append(f"duplicate daily section date: {current_date}")
            seen_daily_dates.add(current_date)
            in_daily_section = True
            round_problem_seen = set()
            continue
        if text.startswith("4. 追溯"):
            in_daily_section = False
            current_date = ""
            continue
        if not in_daily_section or not current_date:
            continue

        lab_match = LAB_TITLE_RE.match(text)
        if lab_match and lab_match.group(1) != current_date:
            issues.append(
                f"lab date mismatch: section={current_date}, record={lab_match.group(1)}"
            )

        order_match = DATED_ORDER_RE.match(text)
        if order_match and order_match.group(1) != current_date[5:]:
            issues.append(
                f"timed order date mismatch: section={current_date}, record={order_match.group(1)}"
            )

        if text.startswith("重点问题："):
            if text in round_problem_seen:
                issues.append(f"duplicate rounds summary in {current_date}")
            round_problem_seen.add(text)

    if daily_count != expected_days:
        issues.append(
            f"daily section count mismatch: expected={expected_days}, actual={daily_count}"
        )
    if not any(element.tag == TBL_TAG for element in root.iter()):
        issues.append("document contains no tables")
    return issues


def main():
    parser = argparse.ArgumentParser(description="Validate generated patient DOCX archives.")
    parser.add_argument("output_dir")
    parser.add_argument("--report", default=None)
    args = parser.parse_args()

    workspace = Path.cwd()
    output_dir = Path(args.output_dir)
    if not output_dir.is_absolute():
        output_dir = workspace / output_dir
    index_path = output_dir / "patient_archive_index.csv"
    report_path = (
        Path(args.report)
        if args.report
        else output_dir / "batch_validation_report.json"
    )
    if not report_path.is_absolute():
        report_path = workspace / report_path

    with index_path.open("r", encoding="utf-8-sig", newline="") as f:
        index_rows = list(csv.DictReader(f))

    issues_by_patient = {}
    seen_patient_ids = set()
    indexed_paths = set()
    for sequence, row in enumerate(index_rows, 1):
        patient_id = row["patient_id"]
        if patient_id in seen_patient_ids:
            issues_by_patient.setdefault(patient_id, []).append(
                "duplicate patient_id in index"
            )
        seen_patient_ids.add(patient_id)
        if row["status"] not in ("created", "skipped_existing"):
            issues_by_patient.setdefault(patient_id, []).append(
                f"non-terminal status: {row['status']}"
            )
        docx_value = (row.get("docx_path") or "").strip()
        if not docx_value:
            issues_by_patient.setdefault(patient_id, []).append(
                "DOCX path missing from index"
            )
            continue
        docx_path = resolve_docx_path(docx_value, workspace)
        indexed_paths.add(docx_path.resolve())
        if not docx_path.exists():
            issues_by_patient.setdefault(patient_id, []).append("DOCX missing")
            continue
        expected_days = int(row.get("daily_days") or row.get("post_rows") or 0)
        docx_issues = validate_docx(docx_path, expected_days)
        if docx_issues:
            issues_by_patient.setdefault(patient_id, []).extend(docx_issues)
        if sequence % 250 == 0 or sequence == len(index_rows):
            print(
                f"validated {sequence}/{len(index_rows)} "
                f"invalid={len(issues_by_patient)}",
                flush=True,
            )

    actual_paths = {
        path.resolve()
        for path in output_dir.glob("*.docx")
        if not path.name.startswith("~$")
    }
    unindexed = sorted(str(path) for path in actual_paths - indexed_paths)
    missing_from_dir = sorted(str(path) for path in indexed_paths - actual_paths)
    report = {
        "output_dir": str(output_dir),
        "index_path": str(index_path),
        "index_rows": len(index_rows),
        "docx_files": len(actual_paths),
        "valid": len(index_rows) - len(issues_by_patient),
        "invalid": len(issues_by_patient),
        "unindexed_files": unindexed,
        "missing_indexed_files": missing_from_dir,
        "issues": issues_by_patient,
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps({k: v for k, v in report.items() if k != "issues"}, ensure_ascii=False))
    if issues_by_patient or unindexed or missing_from_dir:
        raise SystemExit(1)


if __name__ == "__main__":
    main()

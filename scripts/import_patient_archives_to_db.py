"""Parse completed patient DOCX archives and import them into MySQL.

The initial DOCX import is deterministic: it extracts text already present in
the documents and never calls an LLM.  Use ``--dry-run`` to perform the same
parsing, validation and hashing without importing or requiring PyMySQL.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Optional, Sequence

from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

import patient_archive_db as archive_db


DEFAULT_INPUT_DIR = Path("output/patient_archives_template_style_20260909_final")
DAILY_HEADING_RE = re.compile(
    r"^\s*3\.\S+\s+(\d{4}-\d{2}-\d{2})\s+每日档案\s*$"
)
TRACE_INDEX_RE = re.compile(
    r"^\s*(\d{4}-\d{2}-\d{2})\s*[｜|]\s*原始\s*(\d+)\s*行\s*"
    r"[｜|]\s*info_id\s*[:：]\s*(.*?)\s*$",
    re.IGNORECASE,
)
PATIENT_ID_RE = re.compile(r"^[^\s]{1,128}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

P_TAG = qn("w:p")
TBL_TAG = qn("w:tbl")
PPR_TAG = qn("w:pPr")
PSTYLE_TAG = qn("w:pStyle")
VAL_ATTR = qn("w:val")

DAILY_SECTION_FIELDS = {
    "医嘱/执行记录": "orders_execution",
    "查房记录": "rounds_record",
    "病程记录": "progress_record",
    "检验异常摘要": "abnormal_labs_summary",
    "监测数据": "monitoring_data",
}
DAILY_REQUIRED_HEADINGS = tuple(DAILY_SECTION_FIELDS)
SECTION5_HEADING = "5. 病情发展摘要"
FIRST_SECTION_TYPES = (
    "转入前病情及转入原因",
    "转入原因",
    "转入前病情",  # accepted for archives created by the earlier template
)
POST_TRANSFER_HEADING = "转入后病情"
EXAM_HEADING = "转入科室的问诊、体检及重要检查结果"
SECTION5_PARTS = (*FIRST_SECTION_TYPES, POST_TRANSFER_HEADING, EXAM_HEADING)


@dataclass
class ParsedArchive:
    path: Path
    source_docx: str
    source_sha256: str
    patient_id: str = ""
    daily_rows: list[dict[str, Any]] = field(default_factory=list)
    summary_row: Optional[dict[str, Any]] = None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def is_valid(self) -> bool:
        return not self.errors


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _normalize_newlines(value: Any) -> str:
    return str(value or "").replace("\r\n", "\n").replace("\r", "\n")


def _trim_text(value: Any) -> str:
    """Trim only outer whitespace; do not fold or remove internal newlines."""

    return _normalize_newlines(value).strip(" \t\n")


def _paragraph_style_id(element) -> str:
    p_pr = element.find(PPR_TAG)
    if p_pr is None:
        return ""
    p_style = p_pr.find(PSTYLE_TAG)
    if p_style is None:
        return ""
    return str(p_style.get(VAL_ATTR, "") or "")


def _heading_level(element, document) -> int:
    if element.tag != P_TAG:
        return 0
    raw_style = _paragraph_style_id(element)
    if not raw_style:
        return 0
    style = re.sub(r"[^a-z0-9]", "", raw_style.casefold())
    for level in (1, 2, 3):
        if style in {f"heading{level}", str(level)}:
            return level
    # These are the normal/list style IDs used by generated archives. Avoid a
    # python-docx style lookup for the many ordinary clinical paragraphs.
    if style in {"normal", "bodytext", "listnumber", "listbullet", "a", "a1"}:
        return 0
    # Some Word rewrites preserve the human style name but replace Heading 2/3
    # IDs with values such as ``21``/``31``. Resolve only unknown non-empty IDs.
    try:
        style_name = Paragraph(element, document).style.name or ""
    except (AttributeError, KeyError):
        style_name = ""
    name_match = re.fullmatch(
        r"(?:heading|标题)\s*([123])",
        style_name.strip(),
        flags=re.IGNORECASE,
    )
    if name_match:
        return int(name_match.group(1))
    return 0


def _paragraph_text(element, document) -> str:
    # python-docx retains explicit line/page breaks inside Paragraph.text.
    return _trim_text(Paragraph(element, document).text)


def _unique_row_cells(row) -> list[Any]:
    cells = []
    seen = set()
    for cell in row.cells:
        identity = id(cell._tc)
        if identity in seen:
            continue
        seen.add(identity)
        cells.append(cell)
    return cells


def _table_text(element, document) -> str:
    """Serialize a Word table as newline-delimited label/value rows."""

    lines = []
    table = Table(element, document)
    for row in table.rows:
        values = [_trim_text(cell.text) for cell in _unique_row_cells(row)]
        while values and not values[-1]:
            values.pop()
        if not values:
            continue
        if len(values) == 1:
            line = values[0]
        elif len(values) == 2:
            line = f"{values[0]}：{values[1]}" if values[0] else values[1]
        else:
            line = "\t".join(values)
        if line:
            lines.append(line)
    return "\n".join(lines)


def _append(parts: dict[str, list[str]], field_name: str, text: str) -> None:
    value = _trim_text(text)
    if value:
        parts.setdefault(field_name, []).append(value)


def _joined(parts: dict[str, list[str]], field_name: str) -> str:
    return "\n".join(parts.get(field_name, [])).strip(" \t\n")


def _patient_id_from_document(document) -> str:
    for table in document.tables:
        for row in table.rows:
            cells = _unique_row_cells(row)
            if len(cells) < 2:
                continue
            label = _trim_text(cells[0].text).casefold()
            if label == "patient_id":
                value = _trim_text(cells[1].text)
                if value:
                    return value
    return ""


def _parse_daily_sections(document) -> tuple[list[dict[str, str]], list[str]]:
    rows: list[dict[str, str]] = []
    errors: list[str] = []
    current_date = ""
    current_parts: dict[str, list[str]] = {}
    current_field = ""
    seen_headings: set[str] = set()
    overview_marker_seen = False

    def finish_current() -> None:
        nonlocal current_date, current_parts, current_field
        nonlocal seen_headings, overview_marker_seen
        if not current_date:
            return
        missing = [
            heading for heading in DAILY_REQUIRED_HEADINGS
            if heading not in seen_headings
        ]
        if not overview_marker_seen:
            missing.insert(0, "每日概览")
        if missing:
            errors.append(
                f"daily section {current_date} missing headings: "
                + "、".join(missing)
            )
        rows.append(
            {
                "archive_date": current_date,
                "daily_overview": _joined(current_parts, "daily_overview"),
                "orders_execution": _joined(current_parts, "orders_execution"),
                "rounds_record": _joined(current_parts, "rounds_record"),
                "progress_record": _joined(current_parts, "progress_record"),
                "abnormal_labs_summary": _joined(
                    current_parts, "abnormal_labs_summary"
                ),
                "monitoring_data": _joined(current_parts, "monitoring_data"),
            }
        )
        current_date = ""
        current_parts = {}
        current_field = ""
        seen_headings = set()
        overview_marker_seen = False

    for element in document.element.body:
        if element.tag == P_TAG:
            text = _paragraph_text(element, document)
            level = _heading_level(element, document)
            daily_match = DAILY_HEADING_RE.match(text)
            if daily_match:
                finish_current()
                current_date = daily_match.group(1)
                current_field = ""
                continue
            if not current_date:
                continue
            if level == 1:
                finish_current()
                continue
            if level == 2:
                # A non-matching level-two heading terminates a malformed daily
                # section instead of accidentally absorbing subsequent content.
                finish_current()
                continue
            if level == 3:
                current_field = DAILY_SECTION_FIELDS.get(text, "")
                if text in DAILY_SECTION_FIELDS:
                    seen_headings.add(text)
                continue
            if text == "每日概览":
                overview_marker_seen = True
                current_field = "daily_overview"
                continue
            if current_field:
                _append(current_parts, current_field, text)
        elif element.tag == TBL_TAG and current_date:
            table_value = _table_text(element, document)
            if current_field:
                _append(current_parts, current_field, table_value)
            elif overview_marker_seen:
                _append(current_parts, "daily_overview", table_value)

    finish_current()
    return rows, errors


def _parse_section5(document) -> tuple[Optional[dict[str, str]], list[str]]:
    errors: list[str] = []
    in_section = False
    found_section = False
    current_part = ""
    part_values: dict[str, list[str]] = {part: [] for part in SECTION5_PARTS}
    seen_parts: list[str] = []

    for element in document.element.body:
        if element.tag != P_TAG:
            if in_section and current_part and element.tag == TBL_TAG:
                _append(part_values, current_part, _table_text(element, document))
            continue
        text = _paragraph_text(element, document)
        level = _heading_level(element, document)
        if not in_section:
            if text == SECTION5_HEADING:
                in_section = True
                found_section = True
            continue
        if level == 1:
            break
        if level == 2:
            if text in SECTION5_PARTS:
                current_part = text
                seen_parts.append(text)
            else:
                current_part = ""
            continue
        if current_part:
            _append(part_values, current_part, text)

    if not found_section:
        return None, ["missing fifth chapter: 5. 病情发展摘要"]

    first_parts = [part for part in FIRST_SECTION_TYPES if part in seen_parts]
    if len(first_parts) != 1:
        errors.append(
            "fifth chapter must contain exactly one first section; found: "
            + ("、".join(first_parts) if first_parts else "none")
        )
    for required in (POST_TRANSFER_HEADING, EXAM_HEADING):
        if required not in seen_parts:
            errors.append(f"fifth chapter missing heading: {required}")

    if errors:
        return None, errors
    first_type = first_parts[0]
    result = {
        "first_section_type": first_type,
        "transfer_before_or_reason": _joined(part_values, first_type),
        "post_transfer_condition": _joined(part_values, POST_TRANSFER_HEADING),
        "transfer_exam_results": _joined(part_values, EXAM_HEADING),
    }
    for key, value in result.items():
        if key != "first_section_type" and not value:
            errors.append(f"fifth chapter section has no text: {key}")
    return (None if errors else result), errors


def _parse_trace_index(document) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for paragraph in document.paragraphs:
        match = TRACE_INDEX_RE.match(_trim_text(paragraph.text))
        if not match:
            continue
        raw_ids = match.group(3).strip()
        source_ids = [] if raw_ids in {"", "未记录"} else [
            value for value in re.split(r"[、,，;；\s]+", raw_ids) if value
        ]
        result[match.group(1)] = {
            "source_row_count": int(match.group(2)),
            "source_info_ids": source_ids,
        }
    return result


def parse_patient_archive(path: Path, source_root: Optional[Path] = None) -> ParsedArchive:
    """Parse and validate one completed patient DOCX archive."""

    path = Path(path)
    root = Path(source_root) if source_root is not None else path.parent
    try:
        source_docx = path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        source_docx = path.name

    try:
        source_hash = sha256_file(path)
    except OSError as exc:
        return ParsedArchive(
            path=path,
            source_docx=source_docx,
            source_sha256="",
            errors=[f"cannot hash DOCX: {type(exc).__name__}"],
        )

    result = ParsedArchive(
        path=path,
        source_docx=source_docx,
        source_sha256=source_hash,
    )
    try:
        document = Document(str(path))
    except Exception as exc:
        result.errors.append(f"cannot open DOCX: {type(exc).__name__}")
        return result

    result.patient_id = _patient_id_from_document(document)
    filename_patient_id = path.name.split("_", 1)[0].strip()
    if not result.patient_id:
        result.errors.append("patient_id is missing from the patient master table")
    elif not PATIENT_ID_RE.fullmatch(result.patient_id):
        result.errors.append("patient_id is empty, contains whitespace, or is too long")
    elif result.patient_id != filename_patient_id:
        result.errors.append(
            "patient_id in patient master table does not match DOCX filename prefix"
        )

    daily_rows, daily_errors = _parse_daily_sections(document)
    result.errors.extend(daily_errors)
    trace_by_date = _parse_trace_index(document)
    dates = [row["archive_date"] for row in daily_rows]
    invalid_dates = []
    for value in dates:
        try:
            date.fromisoformat(value)
        except ValueError:
            invalid_dates.append(value)
    if invalid_dates:
        result.errors.append("invalid daily archive date")
    duplicate_dates = sorted({value for value in dates if dates.count(value) > 1})
    if duplicate_dates:
        result.errors.append(
            "duplicate daily archive dates: " + ",".join(duplicate_dates)
        )
    if not daily_rows:
        result.warnings.append("document contains no daily archive sections")

    can_prepare_rows = bool(PATIENT_ID_RE.fullmatch(result.patient_id))
    for row in daily_rows:
        trace = trace_by_date.get(row["archive_date"])
        if trace is None:
            result.errors.append(
                f"daily section {row['archive_date']} missing trace-index source row"
            )
            trace = {"source_info_ids": [], "source_row_count": 0}
        row.update(
            {
                "patient_id": result.patient_id,
                **trace,
                "source_docx": source_docx,
                "source_sha256": source_hash,
                "origin": "docx",
                "model_name": "",
                "prompt_version": "",
                "generation_status": "imported",
                "generated_at": None,
            }
        )
        if can_prepare_rows:
            prepared = archive_db.prepare_daily_archive(row)
            if not SHA256_RE.fullmatch(prepared["content_sha256"]):
                result.errors.append("invalid daily content hash")
            row.update(prepared)
    result.daily_rows = daily_rows

    summary, summary_errors = _parse_section5(document)
    result.errors.extend(summary_errors)
    if summary is not None:
        summary.update(
            {
                "patient_id": result.patient_id,
                "summary_through_date": max(dates) if dates else None,
                "daily_set_sha256": (
                    archive_db.daily_set_sha256(daily_rows)
                    if can_prepare_rows else ""
                ),
                "source_docx": source_docx,
                "source_sha256": source_hash,
                "origin": "docx",
                "model_name": "",
                "prompt_version": "",
                "generation_status": "imported",
                "generated_at": None,
            }
        )
        if can_prepare_rows:
            prepared_summary = archive_db.prepare_disease_summary(summary)
            if not SHA256_RE.fullmatch(prepared_summary["content_sha256"]):
                result.errors.append("invalid disease-summary content hash")
            summary.update(prepared_summary)
        result.summary_row = summary
    return result


def discover_docx(input_path: Path) -> list[Path]:
    input_path = input_path.resolve()
    if input_path.is_file():
        candidates = [input_path] if input_path.suffix.casefold() == ".docx" else []
    elif input_path.is_dir():
        candidates = sorted(
            path for path in input_path.rglob("*.docx")
            if not path.name.startswith("~$") and not path.name.startswith(".")
        )
    else:
        raise FileNotFoundError(f"input path does not exist: {input_path}")
    return candidates


def select_docx(
    candidates: Sequence[Path],
    patient_ids: set[str],
    limit: Optional[int],
) -> list[Path]:
    """Apply exact filename-prefix filtering before the validation pass."""

    if patient_ids:
        prefixes = {path.name.split("_", 1)[0].strip() for path in candidates}
        missing = sorted(patient_ids - prefixes)
        if missing:
            raise ValueError(
                f"no DOCX found for {len(missing)} requested patient_id(s)"
            )
        selected = [
            path for path in candidates
            if path.name.split("_", 1)[0].strip() in patient_ids
        ]
    else:
        selected = list(candidates)
    return selected[:limit] if limit is not None else selected


def _patient_id_options(values: Sequence[str]) -> set[str]:
    result = set()
    for raw in values:
        for value in raw.split(","):
            value = value.strip()
            if value:
                result.add(value)
    return result


def _new_stats(
    *,
    dry_run: bool,
    upsert: bool,
    force_overwrite_generated: bool,
) -> dict[str, Any]:
    return {
        "mode": "dry-run" if dry_run else "database-import",
        "upsert": bool(upsert),
        "force_overwrite_generated": bool(force_overwrite_generated),
        "documents_discovered": 0,
        "documents_selected": 0,
        "documents_valid": 0,
        "documents_invalid": 0,
        "documents_filtered": 0,
        "daily_rows_validated": 0,
        "summary_rows_validated": 0,
        "daily_rows_committed": 0,
        "summary_rows_committed": 0,
        "warnings": 0,
        "manifest_sha256": "",
    }


def _update_manifest(digest, parsed: ParsedArchive) -> None:
    fields = [
        parsed.patient_id,
        parsed.source_docx,
        parsed.source_sha256,
        parsed.summary_row.get("content_sha256", "") if parsed.summary_row else "",
        *[row.get("content_sha256", "") for row in parsed.daily_rows],
    ]
    digest.update("\0".join(fields).encode("utf-8"))
    digest.update(b"\n")


def _safe_issue_record(parsed: ParsedArchive) -> dict[str, Any]:
    patient_value = parsed.patient_id or parsed.path.name.split("_", 1)[0]
    return {
        "patient_ref": hashlib.sha256(patient_value.encode("utf-8")).hexdigest()[:12],
        "source_docx_ref": hashlib.sha256(
            parsed.source_docx.encode("utf-8")
        ).hexdigest()[:12],
        "errors": list(parsed.errors),
        "warnings": list(parsed.warnings),
    }


def _flush_batch(
    connection,
    daily_batch: list[dict[str, Any]],
    summary_batch: list[dict[str, Any]],
    *,
    upsert: bool,
    force_overwrite_generated: bool,
) -> tuple[int, int]:
    if not daily_batch and not summary_batch:
        return 0, 0
    committed = archive_db.write_archive_batch(
        connection,
        daily_batch,
        summary_batch,
        upsert=upsert,
        force_overwrite_generated=force_overwrite_generated,
    )
    daily_batch.clear()
    summary_batch.clear()
    return committed


def _show_progress(phase: str, current: int, total: int) -> None:
    if current % 100 == 0 or current == total:
        print(f"{phase} {current}/{total}", file=sys.stderr, flush=True)


def run_import(args: argparse.Namespace) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    patient_ids = _patient_id_options(args.patient_id)
    input_path = Path(args.input_path).resolve()
    candidates = discover_docx(input_path)
    paths = select_docx(candidates, patient_ids, args.limit)
    stats = _new_stats(
        dry_run=args.dry_run,
        upsert=args.upsert,
        force_overwrite_generated=args.force_overwrite_generated,
    )
    stats["documents_discovered"] = len(candidates)
    stats["documents_selected"] = len(paths)
    stats["documents_filtered"] = len(candidates) - len(paths)
    issues: list[dict[str, Any]] = []
    manifest = hashlib.sha256()
    seen_patients: set[str] = set()
    validated: list[ParsedArchive] = []
    source_root = input_path if input_path.is_dir() else input_path.parent
    for index, path in enumerate(paths, 1):
        parsed = parse_patient_archive(path, source_root)
        stats["warnings"] += len(parsed.warnings)

        if parsed.patient_id and parsed.patient_id in seen_patients:
            parsed.errors.append("duplicate patient_id across selected DOCX files")
        elif parsed.patient_id:
            seen_patients.add(parsed.patient_id)

        if not parsed.is_valid:
            stats["documents_invalid"] += 1
            issues.append(_safe_issue_record(parsed))
        else:
            stats["documents_valid"] += 1
            if parsed.warnings:
                issues.append(_safe_issue_record(parsed))
            stats["daily_rows_validated"] += len(parsed.daily_rows)
            stats["summary_rows_validated"] += int(parsed.summary_row is not None)
            _update_manifest(manifest, parsed)
            validated.append(parsed)
        _show_progress("validated", index, len(paths))

    stats["manifest_sha256"] = manifest.hexdigest()
    # Safety boundary: never connect to or mutate MySQL until every selected
    # document has been fully parsed and passed identity/content validation.
    if args.dry_run or stats["documents_invalid"] or not paths:
        return stats, issues

    connection = archive_db.connect_database()
    daily_batch: list[dict[str, Any]] = []
    summary_batch: list[dict[str, Any]] = []
    try:
        if not args.no_create_tables:
            archive_db.create_tables(connection)
        for index, parsed in enumerate(validated, 1):
            daily_batch.extend(parsed.daily_rows)
            if parsed.summary_row is not None:
                summary_batch.append(parsed.summary_row)
            if len(summary_batch) >= args.batch_size:
                daily_count, summary_count = _flush_batch(
                    connection,
                    daily_batch,
                    summary_batch,
                    upsert=args.upsert,
                    force_overwrite_generated=args.force_overwrite_generated,
                )
                stats["daily_rows_committed"] += daily_count
                stats["summary_rows_committed"] += summary_count
            _show_progress("imported", index, len(validated))
        daily_count, summary_count = _flush_batch(
            connection,
            daily_batch,
            summary_batch,
            upsert=args.upsert,
            force_overwrite_generated=args.force_overwrite_generated,
        )
        stats["daily_rows_committed"] += daily_count
        stats["summary_rows_committed"] += summary_count
    finally:
        connection.close()
    return stats, issues


def _write_report(path: Path, stats: dict[str, Any], issues: list[dict[str, Any]]) -> None:
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "statistics": stats,
        "issues": issues,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    previous_umask = os.umask(0o077)
    try:
        path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        path.chmod(0o600)
    finally:
        os.umask(previous_umask)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Parse completed ICU patient DOCX archives and import their daily "
            "sections and fifth chapter into MySQL without using an LLM."
        )
    )
    parser.add_argument(
        "input_path",
        nargs="?",
        default=str(DEFAULT_INPUT_DIR),
        help="completed archive DOCX or directory (searched recursively)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="parse, validate and hash only; never connect to MySQL",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="maximum number of matching patient documents to process",
    )
    parser.add_argument(
        "--patient-id",
        action="append",
        default=[],
        help="patient_id to process; repeat or provide comma-separated values",
    )
    write_mode = parser.add_mutually_exclusive_group()
    write_mode.add_argument(
        "--upsert",
        dest="upsert",
        action="store_true",
        default=True,
        help=(
            "update existing imported rows while preserving rows generated "
            "by the daily job (default)"
        ),
    )
    write_mode.add_argument(
        "--no-upsert",
        dest="upsert",
        action="store_false",
        help="use plain INSERT and fail if a unique row already exists",
    )
    parser.add_argument(
        "--force-overwrite-generated",
        action="store_true",
        help=(
            "DANGER: let DOCX data replace existing daily-job/generated rows; "
            "requires UPSERT mode"
        ),
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=100,
        help="patient summaries committed per transaction (default: 100)",
    )
    parser.add_argument(
        "--no-create-tables",
        action="store_true",
        help="do not run idempotent CREATE TABLE statements before import",
    )
    parser.add_argument(
        "--report",
        default=None,
        help="optional local JSON validation/statistics report path",
    )
    parser.add_argument(
        "--print-ddl",
        action="store_true",
        help="print the two idempotent CREATE TABLE statements and exit",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    if args.batch_size < 1:
        parser.error("--batch-size must be positive")
    if args.force_overwrite_generated and not args.upsert:
        parser.error("--force-overwrite-generated requires --upsert")
    if args.print_ddl:
        print(archive_db.CREATE_DAILY_TABLE_SQL + ";\n")
        print(archive_db.CREATE_SUMMARY_TABLE_SQL + ";")
        return 0

    try:
        stats, issues = run_import(args)
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        # Do not echo connection parameters or driver messages, which may carry
        # deployment identifiers. The exception class remains useful in logs.
        print(
            f"database/import operation failed: {type(exc).__name__}",
            file=sys.stderr,
        )
        return 3

    print(json.dumps(stats, ensure_ascii=False, indent=2))
    if args.report:
        _write_report(Path(args.report).resolve(), stats, issues)
    if stats["documents_selected"] == 0:
        print("error: no matching DOCX documents found", file=sys.stderr)
        return 2
    if stats["documents_invalid"]:
        print(
            f"validation failed for {stats['documents_invalid']} document(s); "
            "see --report output for details",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

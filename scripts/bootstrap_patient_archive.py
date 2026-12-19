"""Create and import a template-style DOCX for a patient absent from the archive DB.

The daily database job uses this module only when table 1 contains no rows at
all for the patient.  It deliberately builds the same deterministic Word
artifact used by the historical batch, validates it, imports that snapshot,
and then lets the caller replace the target day and post-transfer condition
with the configured LLM output.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

import build_disease_summaries as disease
import build_patient_archive as archive
import build_post_transfer_summaries as post
import import_patient_archives_to_db as importer
import validate_template_style_archives as validator
import gpt_publication_gate as publication_gate


# New patients must join the currently published quality-controlled collection
# rather than the superseded one-time template-style import.
DEFAULT_OUTPUT_ROOT = Path(
    "output/patient_archives_deepseek_chapter5_qc_with_daily_20260919"
)
WITHOUT_PRE_CATEGORY = "不带入科前记录"


class PatientArchiveBootstrapError(RuntimeError):
    """Raised when a new patient's document cannot be built or imported."""


def _source_date(row: Mapping[str, Any]) -> str:
    value = row.get("date", "")
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()[:10]
    return str(value or "").strip()[:10]


def rows_through_date(
    rows: Sequence[Mapping[str, Any]], through_date: dt.date
) -> list[dict[str, Any]]:
    """Keep only source rows on or before the requested archive cutoff."""

    cutoff = through_date.isoformat()
    selected = [
        dict(row)
        for row in rows
        if _source_date(row) and _source_date(row) <= cutoff
    ]
    selected.sort(key=lambda row: (_source_date(row), str(row.get("info_id", ""))))
    if not selected:
        raise PatientArchiveBootstrapError(
            "no source rows are available through the requested date"
        )
    return selected


def configured_output_root() -> Path:
    raw = os.environ.get("PATIENT_ARCHIVE_DOCX_ROOT", "").strip()
    return Path(raw) if raw else DEFAULT_OUTPUT_ROOT


def _existing_documents(root: Path, patient_id: str) -> list[tuple[str, Path]]:
    matches: list[tuple[str, Path]] = []
    for category in ("带入科前记录", WITHOUT_PRE_CATEGORY):
        directory = root / category
        if not directory.is_dir():
            continue
        for path in directory.glob("*.docx"):
            if path.name.startswith("~$") or path.name.startswith("."):
                continue
            if path.name.split("_", 1)[0] == patient_id:
                matches.append((category, path))
    return matches


def _validate_document(category: str, path: Path) -> None:
    errors = validator.validate_one(category, path)
    if errors:
        raise PatientArchiveBootstrapError(
            "generated document failed template-style validation"
        )


def build_or_reuse_document(
    patient_id: str,
    source_rows: Sequence[Mapping[str, Any]],
    through_date: dt.date,
    output_root: Path | None = None,
) -> Path:
    """Return one validated final-style DOCX, creating it when absent."""

    root = (output_root or configured_output_root()).resolve()
    root.mkdir(parents=True, exist_ok=True)
    existing = _existing_documents(root, patient_id)
    if len(existing) > 1:
        raise PatientArchiveBootstrapError(
            "multiple existing documents have the same patient_id"
        )
    if existing:
        category, path = existing[0]
        _validate_document(category, path)
        return path

    rows = rows_through_date(source_rows, through_date)
    destination_dir = root / WITHOUT_PRE_CATEGORY
    destination_dir.mkdir(parents=True, exist_ok=True)
    staging_parent = Path(
        tempfile.mkdtemp(prefix=".patient-bootstrap-", dir=str(root))
    )
    try:
        base_dir = staging_parent / "base"
        staged_final_dir = staging_parent / WITHOUT_PRE_CATEGORY
        base_path, _ = archive.build_document_from_rows(
            patient_id, [], rows, output_dir=base_dir
        )
        _, summary_status = disease.process_patient_local_progress(
            (patient_id, str(base_dir), [], rows)
        )
        if summary_status != "summarized":
            raise PatientArchiveBootstrapError(
                "deterministic fifth-chapter generation failed"
            )

        staged_final = staged_final_dir / base_path.name
        final_status = post.process_one(
            None,
            {
                "model": "local-deterministic",
                "max_tokens": post.DEFAULT_MAX_TOKENS,
                "max_input_chars": post.DEFAULT_MAX_INPUT_CHARS,
            },
            base_path,
            staged_final,
            [],
            rows,
            True,
            use_local=True,
        )
        if final_status != "updated":
            raise PatientArchiveBootstrapError(
                "final template-style document generation failed"
            )
        _validate_document(WITHOUT_PRE_CATEGORY, staged_final)

        destination = destination_dir / staged_final.name
        if destination.exists():
            raise PatientArchiveBootstrapError(
                "destination document appeared during bootstrap"
            )
        os.replace(staged_final, destination)
        return destination
    finally:
        shutil.rmtree(staging_parent, ignore_errors=True)


def parse_validated_document(path: Path, output_root: Path) -> Any:
    parsed = importer.parse_patient_archive(path, output_root)
    if not parsed.is_valid or parsed.summary_row is None:
        raise PatientArchiveBootstrapError(
            "generated document failed database-import validation"
        )
    return parsed


def ensure_patient_archive(
    db: Any,
    connection: Any,
    patient_id: str,
    source_rows: Sequence[Mapping[str, Any]],
    through_date: dt.date,
    output_root: Path | None = None,
) -> tuple[Path, int]:
    """Build/import a missing patient's complete historical Word snapshot.

    The DOCX is moved into the final collection only after structural
    validation.  The database helper then commits all daily rows and the fifth
    chapter together.  A retry can safely reuse a validated document left by a
    transient database failure.
    """

    publication_gate.review_config()
    root = (output_root or configured_output_root()).resolve()
    path = build_or_reuse_document(
        patient_id, source_rows, through_date, output_root=root
    )
    parsed = parse_validated_document(path, root)
    if parsed.patient_id != patient_id:
        raise PatientArchiveBootstrapError("document patient_id mismatch")

    expected_dates = sorted(
        {
            _source_date(row)
            for row in rows_through_date(source_rows, through_date)
            if _source_date(row)
        }
    )
    actual_dates = sorted(str(row["archive_date"])[:10] for row in parsed.daily_rows)
    if actual_dates != expected_dates:
        raise PatientArchiveBootstrapError(
            "document dates do not match the available source dates"
        )

    import sync_patient_archives_db as sync
    rows = rows_through_date(source_rows, through_date)
    master = archive.extract_patient_master(rows, [], patient_id)
    identifiers = [patient_id, master.get("姓名", ""), master.get("住院号", "")]
    proposal = {"chapter5": {key: sync.deidentify_text(str(parsed.summary_row.get(key, "")), identifiers)
                              for key in publication_gate.FIELDS}}
    reviewed, receipt = publication_gate.review_and_repair(proposal,
        publication_gate.incremental_evidence(rows, parsed.daily_rows, identifiers, None, actual_dates),
        sync.patient_log_reference(patient_id),
        publication_context={"kind":"bootstrap", "target_date":through_date.isoformat(),
                             "review_scope":publication_gate.INCREMENTAL_SCOPE,
                             "review_dates":actual_dates,
                             "bootstrap_document_sha256":hashlib.sha256(path.read_bytes()).hexdigest(),
                             "source_rows_sha256":sync.source_rows_sha256(rows),
                             "previous_summary_hash":"", "previous_daily_set_sha256":db.daily_set_sha256([])})
    approved_daily = []
    for row in parsed.daily_rows:
        item = dict(row)
        day = str(item["archive_date"])[:10]
        # Initial daily blocks are inputs to chapter-five review, not GPT outputs.
        item.update({key:sync.deidentify_text(str(item.get(key, "") or sync.NO_RECORD),identifiers)
                     for key in publication_gate.DAILY_FIELDS})
        item["daily_overview"]=sync.deidentify_text(str(item.get("daily_overview", "")),identifiers)
        item.pop("content_sha256", None)
        approved_daily.append(db.prepare_daily_archive(item))
    approved_summary = dict(parsed.summary_row)
    approved_summary.update(reviewed["chapter5"])
    approved_summary.pop("content_sha256", None)
    daily_hash = db.daily_set_sha256(approved_daily)
    approved_summary["daily_set_sha256"] = daily_hash
    publication_gate.store_receipt(connection, approved_summary, daily_hash, receipt)
    daily_count, summary_count = db.write_archive_batch(
        connection,
        approved_daily,
        [approved_summary],
        upsert=True,
        force_overwrite_generated=False,
    )
    if daily_count != len(parsed.daily_rows) or summary_count != 1:
        raise PatientArchiveBootstrapError("database bootstrap count mismatch")
    return path, daily_count


__all__ = [
    "DEFAULT_OUTPUT_ROOT",
    "PatientArchiveBootstrapError",
    "build_or_reuse_document",
    "configured_output_root",
    "ensure_patient_archive",
    "rows_through_date",
]

"""MySQL persistence helpers for structured ICU patient archives.

This module deliberately has no dependency on the archive-building or LLM
pipelines.  Connection settings are read exclusively from ``MYSQL_*``
environment variables, and no setting values are logged here.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import date, datetime
from typing import Any, Iterable, Mapping, Optional, Sequence


DAILY_TABLE = "icu_daily_archive"
SUMMARY_TABLE = "icu_disease_summary"

DAILY_TEXT_FIELDS = (
    "daily_overview",
    "orders_execution",
    "rounds_record",
    "progress_record",
    "abnormal_labs_summary",
    "monitoring_data",
)

DAILY_AUDIT_FIELDS = (
    "source_info_ids",
    "source_row_count",
    "origin",
    "model_name",
    "prompt_version",
    "generation_status",
    "generated_at",
)

SUMMARY_TEXT_FIELDS = (
    "first_section_type",
    "transfer_before_or_reason",
    "post_transfer_condition",
    "transfer_exam_results",
)

SUMMARY_AUDIT_FIELDS = (
    "summary_through_date",
    "daily_set_sha256",
    "origin",
    "model_name",
    "prompt_version",
    "generation_status",
    "generated_at",
)

MISSING_TRANSFER_CONTEXT = "原始记录未提供可确认的转入前资料或转入原因。"
MISSING_TRANSFER_EXAMS = "原始记录未提供可确认的转入科室问诊、体检及重要检查结果。"


class StaleSummaryUpdateError(RuntimeError):
    """Raised when an older job attempts to move a patient summary backward."""

CREATE_DAILY_TABLE_SQL = f"""
CREATE TABLE IF NOT EXISTS `{DAILY_TABLE}` (
    `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `patient_id` VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    `archive_date` DATE NOT NULL,
    `daily_overview` LONGTEXT NOT NULL,
    `orders_execution` LONGTEXT NOT NULL,
    `rounds_record` LONGTEXT NOT NULL,
    `progress_record` LONGTEXT NOT NULL,
    `abnormal_labs_summary` LONGTEXT NOT NULL,
    `monitoring_data` LONGTEXT NOT NULL,
    `source_info_ids` JSON NOT NULL,
    `source_row_count` INT UNSIGNED NOT NULL DEFAULT 0,
    `source_docx` VARCHAR(1024) NOT NULL DEFAULT '',
    `source_sha256` CHAR(64) NOT NULL,
    `content_sha256` CHAR(64) NOT NULL,
    `origin` VARCHAR(32) NOT NULL DEFAULT 'docx',
    `model_name` VARCHAR(255) NOT NULL DEFAULT '',
    `prompt_version` VARCHAR(128) NOT NULL DEFAULT '',
    `generation_status` VARCHAR(32) NOT NULL DEFAULT 'imported',
    `generated_at` DATETIME(6) NULL DEFAULT NULL,
    `created_at` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `updated_at` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (`id`),
    UNIQUE KEY `uq_icu_daily_patient_date` (`patient_id`, `archive_date`),
    KEY `idx_icu_daily_archive_date` (`archive_date`),
    KEY `idx_icu_daily_content_sha256` (`content_sha256`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
""".strip()

CREATE_SUMMARY_TABLE_SQL = f"""
CREATE TABLE IF NOT EXISTS `{SUMMARY_TABLE}` (
    `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `patient_id` VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    `first_section_type` VARCHAR(64) NOT NULL,
    `transfer_before_or_reason` LONGTEXT NOT NULL,
    `post_transfer_condition` LONGTEXT NOT NULL,
    `transfer_exam_results` LONGTEXT NOT NULL,
    `summary_through_date` DATE NULL,
    `daily_set_sha256` CHAR(64) NOT NULL DEFAULT '',
    `source_docx` VARCHAR(1024) NOT NULL DEFAULT '',
    `source_sha256` CHAR(64) NOT NULL,
    `content_sha256` CHAR(64) NOT NULL,
    `origin` VARCHAR(32) NOT NULL DEFAULT 'docx',
    `model_name` VARCHAR(255) NOT NULL DEFAULT '',
    `prompt_version` VARCHAR(128) NOT NULL DEFAULT '',
    `generation_status` VARCHAR(32) NOT NULL DEFAULT 'imported',
    `generated_at` DATETIME(6) NULL DEFAULT NULL,
    `created_at` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `updated_at` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (`id`),
    UNIQUE KEY `uq_icu_summary_patient` (`patient_id`),
    KEY `idx_icu_summary_content_sha256` (`content_sha256`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
""".strip()


DAILY_INSERT_SQL = f"""
INSERT INTO `{DAILY_TABLE}` (
    `patient_id`, `archive_date`, `daily_overview`, `orders_execution`,
    `rounds_record`, `progress_record`, `abnormal_labs_summary`,
    `monitoring_data`, `source_info_ids`, `source_row_count`, `source_docx`,
    `source_sha256`, `content_sha256`, `origin`, `model_name`,
    `prompt_version`, `generation_status`, `generated_at`
) VALUES (
    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
    %s, %s, %s
)
""".strip()

DAILY_UPSERT_SQL = DAILY_INSERT_SQL + """
ON DUPLICATE KEY UPDATE
    `daily_overview` = VALUES(`daily_overview`),
    `orders_execution` = VALUES(`orders_execution`),
    `rounds_record` = VALUES(`rounds_record`),
    `progress_record` = VALUES(`progress_record`),
    `abnormal_labs_summary` = VALUES(`abnormal_labs_summary`),
    `monitoring_data` = VALUES(`monitoring_data`),
    `source_info_ids` = VALUES(`source_info_ids`),
    `source_row_count` = VALUES(`source_row_count`),
    `source_docx` = VALUES(`source_docx`),
    `source_sha256` = VALUES(`source_sha256`),
    `content_sha256` = VALUES(`content_sha256`),
    `origin` = VALUES(`origin`),
    `model_name` = VALUES(`model_name`),
    `prompt_version` = VALUES(`prompt_version`),
    `generation_status` = VALUES(`generation_status`),
    `generated_at` = VALUES(`generated_at`)
"""

SUMMARY_INSERT_SQL = f"""
INSERT INTO `{SUMMARY_TABLE}` (
    `patient_id`, `first_section_type`, `transfer_before_or_reason`,
    `post_transfer_condition`, `transfer_exam_results`, `summary_through_date`,
    `daily_set_sha256`, `source_docx`, `source_sha256`, `content_sha256`,
    `origin`, `model_name`, `prompt_version`, `generation_status`, `generated_at`
) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
""".strip()

SUMMARY_UPSERT_SQL = SUMMARY_INSERT_SQL + """
ON DUPLICATE KEY UPDATE
    `first_section_type` = VALUES(`first_section_type`),
    `transfer_before_or_reason` = VALUES(`transfer_before_or_reason`),
    `post_transfer_condition` = VALUES(`post_transfer_condition`),
    `transfer_exam_results` = VALUES(`transfer_exam_results`),
    `summary_through_date` = VALUES(`summary_through_date`),
    `daily_set_sha256` = VALUES(`daily_set_sha256`),
    `source_docx` = VALUES(`source_docx`),
    `source_sha256` = VALUES(`source_sha256`),
    `content_sha256` = VALUES(`content_sha256`),
    `origin` = VALUES(`origin`),
    `model_name` = VALUES(`model_name`),
    `prompt_version` = VALUES(`prompt_version`),
    `generation_status` = VALUES(`generation_status`),
    `generated_at` = VALUES(`generated_at`)
"""


# A DOCX import is a historical snapshot.  Once a row has been produced by
# the daily LLM job, a routine importer rerun must not roll it back to stale
# Word content.  Both markers are checked because older deployments may have
# populated only one of them.
_GENERATED_ROW_GUARD_SQL = """(
        `origin` IN ('daily_job', 'generated', 'llm')
        OR `generation_status` = 'generated'
    )"""


def _safe_docx_upsert_sql(
    insert_sql: str,
    fields: Sequence[str],
    *,
    guard_sql: str = _GENERATED_ROW_GUARD_SQL,
) -> str:
    assignments = ",\n".join(
        f"    `{field}` = IF(\n"
        f"        {guard_sql},\n"
        f"        `{field}`,\n"
        f"        VALUES(`{field}`)\n"
        f"    )"
        for field in fields
    )
    return insert_sql + "\nON DUPLICATE KEY UPDATE\n" + assignments


# Keep generation_status and origin last.  MySQL evaluates assignments from
# left to right, so all content/audit decisions see the pre-existing markers.
DAILY_SAFE_UPSERT_SQL = _safe_docx_upsert_sql(
    DAILY_INSERT_SQL,
    (
        "daily_overview",
        "orders_execution",
        "rounds_record",
        "progress_record",
        "abnormal_labs_summary",
        "monitoring_data",
        "source_info_ids",
        "source_row_count",
        "source_docx",
        "source_sha256",
        "content_sha256",
        "model_name",
        "prompt_version",
        "generated_at",
        "generation_status",
        "origin",
    ),
)

_SUMMARY_NEWER_ROW_GUARD_SQL = f"""(
        {_GENERATED_ROW_GUARD_SQL}
        OR (
            `summary_through_date` IS NOT NULL
            AND (
                VALUES(`summary_through_date`) IS NULL
                OR `summary_through_date` > VALUES(`summary_through_date`)
            )
        )
    )"""

SUMMARY_SAFE_UPSERT_SQL = _safe_docx_upsert_sql(
    SUMMARY_INSERT_SQL,
    (
        # Preserve the complete generated snapshot, not only its post-transfer
        # paragraph, so content_sha256 and summary_through_date remain truthful.
        "first_section_type",
        "transfer_before_or_reason",
        "post_transfer_condition",
        "transfer_exam_results",
        "summary_through_date",
        "daily_set_sha256",
        "source_docx",
        "source_sha256",
        "content_sha256",
        "model_name",
        "prompt_version",
        "generated_at",
        "generation_status",
        "origin",
    ),
    guard_sql=_SUMMARY_NEWER_ROW_GUARD_SQL,
)


def _env_value(env: Mapping[str, str], name: str, *, required: bool = True) -> str:
    value = str(env.get(name, "") or "").strip()
    if required and not value:
        raise ValueError(f"missing required environment variable: {name}")
    return value


def connect_database(env: Optional[Mapping[str, str]] = None):
    """Return a direct PyMySQL connection configured from ``MYSQL_*`` vars.

    Required variables are ``MYSQL_HOST``, ``MYSQL_USER``, ``MYSQL_PASSWORD``
    and ``MYSQL_DATABASE``. ``MYSQL_PORT`` defaults to 3306.  HTTP/SOCKS proxy
    variables are intentionally neither inspected nor used by PyMySQL.
    """

    source = os.environ if env is None else env
    try:
        port = int(_env_value(source, "MYSQL_PORT", required=False) or "3306")
        timeout = int(
            _env_value(source, "MYSQL_CONNECT_TIMEOUT", required=False) or "10"
        )
        read_timeout = int(
            _env_value(source, "MYSQL_READ_TIMEOUT", required=False) or "120"
        )
        write_timeout = int(
            _env_value(source, "MYSQL_WRITE_TIMEOUT", required=False) or "120"
        )
    except ValueError as exc:
        raise ValueError(
            "MYSQL_PORT and MYSQL_*_TIMEOUT values must be integers"
        ) from exc
    if not 1 <= port <= 65535:
        raise ValueError("MYSQL_PORT must be between 1 and 65535")
    if min(timeout, read_timeout, write_timeout) < 1:
        raise ValueError("MYSQL_*_TIMEOUT values must be positive")

    try:
        import pymysql
        from pymysql.cursors import DictCursor
    except ImportError as exc:  # pragma: no cover - depends on deployment env
        raise RuntimeError(
            "PyMySQL is required for database writes; install package 'pymysql'"
        ) from exc

    return pymysql.connect(
        host=_env_value(source, "MYSQL_HOST"),
        port=port,
        user=_env_value(source, "MYSQL_USER"),
        password=_env_value(source, "MYSQL_PASSWORD"),
        database=_env_value(source, "MYSQL_DATABASE"),
        charset="utf8mb4",
        autocommit=False,
        connect_timeout=timeout,
        read_timeout=read_timeout,
        write_timeout=write_timeout,
        cursorclass=DictCursor,
    )


def create_tables(connection) -> None:
    """Create both archive tables if absent and commit atomically when possible."""

    try:
        with connection.cursor() as cursor:
            cursor.execute(CREATE_DAILY_TABLE_SQL)
            cursor.execute(CREATE_SUMMARY_TABLE_SQL)
        connection.commit()
    except Exception:
        connection.rollback()
        raise


def _plain_value(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if value is None:
        return ""
    return value


def content_sha256(row: Mapping[str, Any], fields: Sequence[str]) -> str:
    """Hash selected row fields using stable, UTF-8 JSON serialization."""

    payload = {field: _plain_value(row.get(field, "")) for field in fields}
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _json_array_text(value: Any) -> str:
    if value is None or value == "":
        items = []
    elif isinstance(value, str):
        stripped = value.strip()
        try:
            decoded = json.loads(stripped)
        except (TypeError, ValueError):
            decoded = [
                part.strip()
                for part in re.split(r"[、,，;；]+", stripped)
            ]
        items = decoded if isinstance(decoded, list) else [decoded]
    elif isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        items = [value]
    normalized = [str(item).strip() for item in items if str(item).strip()]
    return json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))


def _nonnegative_int(value: Any, field_name: str) -> int:
    try:
        parsed = int(value or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a non-negative integer") from exc
    if parsed < 0:
        raise ValueError(f"{field_name} must be a non-negative integer")
    return parsed


def prepare_daily_archive(row: Mapping[str, Any]) -> dict[str, Any]:
    prepared = {
        "patient_id": str(row.get("patient_id", "") or "").strip(),
        "archive_date": row.get("archive_date", ""),
        **{field: str(row.get(field, "") or "") for field in DAILY_TEXT_FIELDS},
        "source_info_ids": _json_array_text(row.get("source_info_ids", [])),
        "source_row_count": _nonnegative_int(
            row.get("source_row_count", 0), "source_row_count"
        ),
        "source_docx": str(row.get("source_docx", "") or ""),
        "source_sha256": str(row.get("source_sha256", "") or ""),
        "origin": str(row.get("origin", "docx") or "docx"),
        "model_name": str(row.get("model_name", "") or ""),
        "prompt_version": str(row.get("prompt_version", "") or ""),
        "generation_status": str(
            row.get("generation_status", "imported") or "imported"
        ),
        "generated_at": row.get("generated_at"),
    }
    if not prepared["patient_id"]:
        raise ValueError("daily archive patient_id is empty")
    if not prepared["archive_date"]:
        raise ValueError("daily archive archive_date is empty")
    prepared["content_sha256"] = str(row.get("content_sha256", "") or "") or (
        content_sha256(
            prepared,
            ("patient_id", "archive_date", *DAILY_TEXT_FIELDS),
        )
    )
    return prepared


def prepare_disease_summary(row: Mapping[str, Any]) -> dict[str, Any]:
    prepared = {
        "patient_id": str(row.get("patient_id", "") or "").strip(),
        **{field: str(row.get(field, "") or "") for field in SUMMARY_TEXT_FIELDS},
        "summary_through_date": row.get("summary_through_date") or None,
        "daily_set_sha256": str(row.get("daily_set_sha256", "") or ""),
        "source_docx": str(row.get("source_docx", "") or ""),
        "source_sha256": str(row.get("source_sha256", "") or ""),
        "origin": str(row.get("origin", "docx") or "docx"),
        "model_name": str(row.get("model_name", "") or ""),
        "prompt_version": str(row.get("prompt_version", "") or ""),
        "generation_status": str(
            row.get("generation_status", "imported") or "imported"
        ),
        "generated_at": row.get("generated_at"),
    }
    if not prepared["patient_id"]:
        raise ValueError("disease summary patient_id is empty")
    prepared["content_sha256"] = str(row.get("content_sha256", "") or "") or (
        content_sha256(prepared, ("patient_id", *SUMMARY_TEXT_FIELDS))
    )
    return prepared


def daily_set_sha256(rows: Iterable[Mapping[str, Any]]) -> str:
    """Hash a chronological set of daily row content hashes."""

    entries = []
    for row in rows:
        item = prepare_daily_archive(row)
        entries.append((str(_plain_value(item["archive_date"])), item["content_sha256"]))
    encoded = json.dumps(
        sorted(entries),
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _daily_values(row: Mapping[str, Any]) -> tuple[Any, ...]:
    item = prepare_daily_archive(row)
    return (
        item["patient_id"],
        item["archive_date"],
        item["daily_overview"],
        item["orders_execution"],
        item["rounds_record"],
        item["progress_record"],
        item["abnormal_labs_summary"],
        item["monitoring_data"],
        item["source_info_ids"],
        item["source_row_count"],
        item["source_docx"],
        item["source_sha256"],
        item["content_sha256"],
        item["origin"],
        item["model_name"],
        item["prompt_version"],
        item["generation_status"],
        item["generated_at"],
    )


def _summary_values(row: Mapping[str, Any]) -> tuple[Any, ...]:
    item = prepare_disease_summary(row)
    return (
        item["patient_id"],
        item["first_section_type"],
        item["transfer_before_or_reason"],
        item["post_transfer_condition"],
        item["transfer_exam_results"],
        item["summary_through_date"],
        item["daily_set_sha256"],
        item["source_docx"],
        item["source_sha256"],
        item["content_sha256"],
        item["origin"],
        item["model_name"],
        item["prompt_version"],
        item["generation_status"],
        item["generated_at"],
    )


def _optional_date(value: Any) -> Optional[date]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _protected_docx_patient_ids(
    cursor: Any, summary_values: Sequence[tuple[Any, ...]]
) -> set[str]:
    """Lock and identify snapshots a routine DOCX import must not replace."""
    incoming_dates = {str(values[0]): _optional_date(values[5]) for values in summary_values}
    if not incoming_dates:
        return set()
    patient_ids = sorted(incoming_dates)
    placeholders = ", ".join(["%s"] * len(patient_ids))
    cursor.execute(
        f"""
        SELECT `patient_id`, `summary_through_date`, `origin`,
               `generation_status`
          FROM `{SUMMARY_TABLE}`
         WHERE `patient_id` IN ({placeholders})
         FOR UPDATE
        """,
        tuple(patient_ids),
    )
    protected = set()
    for existing in cursor.fetchall():
        patient_id = str(existing["patient_id"])
        is_generated = (
            str(existing.get("origin", "")) in {"daily_job", "generated", "llm"}
            or str(existing.get("generation_status", "")) == "generated"
        )
        existing_date = _optional_date(existing.get("summary_through_date"))
        incoming_date = incoming_dates.get(patient_id)
        is_newer_snapshot = existing_date is not None and (
            incoming_date is None or existing_date > incoming_date
        )
        if is_generated or is_newer_snapshot:
            protected.add(patient_id)
    return protected


def upsert_daily_archive(connection, row: Mapping[str, Any]) -> int:
    """Insert or replace one patient/date daily archive without committing."""

    with connection.cursor() as cursor:
        return cursor.execute(DAILY_UPSERT_SQL, _daily_values(row))


def upsert_disease_summary(connection, row: Mapping[str, Any]) -> int:
    """Insert or replace one patient's disease summary without committing."""

    with connection.cursor() as cursor:
        return cursor.execute(SUMMARY_UPSERT_SQL, _summary_values(row))


def write_archive_batch(
    connection,
    daily_rows: Iterable[Mapping[str, Any]],
    summary_rows: Iterable[Mapping[str, Any]],
    *,
    upsert: bool = False,
    force_overwrite_generated: bool = False,
) -> tuple[int, int]:
    """Write one DOCX-import batch and return submitted row counts.

    Normal UPSERTs preserve rows already marked as generated by the daily job.
    ``force_overwrite_generated`` deliberately restores the older unconditional
    overwrite behavior and is rejected unless UPSERT mode is enabled.
    """

    if force_overwrite_generated and not upsert:
        raise ValueError("force_overwrite_generated requires upsert=True")

    if upsert:
        daily_sql = (
            DAILY_UPSERT_SQL
            if force_overwrite_generated
            else DAILY_SAFE_UPSERT_SQL
        )
        summary_sql = (
            SUMMARY_UPSERT_SQL
            if force_overwrite_generated
            else SUMMARY_SAFE_UPSERT_SQL
        )
    else:
        daily_sql = DAILY_INSERT_SQL
        summary_sql = SUMMARY_INSERT_SQL

    daily_values = [_daily_values(row) for row in daily_rows]
    summary_values = [_summary_values(row) for row in summary_rows]
    try:
        with connection.cursor() as cursor:
            if upsert and not force_overwrite_generated and summary_values:
                protected = _protected_docx_patient_ids(cursor, summary_values)
                if protected:
                    daily_values = [
                        values for values in daily_values if str(values[0]) not in protected
                    ]
                    summary_values = [
                        values
                        for values in summary_values
                        if str(values[0]) not in protected
                    ]
            if daily_values:
                cursor.executemany(
                    daily_sql,
                    daily_values,
                )
            if summary_values:
                cursor.executemany(
                    summary_sql,
                    summary_values,
                )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    return len(daily_values), len(summary_values)


def fetch_patient_daily_archives(
    connection,
    patient_id: str,
    through_date: Optional[Any] = None,
) -> list[dict[str, Any]]:
    """Fetch a patient's daily archive rows in chronological order."""

    sql = f"""
        SELECT `patient_id`, `archive_date`, `daily_overview`,
               `orders_execution`, `rounds_record`, `progress_record`,
               `abnormal_labs_summary`, `monitoring_data`, `source_info_ids`,
               `source_row_count`, `source_docx`, `source_sha256`,
               `content_sha256`, `origin`, `model_name`, `prompt_version`,
               `generation_status`, `generated_at`, `created_at`, `updated_at`
          FROM `{DAILY_TABLE}`
         WHERE `patient_id` = %s
    """
    params: tuple[Any, ...] = (patient_id,)
    if through_date is not None:
        sql += " AND `archive_date` <= %s"
        params += (through_date,)
    sql += " ORDER BY `archive_date`, `id`"
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return list(cursor.fetchall())


def fetch_disease_summary(
    connection,
    patient_id: str,
) -> Optional[dict[str, Any]]:
    """Fetch the patient's unique fifth-chapter summary row, if present."""

    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            SELECT `patient_id`, `first_section_type`,
                   `transfer_before_or_reason`, `post_transfer_condition`,
                   `transfer_exam_results`, `summary_through_date`,
                   `daily_set_sha256`, `source_docx`, `source_sha256`,
                   `content_sha256`, `origin`, `model_name`, `prompt_version`,
                   `generation_status`, `generated_at`, `created_at`, `updated_at`
              FROM `{SUMMARY_TABLE}`
             WHERE `patient_id` = %s
             LIMIT 1
            """,
            (patient_id,),
        )
        row = cursor.fetchone()
        return dict(row) if row is not None else None


def update_post_transfer_condition(
    connection,
    patient_id: str,
    text: str,
    *,
    summary_through_date: Optional[Any] = None,
    daily_set_sha256_value: Optional[str] = None,
    origin: Optional[str] = None,
    model_name: Optional[str] = None,
    prompt_version: Optional[str] = None,
    generation_status: Optional[str] = None,
    generated_at: Optional[Any] = None,
) -> int:
    """Create/update only ``post_transfer_condition`` and its content hash.

    The caller owns the transaction and may combine this with a daily UPSERT.
    If no fifth-chapter row exists yet (for example, a newly arrived patient),
    deterministic empty placeholders are inserted for the other three fields.
    On an existing row those fields and its source metadata remain untouched.
    """

    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            SELECT `first_section_type`, `transfer_before_or_reason`,
                   `transfer_exam_results`, `summary_through_date`,
                   `daily_set_sha256`, `origin`, `model_name`,
                   `prompt_version`, `generation_status`, `generated_at`
              FROM `{SUMMARY_TABLE}`
             WHERE `patient_id` = %s
             FOR UPDATE
            """,
            (patient_id,),
        )
        existing = cursor.fetchone()

        if existing and summary_through_date is not None:
            existing_through = existing.get("summary_through_date")
            incoming_text = str(_plain_value(summary_through_date))[:10]
            existing_text = str(_plain_value(existing_through))[:10]
            try:
                incoming_date = date.fromisoformat(incoming_text)
                existing_date = date.fromisoformat(existing_text)
            except ValueError:
                # Invalid values will still be rejected by MySQL.  Do not turn
                # a formatting error into a misleading stale-update result.
                pass
            else:
                if incoming_date < existing_date:
                    raise StaleSummaryUpdateError(
                        "summary_through_date cannot move backward"
                    )

        def audit_value(name: str, supplied: Any, new_default: Any) -> Any:
            if supplied is not None:
                return supplied
            if existing:
                return existing.get(name)
            return new_default

        hash_row = {
            "patient_id": patient_id,
            "first_section_type": (
                existing["first_section_type"] if existing else "转入原因"
            ),
            "transfer_before_or_reason": (
                existing["transfer_before_or_reason"]
                if existing else MISSING_TRANSFER_CONTEXT
            ),
            "post_transfer_condition": str(text or ""),
            "transfer_exam_results": (
                existing["transfer_exam_results"]
                if existing else MISSING_TRANSFER_EXAMS
            ),
        }
        new_hash = content_sha256(hash_row, ("patient_id", *SUMMARY_TEXT_FIELDS))
        audit = {
            "summary_through_date": audit_value(
                "summary_through_date", summary_through_date, None
            ),
            "daily_set_sha256": str(
                audit_value("daily_set_sha256", daily_set_sha256_value, "") or ""
            ),
            "origin": str(audit_value("origin", origin, "llm") or "llm"),
            "model_name": str(audit_value("model_name", model_name, "") or ""),
            "prompt_version": str(
                audit_value("prompt_version", prompt_version, "") or ""
            ),
            "generation_status": str(
                audit_value(
                    "generation_status", generation_status, "generated"
                ) or "generated"
            ),
            "generated_at": audit_value("generated_at", generated_at, None),
        }
        return cursor.execute(
            f"""
            INSERT INTO `{SUMMARY_TABLE}` (
                `patient_id`, `first_section_type`, `transfer_before_or_reason`,
                `post_transfer_condition`, `transfer_exam_results`,
                `summary_through_date`, `daily_set_sha256`, `source_docx`,
                `source_sha256`, `content_sha256`, `origin`, `model_name`,
                `prompt_version`, `generation_status`, `generated_at`
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, '', '', %s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                `post_transfer_condition` = VALUES(`post_transfer_condition`),
                `summary_through_date` = VALUES(`summary_through_date`),
                `daily_set_sha256` = VALUES(`daily_set_sha256`),
                `content_sha256` = VALUES(`content_sha256`),
                `origin` = VALUES(`origin`),
                `model_name` = VALUES(`model_name`),
                `prompt_version` = VALUES(`prompt_version`),
                `generation_status` = VALUES(`generation_status`),
                `generated_at` = VALUES(`generated_at`)
            """,
            (
                patient_id,
                hash_row["first_section_type"],
                hash_row["transfer_before_or_reason"],
                hash_row["post_transfer_condition"],
                hash_row["transfer_exam_results"],
                audit["summary_through_date"],
                audit["daily_set_sha256"],
                new_hash,
                audit["origin"],
                audit["model_name"],
                audit["prompt_version"],
                audit["generation_status"],
                audit["generated_at"],
            ),
        )


__all__ = [
    "CREATE_DAILY_TABLE_SQL",
    "CREATE_SUMMARY_TABLE_SQL",
    "DAILY_AUDIT_FIELDS",
    "DAILY_SAFE_UPSERT_SQL",
    "DAILY_TABLE",
    "DAILY_TEXT_FIELDS",
    "MISSING_TRANSFER_CONTEXT",
    "MISSING_TRANSFER_EXAMS",
    "SUMMARY_AUDIT_FIELDS",
    "SUMMARY_SAFE_UPSERT_SQL",
    "SUMMARY_TABLE",
    "SUMMARY_TEXT_FIELDS",
    "StaleSummaryUpdateError",
    "connect_database",
    "content_sha256",
    "create_tables",
    "daily_set_sha256",
    "fetch_disease_summary",
    "fetch_patient_daily_archives",
    "prepare_daily_archive",
    "prepare_disease_summary",
    "update_post_transfer_condition",
    "upsert_daily_archive",
    "upsert_disease_summary",
    "write_archive_batch",
]

import json
import sys
import unittest
from pathlib import Path


SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import patient_archive_db as db


class FakeCursor:
    def __init__(self, connection):
        self.connection = connection
        self.fetchone_value = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params=None):
        self.connection.calls.append((sql, params))
        if sql.lstrip().startswith("SELECT"):
            self.fetchone_value = self.connection.summary_row
        if self.connection.raise_on_execute:
            raise RuntimeError("offline fake failure")
        return 1

    def executemany(self, sql, values):
        values = list(values)
        self.connection.calls.append((sql, values))
        if self.connection.raise_on_execute:
            raise RuntimeError("offline fake failure")
        return len(values)

    def fetchone(self):
        return self.fetchone_value

    def fetchall(self):
        return list(self.connection.fetchall_value)


class FakeConnection:
    def __init__(self, *, summary_row=None, fetchall_value=(), raise_on_execute=False):
        self.summary_row = summary_row
        self.fetchall_value = list(fetchall_value)
        self.raise_on_execute = raise_on_execute
        self.calls = []
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def daily_row():
    return {
        "patient_id": "P001",
        "archive_date": "2026-09-09",
        "daily_overview": "概览",
        "orders_execution": "医嘱",
        "rounds_record": "查房",
        "progress_record": "病程",
        "abnormal_labs_summary": "检验",
        "monitoring_data": "监测",
        "source_info_ids": ["10", "11"],
        "source_row_count": 2,
        "source_docx": "group/P001_case.docx",
        "source_sha256": "a" * 64,
    }


def summary_row(through_date="2026-09-09"):
    return {
        "patient_id": "P001",
        "first_section_type": "转入原因",
        "transfer_before_or_reason": "原因",
        "post_transfer_condition": "病情",
        "transfer_exam_results": "检查",
        "summary_through_date": through_date,
        "daily_set_sha256": "b" * 64,
        "source_docx": "group/P001_case.docx",
        "source_sha256": "a" * 64,
    }


class SchemaTests(unittest.TestCase):
    def test_ddl_has_unique_keys_utf8mb4_and_audit_columns(self):
        self.assertIn("ENGINE=InnoDB", db.CREATE_DAILY_TABLE_SQL)
        self.assertIn("utf8mb4", db.CREATE_DAILY_TABLE_SQL)
        self.assertIn("UNIQUE KEY `uq_icu_daily_patient_date`", db.CREATE_DAILY_TABLE_SQL)
        self.assertIn("`patient_id` VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin", db.CREATE_DAILY_TABLE_SQL)
        self.assertIn("`source_info_ids` JSON", db.CREATE_DAILY_TABLE_SQL)
        self.assertIn("`generation_status`", db.CREATE_DAILY_TABLE_SQL)
        self.assertIn("UNIQUE KEY `uq_icu_summary_patient`", db.CREATE_SUMMARY_TABLE_SQL)
        self.assertIn("`patient_id` VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin", db.CREATE_SUMMARY_TABLE_SQL)
        self.assertIn("`summary_through_date` DATE", db.CREATE_SUMMARY_TABLE_SQL)
        self.assertIn("`daily_set_sha256`", db.CREATE_SUMMARY_TABLE_SQL)

    def test_prepare_daily_defaults_and_stable_json(self):
        prepared = db.prepare_daily_archive(daily_row())
        self.assertEqual(json.loads(prepared["source_info_ids"]), ["10", "11"])
        self.assertEqual(prepared["source_row_count"], 2)
        self.assertEqual(prepared["origin"], "docx")
        self.assertEqual(prepared["generation_status"], "imported")
        self.assertEqual(len(prepared["content_sha256"]), 64)

    def test_daily_set_hash_is_order_independent(self):
        first = daily_row()
        second = dict(daily_row(), archive_date="2026-09-10")
        self.assertEqual(
            db.daily_set_sha256([first, second]),
            db.daily_set_sha256([second, first]),
        )


class TransactionInterfaceTests(unittest.TestCase):
    def test_upsert_daily_does_not_commit_and_writes_audit_values(self):
        connection = FakeConnection()
        db.upsert_daily_archive(connection, daily_row())
        self.assertEqual(connection.commits, 0)
        sql, params = connection.calls[-1]
        self.assertIn("ON DUPLICATE KEY UPDATE", sql)
        self.assertIn("`source_info_ids`", sql)
        self.assertEqual(len(params), 18)
        self.assertEqual(sql.count("%s"), len(params))

    def test_fetch_returns_source_and_generation_metadata(self):
        expected = [{"patient_id": "P001", "source_sha256": "a" * 64}]
        connection = FakeConnection(fetchall_value=expected)
        result = db.fetch_patient_daily_archives(
            connection, "P001", through_date="2026-09-09"
        )
        self.assertEqual(result, expected)
        sql, params = connection.calls[-1]
        self.assertIn("`source_docx`", sql)
        self.assertIn("`source_sha256`", sql)
        self.assertIn("`source_info_ids`", sql)
        self.assertIn("`generation_status`", sql)
        self.assertIn("`archive_date` <= %s", sql)
        self.assertEqual(params, ("P001", "2026-09-09"))

    def test_fetch_disease_summary_returns_unique_row(self):
        expected = summary_row()
        connection = FakeConnection(summary_row=expected)

        result = db.fetch_disease_summary(connection, "P001")

        self.assertEqual(result, expected)
        sql, params = connection.calls[-1]
        self.assertIn("`post_transfer_condition`", sql)
        self.assertIn("LIMIT 1", sql)
        self.assertEqual(params, ("P001",))

    def test_new_patient_condition_inserts_placeholders_without_commit(self):
        connection = FakeConnection(summary_row=None)
        db.update_post_transfer_condition(
            connection,
            "P002",
            "新的转入后病情",
            summary_through_date="2026-09-09",
            daily_set_sha256_value="b" * 64,
            model_name="offline-test-model",
            prompt_version="v1",
        )
        self.assertEqual(connection.commits, 0)
        self.assertEqual(len(connection.calls), 2)
        sql, params = connection.calls[-1]
        self.assertIn("INSERT INTO", sql)
        self.assertIn("ON DUPLICATE KEY UPDATE", sql)
        update_clause = sql.split("ON DUPLICATE KEY UPDATE", 1)[1]
        self.assertNotIn("`transfer_before_or_reason` =", update_clause)
        self.assertEqual(params[1], "转入原因")
        self.assertEqual(params[2], db.MISSING_TRANSFER_CONTEXT)
        self.assertEqual(params[3], "新的转入后病情")
        self.assertEqual(params[4], db.MISSING_TRANSFER_EXAMS)
        self.assertEqual(len(params), 13)
        self.assertEqual(sql.count("%s"), len(params))

    def test_existing_condition_preserves_unsupplied_audit_values(self):
        connection = FakeConnection(
            summary_row={
                "first_section_type": "转入原因",
                "transfer_before_or_reason": "原原因",
                "transfer_exam_results": "原检查",
                "summary_through_date": "2026-09-08",
                "daily_set_sha256": "c" * 64,
                "origin": "docx",
                "model_name": "",
                "prompt_version": "",
                "generation_status": "imported",
                "generated_at": None,
            }
        )
        db.update_post_transfer_condition(connection, "P001", "更新后病情")
        _, params = connection.calls[-1]
        self.assertEqual(params[5], "2026-09-08")
        self.assertEqual(params[6], "c" * 64)
        self.assertEqual(params[8], "docx")
        self.assertEqual(params[11], "imported")

    def test_condition_update_refuses_to_move_summary_date_backward(self):
        connection = FakeConnection(
            summary_row={
                "first_section_type": "转入原因",
                "transfer_before_or_reason": "原原因",
                "transfer_exam_results": "原检查",
                "summary_through_date": "2026-09-09",
                "daily_set_sha256": "c" * 64,
                "origin": "daily_job",
                "model_name": "model",
                "prompt_version": "v1",
                "generation_status": "generated",
                "generated_at": None,
            }
        )
        with self.assertRaises(db.StaleSummaryUpdateError):
            db.update_post_transfer_condition(
                connection,
                "P001",
                "旧摘要",
                summary_through_date="2026-09-08",
            )
        self.assertEqual(len(connection.calls), 1)

    def test_batch_rolls_back_on_failure(self):
        connection = FakeConnection(raise_on_execute=True)
        with self.assertRaises(RuntimeError):
            db.write_archive_batch(connection, [daily_row()], [], upsert=True)
        self.assertEqual(connection.commits, 0)
        self.assertEqual(connection.rollbacks, 1)

    def test_docx_upsert_preserves_generated_rows_by_default(self):
        connection = FakeConnection()
        db.write_archive_batch(connection, [daily_row()], [], upsert=True)
        sql, _ = connection.calls[-1]
        self.assertIn("`generation_status` = 'generated'", sql)
        self.assertIn("`origin` IN ('daily_job', 'generated', 'llm')", sql)
        self.assertIn("IF(", sql)

    def test_force_flag_explicitly_uses_unconditional_upsert(self):
        connection = FakeConnection()
        db.write_archive_batch(
            connection,
            [daily_row()],
            [],
            upsert=True,
            force_overwrite_generated=True,
        )
        sql, _ = connection.calls[-1]
        self.assertEqual(sql, db.DAILY_UPSERT_SQL)

    def test_force_flag_requires_upsert(self):
        with self.assertRaises(ValueError):
            db.write_archive_batch(
                FakeConnection(),
                [daily_row()],
                [],
                upsert=False,
                force_overwrite_generated=True,
            )

    def test_older_docx_snapshot_skips_daily_and_summary_together(self):
        connection = FakeConnection(
            fetchall_value=[
                {
                    "patient_id": "P001",
                    "summary_through_date": "2026-09-10",
                    "origin": "docx",
                    "generation_status": "imported",
                }
            ]
        )

        counts = db.write_archive_batch(
            connection,
            [daily_row()],
            [summary_row("2026-09-08")],
            upsert=True,
        )

        self.assertEqual(counts, (0, 0))
        self.assertEqual(len(connection.calls), 1)
        self.assertIn("FOR UPDATE", connection.calls[0][0])
        self.assertEqual(connection.commits, 1)

    def test_same_date_imported_snapshot_can_be_corrected(self):
        connection = FakeConnection(
            fetchall_value=[
                {
                    "patient_id": "P001",
                    "summary_through_date": "2026-09-09",
                    "origin": "docx",
                    "generation_status": "imported",
                }
            ]
        )

        counts = db.write_archive_batch(
            connection,
            [daily_row()],
            [summary_row("2026-09-09")],
            upsert=True,
        )

        self.assertEqual(counts, (1, 1))
        self.assertEqual(len(connection.calls), 3)

    def test_summary_safe_sql_guards_newer_imported_snapshot(self):
        self.assertIn(
            "`summary_through_date` > VALUES(`summary_through_date`)",
            db.SUMMARY_SAFE_UPSERT_SQL,
        )


if __name__ == "__main__":
    unittest.main()

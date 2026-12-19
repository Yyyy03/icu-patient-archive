import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from docx import Document
from docx.oxml.ns import qn


SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import import_patient_archives_to_db as importer


def _set_numeric_heading_ids(doc):
    for name, style_id in (("Heading 1", "1"), ("Heading 2", "21"), ("Heading 3", "31")):
        doc.styles[name]._element.set(qn("w:styleId"), style_id)


def build_archive(path, *, master_patient_id="P001", numeric_heading_ids=False):
    doc = Document()
    if numeric_heading_ids:
        _set_numeric_heading_ids(doc)

    doc.add_heading("1. 患者主档", 1)
    master = doc.add_table(rows=1, cols=2)
    master.cell(0, 0).text = "patient_id"
    master.cell(0, 1).text = master_patient_id

    doc.add_heading("3. 建档后按天展示", 1)
    doc.add_heading("3.1 2026-09-09 每日档案", 2)
    doc.add_paragraph("每日概览")
    overview = doc.add_table(rows=2, cols=2)
    overview.cell(0, 0).text = "检验异常"
    overview.cell(0, 1).text = "1 项"
    overview.cell(1, 0).text = "病程记录"
    overview.cell(1, 1).text = "有记录"

    sections = (
        ("医嘱/执行记录", "第一行\n第二行"),
        ("查房记录", "查房正文"),
        ("病程记录", "病程正文"),
        ("检验异常摘要", "检验正文"),
        ("监测数据", "监测正文"),
    )
    for heading, text in sections:
        doc.add_heading(heading, 3)
        doc.add_paragraph(text)

    doc.add_heading("4. 追溯索引", 1)
    doc.add_paragraph("2026-09-09｜原始 2 行｜info_id：10、11")
    doc.add_heading("5. 病情发展摘要", 1)
    doc.add_heading("转入原因", 2)
    doc.add_paragraph("转入原因正文")
    doc.add_heading("转入后病情", 2)
    doc.add_paragraph("转入后第一行\n转入后第二行")
    doc.add_heading("转入科室的问诊、体检及重要检查结果", 2)
    doc.add_paragraph("检查正文")
    doc.save(str(path))
    return path


class WordParsingTests(unittest.TestCase):
    def test_numeric_style_ids_use_heading_names_and_preserve_newlines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = build_archive(
                Path(tmp) / "P001_case.docx", numeric_heading_ids=True
            )
            parsed = importer.parse_patient_archive(path, Path(tmp))

        self.assertTrue(parsed.is_valid, parsed.errors)
        self.assertEqual(len(parsed.daily_rows), 1)
        daily = parsed.daily_rows[0]
        self.assertEqual(daily["orders_execution"], "第一行\n第二行")
        self.assertEqual(json.loads(daily["source_info_ids"]), ["10", "11"])
        self.assertEqual(daily["source_row_count"], 2)
        self.assertEqual(parsed.summary_row["summary_through_date"], "2026-09-09")
        self.assertEqual(parsed.summary_row["origin"], "docx")
        self.assertEqual(parsed.summary_row["generation_status"], "imported")
        self.assertEqual(len(parsed.summary_row["daily_set_sha256"]), 64)
        self.assertEqual(
            parsed.summary_row["post_transfer_condition"],
            "转入后第一行\n转入后第二行",
        )

    def test_master_patient_id_must_match_filename(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = build_archive(
                Path(tmp) / "P001_case.docx", master_patient_id="P999"
            )
            parsed = importer.parse_patient_archive(path, Path(tmp))
        self.assertFalse(parsed.is_valid)
        self.assertTrue(any("does not match" in error for error in parsed.errors))

    def test_missing_master_patient_id_is_invalid_not_filename_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = build_archive(Path(tmp) / "P001_case.docx", master_patient_id="")
            parsed = importer.parse_patient_archive(path, Path(tmp))
        self.assertEqual(parsed.patient_id, "")
        self.assertFalse(parsed.is_valid)
        self.assertTrue(any("missing" in error for error in parsed.errors))


class ImportSafetyTests(unittest.TestCase):
    def test_default_write_mode_is_upsert(self):
        args = importer.build_parser().parse_args(["archives"])
        self.assertTrue(args.upsert)
        self.assertFalse(args.force_overwrite_generated)
        args = importer.build_parser().parse_args(["archives", "--no-upsert"])
        self.assertFalse(args.upsert)

    def test_force_overwrite_generated_is_explicit(self):
        args = importer.build_parser().parse_args(
            ["archives", "--force-overwrite-generated"]
        )
        self.assertTrue(args.force_overwrite_generated)

    def test_multiple_patient_filter_is_exact_and_reports_missing(self):
        paths = [Path("P001_a.docx"), Path("P002_b.docx"), Path("P003_c.docx")]
        selected = importer.select_docx(paths, {"P001", "P003"}, None)
        self.assertEqual(selected, [paths[0], paths[2]])
        with self.assertRaises(ValueError):
            importer.select_docx(paths, {"P004"}, None)

    def test_invalid_prevalidation_never_connects_to_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_archive(root / "P001_valid.docx", master_patient_id="P001")
            build_archive(root / "P002_invalid.docx", master_patient_id="WRONG")
            args = importer.build_parser().parse_args([str(root)])
            with mock.patch.object(importer.archive_db, "connect_database") as connect:
                stats, issues = importer.run_import(args)
        connect.assert_not_called()
        self.assertEqual(stats["documents_selected"], 2)
        self.assertEqual(stats["documents_invalid"], 1)
        self.assertEqual(len(issues), 1)


if __name__ == "__main__":
    unittest.main()

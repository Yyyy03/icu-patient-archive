import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

from docx import Document


SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
SCRIPT_PATH = SCRIPTS_DIR / "repair_post_transfer_archives.py"
SPEC = importlib.util.spec_from_file_location("repair_post_transfer_archives", SCRIPT_PATH)
repair = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(repair)

VALIDATOR_PATH = SCRIPTS_DIR / "validate_repaired_post_transfer_archives.py"
VALIDATOR_SPEC = importlib.util.spec_from_file_location(
    "validate_repaired_post_transfer_archives", VALIDATOR_PATH
)
validator = importlib.util.module_from_spec(VALIDATOR_SPEC)
VALIDATOR_SPEC.loader.exec_module(validator)


class MarkdownConversionTests(unittest.TestCase):
    def test_preserves_headings_paragraphs_and_tables(self):
        doc = Document()
        doc.add_heading("重症患者档案", 1)
        doc.add_paragraph("患者情况。")
        table = doc.add_table(rows=2, cols=2)
        table.cell(0, 0).text = "字段"
        table.cell(0, 1).text = "内容"
        table.cell(1, 0).text = "姓名"
        table.cell(1, 1).text = "张三"

        value = repair.document_to_markdown(doc)

        self.assertIn("# 重症患者档案", value)
        self.assertIn("患者情况。", value)
        self.assertIn("| 字段 | 内容 |", value)
        self.assertIn("| 姓名 | 张三 |", value)


class DigestChunkTests(unittest.TestCase):
    def test_chunks_only_between_dates(self):
        digest = (
            "【2026-03-16】\n查房(记录)：问题：神志清；计划：\n"
            "【2026-03-17】\n查房(记录)：问题：氧合改善；计划：\n"
        )
        chunks = repair._digest_chunks(digest, 45)
        dates = [date for chunk in chunks for date in repair._expected_dates(chunk)]
        self.assertEqual(dates, ["2026-03-16", "2026-03-17"])


class ValidationHelpersTests(unittest.TestCase):
    def test_outside_section_fingerprint_ignores_only_post_content(self):
        doc = Document()
        doc.add_heading("5. 病情发展摘要", 1)
        doc.add_heading("转入原因", 2)
        doc.add_paragraph("原始原因")
        doc.add_heading("转入后病情", 2)
        doc.add_paragraph("旧摘要")
        doc.add_heading("转入科室的问诊、体检及重要检查结果", 2)
        doc.add_paragraph("原始检查")
        prefix, suffix = validator._paragraph_texts_outside_post_section(doc)
        self.assertIn("原始原因", prefix)
        self.assertNotIn("旧摘要", prefix + suffix)
        self.assertIn("原始检查", suffix)


class NoDailyRecordTests(unittest.TestCase):
    def test_local_repair_copies_document_without_daily_records(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "source.docx"
            word = root / "out" / "archive.docx"
            markdown = root / "out" / "archive.md"
            doc = Document()
            doc.add_heading("5. 病情发展摘要", 1)
            doc.add_heading("转入后病情", 2)
            doc.add_paragraph("病情发展趋势：原始每日建档未提供可整合的病情变化。")
            doc.add_heading("转入科室的问诊、体检及重要检查结果", 2)
            doc.save(source)

            result = repair.repair_one(
                source, word, markdown, None, {}, use_local=True
            )

            self.assertEqual(result["status"], "updated")
            self.assertEqual(result["method"], "passthrough_no_daily")
            self.assertTrue(word.exists())
            self.assertIn("原始每日建档未提供", markdown.read_text(encoding="utf-8"))

    def test_discover_ignores_word_lock_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            group = root / repair.GROUP_NAMES[0]
            group.mkdir()
            (group / "patient.docx").touch()
            (group / "~$patient.docx").touch()

            tasks = repair.discover(root)

            self.assertEqual([path.name for _, path in tasks], ["patient.docx"])

    def test_failed_patient_ids_reads_validation_report(self):
        with tempfile.TemporaryDirectory() as folder:
            report = Path(folder) / "validation.json"
            report.write_text(
                '{"results": ['
                '{"file": "P001_甲.docx", "status": "failed"},'
                '{"file": "P002_乙.docx", "status": "passed"}'
                ']}',
                encoding="utf-8",
            )
            self.assertEqual(repair.failed_patient_ids(report), {"P001"})


if __name__ == "__main__":
    unittest.main()

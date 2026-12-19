import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

from docx import Document


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "remove_first_day_patient_info.py"
spec = importlib.util.spec_from_file_location("remove_first_day_patient_info", SCRIPT)
repair = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = repair
spec.loader.exec_module(repair)


class RemoveFirstDayPatientInfoTests(unittest.TestCase):
    def test_docx_removes_only_first_daily_patient_information(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.docx"
            output = Path(tmp) / "output.docx"
            doc = Document()
            doc.add_heading("3.1 2026-09-10 每日档案", level=2)
            doc.add_heading("患者信息", level=3)
            doc.add_paragraph("姓名：测试，床号：01")
            doc.add_heading("医嘱/执行记录", level=3)
            doc.add_paragraph("保留首日医嘱")
            doc.add_heading("3.2 2026-09-11 每日档案", level=2)
            doc.add_heading("患者信息", level=3)
            doc.add_paragraph("第二日发生变化")
            doc.save(source)

            result = repair.remove_first_day_patient_info_docx(source, output)
            self.assertEqual(result.status, "removed")
            texts = [paragraph.text for paragraph in Document(output).paragraphs]
            self.assertNotIn("姓名：测试，床号：01", texts)
            self.assertIn("保留首日医嘱", texts)
            self.assertIn("第二日发生变化", texts)
            self.assertEqual(texts.count("患者信息"), 1)

    def test_markdown_removes_only_first_daily_patient_information(self):
        source = (
            "## 3.1 2026-09-10 每日档案\n"
            "### 患者信息\n"
            "姓名：测试，床号：01\n\n"
            "### 医嘱/执行记录\n"
            "保留首日医嘱\n"
            "## 3.2 2026-09-11 每日档案\n"
            "### 患者信息\n"
            "第二日发生变化\n"
        )
        result, removed = repair.remove_first_day_patient_info_markdown_text(source)
        self.assertGreater(removed, 0)
        self.assertNotIn("姓名：测试，床号：01", result)
        self.assertIn("保留首日医嘱", result)
        self.assertIn("第二日发生变化", result)
        self.assertEqual(result.count("### 患者信息"), 1)

    def test_markdown_without_patient_information_is_unchanged(self):
        source = (
            "## 3.1 2026-09-10 每日档案\n"
            "### 医嘱/执行记录\n"
            "保留首日医嘱\n"
            "## 3.2 2026-09-11 每日档案\n"
            "### 患者信息\n"
            "第二日发生变化\n"
        )
        result, removed = repair.remove_first_day_patient_info_markdown_text(source)
        self.assertEqual(removed, 0)
        self.assertEqual(result, source)


if __name__ == "__main__":
    unittest.main()

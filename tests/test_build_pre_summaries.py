import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

from docx import Document

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

ARCHIVE_PATH = SCRIPTS_DIR / "build_patient_archive.py"
ARCHIVE_SPEC = importlib.util.spec_from_file_location("build_patient_archive", ARCHIVE_PATH)
archive = importlib.util.module_from_spec(ARCHIVE_SPEC)
ARCHIVE_SPEC.loader.exec_module(archive)

SCRIPT_PATH = SCRIPTS_DIR / "build_pre_summaries.py"
SPEC = importlib.util.spec_from_file_location("build_pre_summaries", SCRIPT_PATH)
pre_sum = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pre_sum)


class ParsePreResponseTests(unittest.TestCase):
    def test_parses_all_categories(self):
        result = pre_sum.parse_pre_response(
            "【检查】心脏彩超异常\n\n【检验】血常规异常\n\n【手术】取栓术\n\n【病理】无"
        )
        self.assertEqual(result["检查"], "心脏彩超异常")
        self.assertEqual(result["检验"], "血常规异常")
        self.assertEqual(result["手术"], "取栓术")
        self.assertNotIn("病理", result)

    def test_skips_empty_category(self):
        result = pre_sum.parse_pre_response(
            "【检查】CT示异常\n\n【检验】无\n\n【手术】无\n\n【病理】无"
        )
        self.assertEqual(list(result.keys()), ["检查"])

    def test_raises_on_unparseable(self):
        with self.assertRaises(ValueError):
            pre_sum.parse_pre_response("完全无法解析的文本")


class BuildPreTextTests(unittest.TestCase):
    def test_includes_fields(self):
        pre_group = {
            "pre_summary": "摘要内容",
            "pre_exams": "检查内容",
            "pre_check": "",
            "pre_surgery_record": "手术内容",
            "pre_pathological_record": "",
        }
        text = pre_sum.build_pre_text(pre_group)
        self.assertIn("摘要内容", text)
        self.assertIn("检查内容", text)
        self.assertIn("手术内容", text)
        self.assertNotIn("病理", text)


class Section2WriteTests(unittest.TestCase):
    def _make_doc(self):
        doc = Document()
        archive.add_heading(doc, "2. 入科前资料", 1)
        archive.add_heading(doc, "2.1 入科前摘要", 2)
        archive.add_para(doc, "原始摘要内容", size=9.2)
        archive.add_heading(doc, "3. 建档后按天展示", 1)
        archive.add_para(doc, "每日档案内容", size=9.2)
        return doc

    def test_write_replaces_section2_body(self):
        doc = self._make_doc()
        pre_map = {"检查": "归纳后的检查内容", "手术": "归纳后的手术内容"}
        pre_sum.write_condensed_section(doc, pre_map)

        i2 = pre_sum.find_heading_index(doc, pre_sum.SECTION2_HEADING)
        i3 = pre_sum.find_heading_index(doc, pre_sum.SECTION3_HEADING)
        self.assertIsNotNone(i2)
        self.assertIsNotNone(i3)

        texts = [
            pre_sum._para_text(c)
            for c in list(doc.element.body)[i2:i3]
            if c.tag == pre_sum.P_TAG
        ]
        self.assertIn("（本部分已经大模型归纳整理）", texts)
        self.assertIn("2.1 入科前检查", texts)
        self.assertIn("归纳后的检查内容", texts)
        self.assertIn("2.2 入科前手术", texts)
        self.assertNotIn("原始摘要内容", texts)

    def test_has_condensed_marker(self):
        doc = self._make_doc()
        self.assertFalse(pre_sum.has_condensed_marker(doc))
        pre_sum.write_condensed_section(doc, {"检查": "x"})
        self.assertTrue(pre_sum.has_condensed_marker(doc))


class ProcessPatientTests(unittest.TestCase):
    def test_skips_no_pre_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            post_rows = [{
                "patient_id": "P1", "date": "2025-04-17 00:00:00", "info_id": "1",
                "patient_info": "患者信息：姓名：测试，性别：男，年龄：50岁",
                "doctor_advice": "", "monitor": "",
            }]
            archive.build_document_from_rows("P1", [], post_rows, out_dir)
            task = (None, "P1", str(out_dir), {}, [], False)
            pid, status = pre_sum.process_patient(task)
            self.assertEqual(status, "no_pre_content")

    def test_condenses_patient_with_pre_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            pre_rows = [{
                "pre_info_id": "1", "patient_id": "P1",
                "pre_summary": "关键信息总结：存在贫血。",
                "pre_exams": "检查: 心脏彩超示左室壁运动异常",
                "pre_check": "",
                "pre_surgery_record": "",
                "pre_pathological_record": "",
            }]
            post_rows = [{
                "patient_id": "P1", "date": "2025-04-17 00:00:00", "info_id": "1",
                "patient_info": "患者信息：姓名：测试，性别：男，年龄：50岁",
                "doctor_advice": "", "monitor": "",
            }]
            archive.build_document_from_rows("P1", pre_rows, post_rows, out_dir)

            class FakeMsg:
                content = "【检查】归纳检查\n\n【检验】无\n\n【手术】无\n\n【病理】无"
                reasoning_content = None

            class FakeChoice:
                message = FakeMsg()

            class FakeResp:
                choices = [FakeChoice()]

            class FakeCompletions:
                def create(self, **kwargs):
                    return FakeResp()

            class FakeChat:
                completions = FakeCompletions()

            class FakeClient:
                chat = FakeChat()

            config = {"base_url": "x", "api_key": "x", "model": "m"}
            task = (FakeClient(), "P1", str(out_dir), config, pre_rows, False)
            pid, status = pre_sum.process_patient(task)
            self.assertEqual(status, "condensed")

            docx_path = next(out_dir.glob("P1_*.docx"))
            doc = Document(str(docx_path))
            self.assertTrue(pre_sum.has_condensed_marker(doc))

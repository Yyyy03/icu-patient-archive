import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

SCRIPT_PATH = SCRIPTS_DIR / "validate_disease_summary_reformat.py"
SPEC = importlib.util.spec_from_file_location(
    "validate_disease_summary_reformat", SCRIPT_PATH
)
validator = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(validator)


def build_docx(path, post_transfer_lines):
    from docx import Document

    doc = Document()
    doc.add_heading("3. 建档后按天展示", 1)
    doc.add_heading("4. 追溯索引", 1)
    doc.add_heading(validator.SECTION5_HEADING, 1)
    doc.add_heading("转入后病情", 2)
    for line in post_transfer_lines:
        doc.add_paragraph(line)
    doc.add_heading("转入科室的问诊、体检及重要检查结果", 2)
    doc.add_paragraph("护理单首组生命体征：体温 37.0；呼吸 平稳。")
    doc.save(str(path))
    return path


class PostTransferAuditTests(unittest.TestCase):
    def _issues_for(self, post_transfer_lines):
        with tempfile.TemporaryDirectory() as tmp:
            docx = build_docx(Path(tmp) / "case.docx", post_transfer_lines)
            return validator.audit_document(str(docx))

    def test_new_format_with_dated_lines_passes(self):
        lines = [
            "2026-03-16：转入ICU，诊断急性重症胰腺炎。",
            "2026-03-16至2026-03-18：病情平稳。",
            "病情发展趋势：患者整体好转。",
        ]
        issues = self._issues_for(lines)
        self.assertNotIn("missing_content_label:转出/目前情况：", issues)
        self.assertNotIn("missing_content_label:病情发展趋势：", issues)
        self.assertNotIn("missing_dated_or_outgoing_status", issues)

    def test_legacy_format_with_outgoing_label_passes(self):
        lines = [
            "病情发展趋势：患者入科D5，目前主要问题：",
            "1、呼吸衰竭：经气管插管后氧合改善。",
            "转出/目前情况：呼吸平稳，转出至消化内科。",
        ]
        issues = self._issues_for(lines)
        self.assertNotIn("missing_content_label:转出/目前情况：", issues)
        self.assertNotIn("missing_dated_or_outgoing_status", issues)
        self.assertNotIn("missing_outgoing_respiratory_status", issues)

    def test_legacy_outgoing_without_respiratory_flagged(self):
        lines = [
            "病情发展趋势：患者整体好转。",
            "转出/目前情况：转出至消化内科。",
        ]
        issues = self._issues_for(lines)
        self.assertIn("missing_outgoing_respiratory_status", issues)

    def test_post_transfer_without_trend_or_dated_lines_flagged(self):
        issues = self._issues_for(["随便一段文字。"])
        self.assertIn("missing_content_label:病情发展趋势：", issues)
        self.assertIn("missing_dated_or_outgoing_status", issues)


class DiscoverDocxFilesTests(unittest.TestCase):
    def test_excludes_word_lock_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "ZY000000000001_测试患者.docx").write_bytes(b"x")
            (d / "~$010101724995_测试患者.docx").write_bytes(b"x")
            (d / "readme.txt").write_text("x", encoding="utf-8")
            found = [p.name for p in validator.discover_docx_files(d)]
            self.assertEqual(found, ["ZY000000000001_测试患者.docx"])

    def test_recurses_into_subdirectories(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            sub = d / "带入科前记录"
            sub.mkdir()
            (sub / "A_张三.docx").write_bytes(b"x")
            (sub / "B_李四.docx").write_bytes(b"x")
            (d / "C_王五.docx").write_bytes(b"x")
            found = sorted(p.name for p in validator.discover_docx_files(d))
            self.assertEqual(found, ["A_张三.docx", "B_李四.docx", "C_王五.docx"])


class PreAdmissionOrphanNumberingTests(unittest.TestCase):
    def test_inline_orphan_after_label_flagged(self):
        parts = {
            validator.REASON_ONLY_PART: (
                "转入ICU原因：患者术后循环不稳定。\n"
                "转入时呼吸情况：2、呼吸衰竭、肺部感染：患者昨日体温最高38.2℃。"
            ),
            validator.MERGED_TRANSFER_PART: "",
        }
        issues = validator.pre_admission_orphan_numbering(parts)
        self.assertIn(
            f"orphan_numbering:{validator.REASON_ONLY_PART}:转入时呼吸情况=first2",
            issues,
        )

    def test_line_start_orphan_flagged(self):
        parts = {
            validator.REASON_ONLY_PART: (
                "转入ICU原因：全麻术后意识未恢复。\n"
                "转入时呼吸情况：入科时全麻未醒，经口气管插管。\n"
                "3.气道管理：加强痰液引流。"
            ),
            validator.MERGED_TRANSFER_PART: "",
        }
        issues = validator.pre_admission_orphan_numbering(parts)
        self.assertIn(
            f"orphan_numbering:{validator.REASON_ONLY_PART}:转入时呼吸情况=first3",
            issues,
        )

    def test_clean_two_level_exam_not_flagged(self):
        parts = {
            validator.MERGED_TRANSFER_PART: (
                "转入前经过：因重症胰腺炎在外院治疗3天后转入。\n"
                "转入前检查：\n"
                "1. CT上腹、下腹、盆腔平扫(组套) 2026-03-16 00:00:00\n"
                "（1）胰腺炎伴胰周及腹盆腔渗出\n"
                "（2）肝囊肿；胆囊结石\n"
                "转入ICU原因：病情危重。\n"
                "转入时呼吸情况：氧合指数624.8mmHg。"
            ),
            validator.REASON_ONLY_PART: "",
        }
        self.assertEqual(validator.pre_admission_orphan_numbering(parts), [])

    def test_decimal_values_not_flagged_as_markers(self):
        parts = {
            validator.REASON_ONLY_PART: (
                "转入时呼吸情况：血钾2.5mmol/L，体温37.0℃。\n"
                "2.5倍生理需要量补液。"
            ),
            validator.MERGED_TRANSFER_PART: "",
        }
        self.assertEqual(validator.pre_admission_orphan_numbering(parts), [])

    def test_quoted_list_starting_at_one_not_flagged(self):
        parts = {
            validator.REASON_ONLY_PART: (
                "转入时呼吸情况：查房记录示目前主要问题：1、呼吸衰竭；2、感染；3、营养。"
            ),
            validator.MERGED_TRANSFER_PART: "",
        }
        self.assertEqual(validator.pre_admission_orphan_numbering(parts), [])

    def test_empty_parts_not_flagged(self):
        self.assertEqual(validator.pre_admission_orphan_numbering({}), [])


if __name__ == "__main__":
    unittest.main()

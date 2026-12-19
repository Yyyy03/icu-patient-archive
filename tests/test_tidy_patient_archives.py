import importlib.util
import sys
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

SCRIPT_PATH = SCRIPTS_DIR / "tidy_patient_archives.py"
SPEC = importlib.util.spec_from_file_location("tidy_patient_archives", SCRIPT_PATH)
tidy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tidy)


class NormalizePreExamHierarchyTests(unittest.TestCase):
    def test_two_level_exam_renumbers_findings(self):
        text = (
            "转入前检查：\n"
            "1. CT上腹、下腹、盆腔平扫(组套) 2026-03-16 00:00:00\n"
            "腹盆CT平扫示：\n"
            "1. 胰腺炎伴胰周及腹盆腔渗出；部分胃壁增厚\n"
            "2. 肝囊肿；胆囊结石；胆囊炎\n"
            "6. 前列腺增大伴钙化灶\n"
            "2. 彩超(腹部脏器)(组合医嘱) 2026-03-18 15:38:26\n"
            "肝多发性囊肿；胰腺回声不均伴少许渗出\n"
            "3. 腹部（上腹下腹盆腔）卧位(X线组套) 2026-03-22 02:26:16\n"
            "1. 冠脉术后改变\n"
            "2. 两肺散在渗出；两侧少量胸腔积液"
        )
        expected = (
            "转入前检查：\n"
            "1. CT上腹、下腹、盆腔平扫(组套) 2026-03-16 00:00:00\n"
            "腹盆CT平扫示：\n"
            "（1）胰腺炎伴胰周及腹盆腔渗出；部分胃壁增厚\n"
            "（2）肝囊肿；胆囊结石；胆囊炎\n"
            "（3）前列腺增大伴钙化灶\n"
            "2. 彩超(腹部脏器)(组合医嘱) 2026-03-18 15:38:26\n"
            "肝多发性囊肿；胰腺回声不均伴少许渗出\n"
            "3. 腹部（上腹下腹盆腔）卧位(X线组套) 2026-03-22 02:26:16\n"
            "（1）冠脉术后改变\n"
            "（2）两肺散在渗出；两侧少量胸腔积液"
        )
        self.assertEqual(tidy.normalize_pre_exam_hierarchy(text), expected)

    def test_keeps_lab_dash_bullets_unchanged(self):
        text = (
            "转入前检验：\n"
            "1. 血常规+超敏CRP(组套) 2026-03-15 01:26:30\n"
            "全血：\n"
            "- 嗜碱性粒细胞计数 0.001×10^9/L 正常\n"
            "- *白细胞计数 17.51×10^9/L 高"
        )
        self.assertEqual(tidy.normalize_pre_exam_hierarchy(text), text)

    def test_protects_no_timestamp_exam_by_keyword(self):
        text = (
            "转入前检查：\n"
            "1. 血常规+超敏CRP(组套) 2026-03-15 01:26:30\n"
            "全血：\n"
            "1. 白细胞计数 高\n"
            "2. 血红蛋白 低\n"
            "3. （血常规片段，无独立时间标签）"
        )
        expected = (
            "转入前检查：\n"
            "1. 血常规+超敏CRP(组套) 2026-03-15 01:26:30\n"
            "全血：\n"
            "（1）白细胞计数 高\n"
            "（2）血红蛋白 低\n"
            "3. （血常规片段，无独立时间标签）"
        )
        self.assertEqual(tidy.normalize_pre_exam_hierarchy(text), expected)

    def test_leaves_outside_sections_untouched(self):
        text = (
            "转入前经过：\n"
            "1. 影像学检查(CT)：胰腺炎，伴胰周及腹盆腔渗出；部分胃壁增厚；肝囊肿。\n"
            "转入ICU原因：\n"
            "1. 病情危重，氧合较差。"
        )
        self.assertEqual(tidy.normalize_pre_exam_hierarchy(text), text)

    def test_leaves_ambiguous_numbered_line_before_first_exam_unchanged(self):
        text = (
            "转入前检查：\n"
            "1. 无时间戳且无检查关键词的条目"
        )
        self.assertEqual(tidy.normalize_pre_exam_hierarchy(text), text)

    def test_renumbers_parenthesized_findings(self):
        text = (
            "转入前检验：\n"
            "1. 血常规+超敏CRP(组套) 2026-03-15 01:26:30\n"
            "（1）全血：嗜碱性粒细胞计数 正常\n"
            "2. 急诊生化全套 2026-03-15 01:35:04\n"
            "（1）血浆：尿素 7.8mmol/L\n"
            "（1）（截断片段，项目名及时间缺失）\n"
            "（1）血红蛋白 126g/L 低"
        )
        expected = (
            "转入前检验：\n"
            "1. 血常规+超敏CRP(组套) 2026-03-15 01:26:30\n"
            "（1）全血：嗜碱性粒细胞计数 正常\n"
            "2. 急诊生化全套 2026-03-15 01:35:04\n"
            "（1）血浆：尿素 7.8mmol/L\n"
            "（2）（截断片段，项目名及时间缺失）\n"
            "（3）血红蛋白 126g/L 低"
        )
        self.assertEqual(tidy.normalize_pre_exam_hierarchy(text), expected)

    def test_keeps_parenthesized_exam_line_with_timestamp(self):
        text = (
            "转入前检查：\n"
            "（1）CT上腹、下腹、盆腔平扫(组套) 2026-03-16 00:00:00\n"
            "1. 胰腺炎伴胰周及腹盆腔渗出"
        )
        expected = (
            "转入前检查：\n"
            "（1）CT上腹、下腹、盆腔平扫(组套) 2026-03-16 00:00:00\n"
            "（1）胰腺炎伴胰周及腹盆腔渗出"
        )
        self.assertEqual(tidy.normalize_pre_exam_hierarchy(text), expected)

    def test_finding_containing_enhance_does_not_reset_counter(self):
        text = (
            "转入前检查：\n"
            "1. CT上腹、下腹、盆腔平扫(组套) 2026-03-16 00:00:00\n"
            "1. 胰腺炎伴胰周及腹盆腔渗出；部分胃壁增厚\n"
            "2. 肝囊肿；胆囊结石；胆囊炎\n"
            "3. 左侧肾上腺增粗；双肾小囊肿\n"
            "4. 动脉粥样硬化；腹主动脉局部增宽，钙化内膜片内移，请结合增强检查\n"
            "5. 膀胱壁稍厚\n"
            "6. 前列腺增大伴钙化灶"
        )
        expected = (
            "转入前检查：\n"
            "1. CT上腹、下腹、盆腔平扫(组套) 2026-03-16 00:00:00\n"
            "（1）胰腺炎伴胰周及腹盆腔渗出；部分胃壁增厚\n"
            "（2）肝囊肿；胆囊结石；胆囊炎\n"
            "（3）左侧肾上腺增粗；双肾小囊肿\n"
            "（4）动脉粥样硬化；腹主动脉局部增宽，钙化内膜片内移，请结合增强检查\n"
            "（5）膀胱壁稍厚\n"
            "（6）前列腺增大伴钙化灶"
        )
        self.assertEqual(tidy.normalize_pre_exam_hierarchy(text), expected)

    def test_resets_sub_counter_per_exam(self):
        text = (
            "转入前检查：\n"
            "1. 彩超(腹部脏器) 2026-03-18 15:38:26\n"
            "1. 肝囊肿\n"
            "2. 胆囊结石\n"
            "2. 彩超(腹腔积液) 2026-03-18 15:39:12\n"
            "1. 腹盆腔未见明显积液"
        )
        expected = (
            "转入前检查：\n"
            "1. 彩超(腹部脏器) 2026-03-18 15:38:26\n"
            "（1）肝囊肿\n"
            "（2）胆囊结石\n"
            "2. 彩超(腹腔积液) 2026-03-18 15:39:12\n"
            "（1）腹盆腔未见明显积液"
        )
        self.assertEqual(tidy.normalize_pre_exam_hierarchy(text), expected)


if __name__ == "__main__":
    unittest.main()

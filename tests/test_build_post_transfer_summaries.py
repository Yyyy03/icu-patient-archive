import importlib.util
import sys
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

SCRIPT_PATH = SCRIPTS_DIR / "build_post_transfer_summaries.py"
SPEC = importlib.util.spec_from_file_location(
    "build_post_transfer_summaries", SCRIPT_PATH
)
pts = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pts)


class StripMedicationSectionsTests(unittest.TestCase):
    def test_removes_medication_label_and_bullets(self):
        text = (
            "【2026-03-16】\n"
            "医嘱/执行：\n"
            "- 当日持续/泵入（具体时间未记录）｜奥曲肽 0.6mg 泵入\n"
            "- 当日单次给药（具体时间未记录）｜呋塞米 20mg 静推\n"
            "检验异常：尿素 7.5mmol/L（高）\n"
            "查房(09:09)：患者自诉无腹痛\n"
        )
        expected = (
            "【2026-03-16】\n"
            "检验异常：尿素 7.5mmol/L（高）\n"
            "查房(09:09)：患者自诉无腹痛\n"
        )
        self.assertEqual(pts.strip_medication_sections(text), expected)

    def test_keeps_content_when_medication_is_last_section(self):
        text = (
            "【2026-03-16】\n"
            "查房(09:09)：腹软无压痛\n"
            "医嘱/执行：\n"
            "- 当日其他治疗（具体时间未记录）｜吸氧；心电监测\n"
        )
        expected = "【2026-03-16】\n查房(09:09)：腹软无压痛\n"
        self.assertEqual(pts.strip_medication_sections(text), expected)

    def test_returns_text_unchanged_without_medication_section(self):
        text = "【2026-03-16】\n查房(09:09)：腹软无压痛\n"
        self.assertEqual(pts.strip_medication_sections(text), text)


class NormalizeDailyLinesTests(unittest.TestCase):
    def test_merges_continuation_lines_into_previous_entry(self):
        text = (
            "好的，以下是整理结果：\n"
            "2026-03-16：腹痛缓解，无发热\n"
            "患者精神状态良好\n"
            "2026-03-16至2026-03-18：病情平稳\n"
            "（补充说明）\n"
        )
        expected = [
            "2026-03-16：腹痛缓解，无发热患者精神状态良好",
            "2026-03-16至2026-03-18：病情平稳（补充说明）",
        ]
        self.assertEqual(pts.normalize_daily_lines(text), expected)

    def test_drops_leading_noise_and_empty_lines(self):
        text = "\n\n前言\n2026-03-16：……\n\n2026-03-17：……\n\n"
        expected = ["2026-03-16：……", "2026-03-17：……"]
        self.assertEqual(pts.normalize_daily_lines(text), expected)

    def test_returns_empty_when_no_date_lines(self):
        self.assertEqual(pts.normalize_daily_lines("无有效内容"), [])

    def test_date_coverage_requires_every_source_date_once(self):
        rows = [
            {"date": "2026-03-16 00:00:00"},
            {"date": "2026-03-17 00:00:00"},
        ]
        self.assertEqual(
            pts.validate_daily_date_coverage(
                ["2026-03-16：危重", "2026-03-17：好转"], rows
            ),
            ["2026-03-16", "2026-03-17"],
        )
        with self.assertRaises(ValueError):
            pts.validate_daily_date_coverage(["2026-03-16：危重"], rows)

    def test_repaired_section_rejects_metadata_and_broken_text(self):
        with self.assertRaises(ValueError):
            pts.validate_repaired_section(
                ["2026-03-16：重点问题：腹腔感染。"],
                "病情发展趋势：病情稳定。",
                ["2026-03-16"],
            )
        with self.assertRaises(ValueError):
            pts.validate_repaired_section(
                ["2026-03-16：乳酸3.3mmol/L→4。"],
                "病情发展趋势：病情变化见逐日记录。",
                ["2026-03-16"],
            )
        with self.assertRaises(ValueError):
            pts.validate_repaired_section(
                ["2026-03-16：肌钙蛋白检测 2026-03-17 血浆:pH 7.47（高）。"],
                "病情发展趋势：病情变化见逐日记录。",
                ["2026-03-16"],
            )
        with self.assertRaises(ValueError):
            pts.validate_repaired_section(
                ["2026-03-16：1.脑内多发腔隙性脑梗死。"],
                "病情发展趋势：病情变化见逐日记录。",
                ["2026-03-16"],
            )
        with self.assertRaises(ValueError):
            pts.validate_repaired_section(
                ["2026-03-16：外出检查可能出现呼吸心跳骤停风险。"],
                "病情发展趋势：病情变化见逐日记录。",
                ["2026-03-16"],
            )

    def test_repaired_section_accepts_one_smooth_sentence_per_day(self):
        daily, trend = pts.validate_repaired_section(
            [
                "2026-03-16：患者神志清楚，盆腔双套管引流40ml；"
                "乳酸由3.3mmol/L升至4.5mmol/L。"
            ],
            "病情发展趋势：患者乳酸升高，继续接受ICU监护治疗。",
            ["2026-03-16"],
        )
        self.assertEqual(len(daily), 1)
        self.assertTrue(daily[0].endswith("。"))
        self.assertTrue(trend.startswith("病情发展趋势："))

    def test_repaired_section_accepts_complete_unitless_trend(self):
        daily, _ = pts.validate_repaired_section(
            ["2026-03-16：cTnI由1.3降至0.49后进一步降至0.22。"],
            "病情发展趋势：cTnI连续下降。",
            ["2026-03-16"],
        )
        self.assertEqual(len(daily), 1)

    def test_repaired_section_rejects_multiple_or_nonfinal_death_dates(self):
        with self.assertRaisesRegex(ValueError, "多个日期被写为死亡出科"):
            pts.validate_repaired_section(
                [
                    "2026-03-16：病情急剧恶化，死亡出科。",
                    "2026-03-17：病情急剧恶化，死亡出科。",
                ],
                "病情发展趋势：最终记录显示患者死亡出科。",
                ["2026-03-16", "2026-03-17"],
            )
        with self.assertRaisesRegex(ValueError, "死亡出科后仍存在后续每日记录"):
            pts.validate_repaired_section(
                [
                    "2026-03-16：病情急剧恶化，死亡出科。",
                    "2026-03-17：继续接受监护治疗。",
                ],
                "病情发展趋势：患者住院期间病情危重。",
                ["2026-03-16", "2026-03-17"],
            )


class LocalSummaryTests(unittest.TestCase):
    def test_build_digest_from_document_reuses_daily_sections(self):
        from docx import Document

        doc = Document()
        doc.add_heading("3.1 2026-03-16 每日档案", 2)
        doc.add_heading("医嘱/执行记录", 3)
        doc.add_paragraph("奥曲肽泵入")
        doc.add_heading("病程记录", 3)
        doc.add_paragraph("09:00 抢救记录：氧合下降，吸痰后好转。")
        doc.add_heading("检验异常摘要", 3)
        doc.add_paragraph("结构化重点（共2项）：Lac 4.2mmol/L（高危急）。")

        digest = pts.build_digest_from_document(doc)

        self.assertIn("【2026-03-16】", digest)
        self.assertIn("病程：09:00 抢救记录", digest)
        self.assertIn("检验异常：Lac 4.2", digest)
        self.assertNotIn("奥曲肽", digest)

    def test_extract_existing_nearest_transfer_exam(self):
        from docx import Document

        doc = Document()
        doc.add_heading("转入科室的问诊、体检及重要检查结果", 2)
        doc.add_paragraph(
            "护理单首组生命体征：……\n"
            "转出时最近记录：2026-03-18 查房记录：神志清，双肺呼吸音粗。\n"
            "重要检查结果：2026-03-18 CT：肺部感染。"
        )
        self.assertEqual(
            pts.extract_existing_nearest_transfer_exam(doc),
            "2026-03-18 查房记录：神志清，双肺呼吸音粗。",
        )

    def test_build_local_daily_lines_uses_each_date_and_ignores_order_lines(self):
        digest = (
            "【2026-03-16】\n"
            "医嘱/执行：\n- 奥曲肽泵入\n"
            "检验异常：乳酸 4.2mmol/L（高危急）；钠离子 132mmol/L（低）\n"
            "【2026-03-17】\n"
            "查房(09:00)：问题：呼吸衰竭：拔除气管插管后改高流量吸氧；计划：观察\n"
        )

        lines = pts.build_local_daily_lines(digest)

        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("2026-03-16："))
        self.assertIn("乳酸", lines[0])
        self.assertNotIn("奥曲肽", lines[0])
        self.assertIn("拔除气管插管", lines[1])

    def test_build_local_trend_matches_template_position_and_label(self):
        lines = [
            "2026-03-16：气管插管机械通气。",
            "2026-03-17：拔管后改高流量吸氧，氧合改善。",
        ]
        trend = pts.build_local_trend(lines, [])
        self.assertTrue(trend.startswith("病情发展趋势："))
        self.assertIn("2026-03-16", trend)
        self.assertIn("2026-03-17", trend)
        self.assertNotIn("主要节点为", trend)

    def test_round_summary_removes_problem_and_doctor_metadata(self):
        result = pts._round_summary(
            "查房(记录)：问题：冯访梅主治医师查房记录 日期 2025-10-18 "
            "重点问题：循环不稳定：血压76/47mmHg，神志清；计划：观察"
        )
        self.assertIn("血压76/47mmHg", result)
        self.assertNotIn("冯访梅", result)
        self.assertNotIn("重点问题", result)

    def test_round_summary_drops_diagnosis_only_problem_list(self):
        result = pts._round_summary(
            "查房(记录)：问题：重点问题：1、脑内多发腔隙性脑梗死；计划：观察"
        )
        self.assertEqual(result, "")

    def test_round_summary_keeps_observations_before_dated_lab_payload(self):
        result = pts._round_summary(
            "查房(记录)：问题：重点问题：吸入性肺炎/呼吸衰竭："
            "机械通气，FiO2 30%；肾功能不全：2025-05-13 11:24 "
            "[组套]肾功能：肌酐192μmol/L↑；感染性休克：四肢暖，"
            "无花斑，血压112-151/57-83mmHg，尿量50-150ml/h；计划：观察"
        )
        self.assertIn("机械通气", result)
        self.assertIn("FiO2 30%", result)
        self.assertIn("血压112-151/57-83mmHg", result)
        self.assertNotIn("2025-05-13", result)
        self.assertNotIn("组套", result)

    def test_local_daily_line_does_not_fall_back_when_round_has_observation(self):
        digest = (
            "【2025-05-15】\n"
            "查房(记录)：问题：重点问题：吸入性肺炎/呼吸衰竭："
            "机械通气，FiO2 30%；肾功能不全：2025-05-13 11:24 "
            "[组套]肾功能：肌酐192μmol/L↑；感染性休克：四肢暖，"
            "血压112-151/57-83mmHg，尿量50-150ml/h；计划：\n"
        )
        line = pts.build_local_daily_lines(digest)[0]
        self.assertIn("机械通气", line)
        self.assertNotIn("主要为治疗医嘱", line)

    def test_round_summary_ignores_routine_treatment_plan_paragraph(self):
        result = pts._round_summary(
            "查房(记录)：问题：诊疗计划：继续抗感染及气道管理，"
            "监测氧合和感染指标；计划："
        )
        self.assertEqual(result, "")

    def test_round_summary_drops_invalid_lactate_unit_but_keeps_other_fact(self):
        result = pts._round_summary(
            "查房(记录)：问题：重点问题：呼吸衰竭：Tmax 36.7℃，"
            "听诊双肺呼吸音粗；循环：灌注Lac:3.5s，继续关注；计划："
        )
        self.assertIn("Tmax 36.7℃", result)
        self.assertNotIn("Lac", result)

    def test_round_summary_drops_unclear_culture_acronym(self):
        result = pts._round_summary(
            "查房(记录)：问题：重点问题：泌尿道感染：Tmax37.9℃，"
            "肾造瘘管引流300ml，肾造瘘引流液培养：CRK；"
            "感染性休克：患者神志清，四肢暖，无花斑；计划："
        )
        self.assertIn("Tmax37.9℃", result)
        self.assertIn("引流300ml", result)
        self.assertNotIn("CRK", result)

    def test_progress_summary_drops_vague_change_label(self):
        self.assertEqual(pts._progress_event_summary("病程：病情变化或加重"), "")

    def test_death_risk_is_not_treated_as_confirmed_death(self):
        result = pts._progress_event_summary(
            "病程：患者病情危重，随时有呼吸心跳骤停、甚至死亡风险，"
            "已向家属告知相关风险。"
        )
        self.assertNotIn("死亡出科", result)
        self.assertFalse(pts._has_confirmed_death("甚至死亡风险"))

    def test_confirmed_death_record_is_kept(self):
        result = pts._progress_event_summary(
            "病程：10:35 死亡记录：患者抢救无效，10:35宣布临床死亡。"
        )
        self.assertEqual(result, "病情急剧恶化，于10:35死亡出科")

    def test_nonfinal_death_event_is_removed_when_later_daily_records_exist(self):
        digest = (
            "【2026-05-21】\n"
            "病程：10:35 死亡记录：患者抢救无效，10:35宣布临床死亡。\n"
            "检验异常：乳酸 6.2mmol/L（高危急）\n"
            "【2026-05-22】\n"
            "查房(09:00)：问题：患者神志清楚，继续接受监护治疗；计划：观察\n"
        )

        lines = pts.build_local_daily_lines(digest)

        self.assertEqual(len(lines), 2)
        self.assertNotIn("死亡", lines[0])
        self.assertIn("乳酸", lines[0])

    def test_final_death_event_is_preserved(self):
        digest = (
            "【2026-05-21】\n"
            "查房(09:00)：问题：患者病情危重；计划：观察\n"
            "【2026-05-22】\n"
            "病程：10:35 死亡记录：患者抢救无效，10:35宣布临床死亡。\n"
        )

        lines = pts.build_local_daily_lines(digest)

        self.assertNotIn("死亡", lines[0])
        self.assertIn("于10:35死亡出科", lines[1])

    def test_abandoning_treatment_for_discharge_is_not_death(self):
        result = pts._progress_event_summary(
            "病程：患者病情危重，家属商议后放弃治疗，要求出院，"
            "已告知转运途中存在死亡风险，家属签字出院。"
        )
        self.assertEqual(result, "病情危重，家属放弃继续治疗并要求出院")
        self.assertNotIn("死亡", result)

    def test_transfer_record_uses_source_and_destination_departments(self):
        result = pts._progress_event_summary(
            "病程：21:06 转出记录：转出科室 消化科一 转入科室 重症医学三 "
            "入院情况 患者因反复便血入院。"
        )
        self.assertEqual(result, "由消化科一转入ICU")

    def test_single_systolic_monitor_value_does_not_borrow_diastolic_value(self):
        result = pts._critical_monitor_summary(
            [
                "监测变化：有创收缩压 mmHg：收缩压异常（07:00 86）；"
                "有创舒张压 mmHg：舒张压异常（最低 07:00 47，最高 09:00 59）。"
            ]
        )
        self.assertEqual(result, "血压最低86/47mmHg")

    def test_blood_pressure_values_at_different_times_are_not_combined(self):
        result = pts._critical_monitor_summary(
            [
                "监测变化：有创收缩压 mmHg：收缩压异常（最低 07:00 86，最高 09:00 110）；"
                "有创舒张压 mmHg：舒张压异常（最低 08:00 47，最高 09:00 59）。"
            ]
        )
        self.assertEqual(result, "收缩压最低86mmHg")

    def test_short_stay_trend_keeps_all_meaningful_dates_and_discharge(self):
        lines = [
            "2025-09-10：由消化科一转入ICU；接受有创机械通气。",
            "2025-09-11：血红蛋白量52g/L；钠离子151.5mmol/L（高）。",
            "2025-09-12：继续止血并纠正贫血；血红蛋白浓度5.9g/dL（低）。",
            "2025-09-13：血压最低89/49mmHg。",
            "2025-09-14：持续消化道出血并伴重度贫血，病情危重；血压最低86/47mmHg。",
            "2025-09-15：病情危重，家属放弃继续治疗并要求出院；Lac 10.7mmol/L（高危急）。",
        ]
        trend = pts.build_local_trend(lines, [])
        for date in ("2025-09-10", "2025-09-12", "2025-09-14", "2025-09-15"):
            self.assertIn(date, trend)
        self.assertIn("放弃继续治疗并要求出院", trend)
        self.assertNotIn("死亡出科", trend)

    def test_key_lab_summary_drops_embedded_date_metadata(self):
        value = pts._key_lab_summary(
            "检验异常：22:48 钾离子 2.56mmol/L（低危急）；"
            "22:49 肌钙蛋白测定 2026-03-17 02:56 静脉血:pH 7.47（高）"
        )
        self.assertIn("钾离子", value)
        self.assertNotIn("2026-03-17", value)

    def test_clean_summary_drops_problem_list_cross_date_and_risk_fragments(self):
        value = pts._clean_summary_item(
            "1.复合性溃疡、腹腔感染；"
            "2025-07-24颅脑CT平扫：枕骨骨折；"
            "外出检查可能出现呼吸心跳骤停等风险；"
            "浅昏迷，GCS评分E4VTM2"
        )
        self.assertEqual(value, "浅昏迷，GCS评分E4VTM2")

    def test_clean_summary_drops_analyte_free_measurement(self):
        self.assertEqual(pts._clean_summary_item("0.0230ng/mL"), "")

    def test_clean_summary_normalizes_lab_and_imaging_group_labels(self):
        value = pts._clean_summary_item(
            "12 血气分析组套(ICU)：pH:7.469；"
            "07 [(江北)床旁胸片正位(X线组套)]:1、两肺多发渗出"
        )
        self.assertIn("血气分析示pH 7.469", value)
        self.assertIn("床旁胸片正位：1、两肺多发渗出", value)
        self.assertNotIn("组套", value)

    def test_clean_summary_normalizes_cardiac_and_lactate_panel_labels(self):
        cardiac = pts._clean_summary_item(
            "心梗定量测定(心内二组套)：TnI:0.011ng/mL"
        )
        blood_gas = pts._clean_summary_item(
            "血气分析+血浆乳酸(ICU组套)：pCO2:54.3mmHg↑"
        )

        self.assertEqual(cardiac, "TnI 0.011ng/mL")
        self.assertEqual(blood_gas, "血气分析示pCO2 54.3mmHg↑")
        self.assertNotIn("组套", cardiac + blood_gas)
        self.assertNotIn("血浆", cardiac + blood_gas)

    def test_clean_summary_removes_orphan_measurement_prefix(self):
        value = pts._clean_summary_item(
            "68g/L，考虑不排除血肿处活动性出血可能；"
            "08:47 超敏C反应蛋白 95.10mg/L（高）"
        )
        self.assertIn("考虑血肿处活动性出血可能", value)
        self.assertNotIn("68g/L", value)

    def test_split_transfer_exam_record_preserves_problem_numbers(self):
        lines = pts.split_transfer_exam_record(
            "2026-03-18 09:00 查房记录：主要问题：1. 呼吸衰竭：高流量吸氧。"
            "3. 急性肾损伤：尿量减少。"
        )
        self.assertIn("1. 呼吸衰竭：", lines)
        self.assertIn("3. 急性肾损伤：", lines)
        self.assertNotIn("2. 急性肾损伤：", lines)


class AssembleSectionTests(unittest.TestCase):
    def test_joins_daily_lines_and_trend(self):
        daily = ["2026-03-16：……", "2026-03-20至2026-03-22：……"]
        trend = "病情发展趋势：患者整体好转。"
        expected = (
            "2026-03-16：……\n"
            "2026-03-20至2026-03-22：……\n"
            "病情发展趋势：患者整体好转。"
        )
        self.assertEqual(pts.assemble_section(daily, trend), expected)

    def test_prepends_trend_label_if_missing(self):
        daily = ["2026-03-16：……"]
        trend = "患者整体好转。"
        expected = "2026-03-16：……\n病情发展趋势：患者整体好转。"
        self.assertEqual(pts.assemble_section(daily, trend), expected)

    def test_no_trend_keeps_daily_lines_only(self):
        daily = ["2026-03-16：……"]
        self.assertEqual(pts.assemble_section(daily, ""), "2026-03-16：……")


class ReplacePostTransferSectionTests(unittest.TestCase):
    def _make_doc(self):
        from docx import Document

        doc = Document()
        doc.add_heading("5. 病情发展摘要", 1)
        doc.add_heading("转入前病情及转入原因", 2)
        doc.add_paragraph("转入前内容")
        doc.add_heading("转入后病情", 2)
        doc.add_paragraph("旧内容一")
        doc.add_paragraph("旧内容二")
        doc.add_heading("转入科室的问诊、体检及重要检查结果", 2)
        doc.add_paragraph("问诊内容")
        return doc

    def test_replaces_only_post_transfer_content(self):
        doc = self._make_doc()
        new_lines = ["2026-03-16：……", "2026-03-17：……", "病情发展趋势：……"]
        self.assertTrue(pts.replace_post_transfer_section(doc, new_lines))
        texts = [p.text for p in doc.paragraphs]
        self.assertNotIn("旧内容一", texts)
        self.assertNotIn("旧内容二", texts)
        self.assertIn("转入前内容", texts)
        self.assertIn("问诊内容", texts)
        idx = texts.index("转入后病情")
        self.assertEqual(texts[idx + 1 : idx + 1 + len(new_lines)], new_lines)

    def test_drops_empty_lines_when_inserting(self):
        doc = self._make_doc()
        new_lines = ["2026-03-16：……", "", "病情发展趋势：……"]
        self.assertTrue(pts.replace_post_transfer_section(doc, new_lines))
        texts = [p.text for p in doc.paragraphs]
        self.assertNotIn("", texts)

    def test_returns_false_when_heading_missing(self):
        from docx import Document

        doc = Document()
        doc.add_heading("5. 病情发展摘要", 1)
        doc.add_paragraph("没有转入后病情标题")
        self.assertFalse(pts.replace_post_transfer_section(doc, ["a"]))
        self.assertEqual([p.text for p in doc.paragraphs], ["5. 病情发展摘要", "没有转入后病情标题"])


class NormalizeExamLinesTests(unittest.TestCase):
    def test_drops_preface_keeps_exam_lines(self):
        text = (
            "好的，以下是重要检查结果：\n"
            "2026-03-16 CT全腹部平扫：胰腺炎伴胰周渗出\n"
            "2026-03-17 血气分析：pH 7.42\n"
        )
        expected = [
            "2026-03-16 CT全腹部平扫：胰腺炎伴胰周渗出",
            "2026-03-17 血气分析：pH 7.42",
        ]
        self.assertEqual(pts.normalize_exam_lines(text), expected)

    def test_merges_continuation_lines_into_dated_exam(self):
        text = (
            "2026-04-22 腹盆CT增强：\n"
            "胰周多发渗出及坏死物积聚\n"
            "2026-05-26 心电图：窦性心动过速\n"
        )
        expected = [
            "2026-04-22 腹盆CT增强：胰周多发渗出及坏死物积聚",
            "2026-05-26 心电图：窦性心动过速",
        ]
        self.assertEqual(pts.normalize_exam_lines(text), expected)

    def test_returns_empty_when_no_date_lines(self):
        self.assertEqual(pts.normalize_exam_lines("无有效内容"), [])


class ReplaceExamResultsTests(unittest.TestCase):
    def _make_doc(self):
        from docx import Document

        doc = Document()
        doc.add_heading("5. 病情发展摘要", 1)
        doc.add_heading("转入科室的问诊、体检及重要检查结果", 2)
        doc.add_paragraph("护理单首组生命体征：……")
        doc.add_paragraph("转入/转出时问诊、查体及关键检验摘要：")
        doc.add_paragraph("转出时最近记录：")
        doc.add_paragraph("查房内容")
        doc.add_paragraph("重要检查结果：")
        doc.add_paragraph("1. 2026-03-16 转出记录：")
        doc.add_paragraph("转出内容")
        doc.add_paragraph("2026-05-28 死亡记录：")
        doc.add_paragraph("死亡内容")
        return doc

    def test_replaces_only_exam_results_content(self):
        doc = self._make_doc()
        new_lines = ["2026-03-16 CT：胰腺炎伴胰周渗出", "2026-05-26 心电图：窦性心动过速"]
        self.assertTrue(pts.replace_exam_results(doc, new_lines))
        texts = [p.text for p in doc.paragraphs]
        self.assertNotIn("1. 2026-03-16 转出记录：", texts)
        self.assertNotIn("转出内容", texts)
        self.assertNotIn("死亡记录", texts)
        self.assertNotIn("死亡内容", texts)
        self.assertIn("护理单首组生命体征：……", texts)
        self.assertIn("转出时最近记录：", texts)
        self.assertIn("查房内容", texts)
        idx = texts.index("重要检查结果：")
        self.assertEqual(texts[idx + 1 : idx + 1 + len(new_lines)], new_lines)

    def test_replaces_to_end_of_document_when_no_next_heading(self):
        from docx import Document

        doc = Document()
        doc.add_heading("转入科室的问诊、体检及重要检查结果", 2)
        doc.add_paragraph("重要检查结果：")
        doc.add_paragraph("旧内容")
        self.assertTrue(pts.replace_exam_results(doc, ["2026-03-16 CT：……"]))
        texts = [p.text for p in doc.paragraphs]
        self.assertIn("2026-03-16 CT：……", texts)
        self.assertNotIn("旧内容", texts)

    def test_preserves_next_heading_section(self):
        from docx import Document

        doc = Document()
        doc.add_heading("转入科室的问诊、体检及重要检查结果", 2)
        doc.add_paragraph("重要检查结果：")
        doc.add_paragraph("旧内容")
        doc.add_heading("6. 住院费用情况", 1)
        doc.add_paragraph("费用内容")
        self.assertTrue(pts.replace_exam_results(doc, ["2026-03-16 CT：……"]))
        texts = [p.text for p in doc.paragraphs]
        self.assertIn("6. 住院费用情况", texts)
        self.assertIn("费用内容", texts)

    def test_adds_label_when_transfer_section_exists(self):
        from docx import Document

        doc = Document()
        doc.add_heading("转入科室的问诊、体检及重要检查结果", 2)
        doc.add_paragraph("没有重要检查结果标签")
        self.assertTrue(pts.replace_exam_results(doc, ["a"]))
        self.assertEqual(
            [p.text for p in doc.paragraphs],
            [
                "转入科室的问诊、体检及重要检查结果",
                "没有重要检查结果标签",
                "重要检查结果：",
                "a",
            ],
        )


if __name__ == "__main__":
    unittest.main()

import importlib.util
import tempfile
import unittest
from pathlib import Path

from docx import Document


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "build_patient_archive.py"
SPEC = importlib.util.spec_from_file_location("build_patient_archive", SCRIPT_PATH)
archive = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(archive)

VALIDATOR_PATH = Path(__file__).resolve().parents[1] / "scripts" / "validate_patient_archives.py"
VALIDATOR_SPEC = importlib.util.spec_from_file_location("validate_patient_archives", VALIDATOR_PATH)
validator = importlib.util.module_from_spec(VALIDATOR_SPEC)
VALIDATOR_SPEC.loader.exec_module(validator)


class SameDayMergeTests(unittest.TestCase):
    def test_merges_duplicate_source_rows_into_one_calendar_day(self):
        rows = [
            {
                "date": "2025-04-17 00:00:00",
                "info_id": "926",
                "patient_info": "患者信息：姓名：余益勤",
                "checkout": "###检验:血常规 2025-04-17 08:26:01 全血:血红蛋白量 67g/L 低",
                "doctor_advice": "###医嘱：异甘草酸镁注射液 20ml 静滴",
            },
            {
                "date": "2025-04-17 00:00:00",
                "info_id": "946",
                "patient_info": "患者信息：姓名：余益勤",
                "checkout": "###检验:血常规 2025-04-17 08:26:01 全血:血红蛋白量 67g/L 低",
                "doctor_advice": "###医嘱：经纤支镜肺泡灌洗诊疗术 1",
            },
        ]

        merged = archive.merge_post_rows_by_date(rows)

        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["_source_row_count"], 2)
        self.assertEqual(merged[0]["_source_info_ids"], ["926", "946"])
        self.assertEqual(merged[0]["checkout"].count("血红蛋白量"), 1)
        self.assertIn("异甘草酸镁", merged[0]["doctor_advice"])
        self.assertIn("肺泡灌洗", merged[0]["doctor_advice"])

    def test_validator_rejects_duplicate_daily_section_dates(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "duplicate.docx"
            doc = Document()
            doc.add_table(rows=1, cols=1)
            doc.add_paragraph("3.1 2025-04-17 每日档案")
            doc.add_paragraph("3.2 2025-04-17 每日档案")
            doc.save(path)

            issues = validator.validate_docx(path, expected_days=1)

        self.assertIn("duplicate daily section date: 2025-04-17", issues)
        self.assertIn("daily section count mismatch: expected=1, actual=2", issues)

    def test_validator_rejects_encoded_binary_payload(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "encoded.docx"
            doc = Document()
            doc.add_table(rows=1, cols=1)
            doc.add_paragraph("JVBERi0xLjQK" + ("Q29kZXhQREZQYXlsb2Fk" * 20))
            doc.save(path)

            issues = validator.validate_docx(path, expected_days=0)

        self.assertIn("encoded binary payload present", issues)


class PreAdmissionMergeTests(unittest.TestCase):
    def test_collapses_duplicate_empty_pre_rows_and_removes_header_only_value(self):
        rows = [
            {
                "pre_info_id": value,
                "patient_id": "ZY000000000001",
                "pre_summary": "无相关检验、检查、手术及病理记录。",
                "pre_check": "检验:",
            }
            for value in ("1377", "1428", "1606", "1784")
        ]

        merged = archive.merge_pre_rows(rows)

        self.assertEqual(merged["_source_row_count"], 4)
        self.assertEqual(merged["_source_info_ids"], ["1377", "1428", "1606", "1784"])
        self.assertEqual(merged["pre_check"], "")
        self.assertFalse(merged["_has_effective_content"])
        self.assertEqual(
            merged["pre_summary"],
            "无相关检验、检查、手术及病理记录。",
        )

    def test_merges_distinct_pre_content_once_and_drops_empty_summary_placeholder(self):
        rows = [
            {
                "pre_info_id": "1",
                "patient_id": "P1",
                "pre_summary": "无相关检验、检查、手术及病理记录。",
                "pre_check": "检验:",
            },
            {
                "pre_info_id": "2",
                "patient_id": "P1",
                "pre_summary": "入科前存在贫血。",
                "pre_check": "检验:血红蛋白 80g/L 低",
            },
        ]

        merged = archive.merge_pre_rows(rows)

        self.assertTrue(merged["_has_effective_content"])
        self.assertEqual(merged["pre_summary"], "入科前存在贫血。")
        self.assertEqual(merged["pre_check"], "血红蛋白 80g/L 低")

    def test_selects_one_complete_summary_instead_of_joining_near_duplicates(self):
        rows = [
            {
                "pre_info_id": "1",
                "patient_id": "P1",
                "pre_summary": "关键信息总结\n**检验：**- 血红蛋白偏低。",
            },
            {
                "pre_info_id": "2",
                "patient_id": "P1",
                "pre_summary": (
                    "关键信息总结\n**检验：**- 血红蛋白偏低；"
                    "**检查：**- 2026-03-24 头颅CT提示脑出血。"
                ),
            },
        ]

        merged = archive.merge_pre_rows(rows)

        self.assertEqual(merged["pre_summary"].count("血红蛋白偏低"), 1)
        self.assertIn("2026-03-24", merged["pre_summary"])
        self.assertNotIn("**", merged["pre_summary"])
        self.assertNotIn("关键信息总结", merged["pre_summary"])
        self.assertLessEqual(len(merged["pre_summary"]), 900)

    def test_document_renders_empty_pre_group_as_one_sentence(self):
        pre_rows = [
            {
                "pre_info_id": value,
                "patient_id": "P1",
                "pre_summary": "无相关检验、检查、手术及病理记录。",
                "pre_check": "检验:",
            }
            for value in ("1", "2", "3", "4")
        ]
        post_rows = [
            {
                "patient_id": "P1",
                "date": "2025-12-27 00:00:00",
                "patient_info": "患者信息：姓名：测试患者，性别：男，年龄：60岁",
            }
        ]

        with tempfile.TemporaryDirectory() as temp_dir:
            path, _ = archive.build_document_from_rows(
                "P1",
                pre_rows,
                post_rows,
                Path(temp_dir),
            )
            texts = [paragraph.text for paragraph in Document(path).paragraphs]

        self.assertEqual(
            texts.count("无相关检验、检查、手术及病理记录。"),
            1,
        )
        self.assertNotIn("2.1 入科前摘要", texts)
        self.assertNotIn("2.2 入科前检验/检查/手术/病理", texts)
        self.assertNotIn("检验:", texts)

    def test_document_omits_missing_pre_detail_fields(self):
        pre_rows = [
            {
                "pre_info_id": "1",
                "patient_id": "P1",
                "pre_summary": "入科前头颅CT提示脑出血。",
                "pre_exams": "检查:头颅CT提示脑出血。",
            }
        ]
        post_rows = [
            {
                "patient_id": "P1",
                "date": "2025-12-27 00:00:00",
                "patient_info": "患者信息：姓名：测试患者，性别：男，年龄：60岁",
            }
        ]

        with tempfile.TemporaryDirectory() as temp_dir:
            path, _ = archive.build_document_from_rows(
                "P1",
                pre_rows,
                post_rows,
                Path(temp_dir),
            )
            texts = [paragraph.text for paragraph in Document(path).paragraphs]

        self.assertIn("入科前检查", texts)
        self.assertNotIn("入科前检验", texts)
        self.assertNotIn("入科前手术记录", texts)
        self.assertNotIn("入科前病理记录", texts)


class ConciseClinicalSummaryTests(unittest.TestCase):
    def test_lab_trends_never_join_specimens_assays_or_units(self):
        groups = archive.parse_lab_groups(
            "血气 2026-10-22 09:00:00 动脉血:pH 7.48 高;氧分压 154mmHg 高;"
            "血气 2026-10-22 14:00:00 静脉血:pH 7.35 低;氧分压 42mmHg 低;"
            "尿常规 2026-10-22 15:00:00 尿:pH 8.5 高;"
            "血气 2026-10-22 16:00:00 动脉血:血红蛋白 9g/dL 低;"
            "血常规 2026-10-22 17:00:00 全血:血红蛋白 79g/L 低;"
            "血气 2026-10-22 18:00:00 动脉血:血红蛋白 85g/L 低;"
            "另一测法 2026-10-22 19:00:00 动脉血:血红蛋白 86g/L 低;"
        )
        rows = archive.abnormal_lab_groups(groups, {})
        self.assertTrue(all(x["trend"] == "本样本内首次记录" for r in rows for x in r["abnormal_items"]))
        summaries, omitted = archive.summarize_abnormal_lab_items(rows, max_items=20)
        text = "；".join(summaries)
        self.assertEqual(omitted, 0)
        self.assertIn("动脉血·血气", text)
        self.assertIn("静脉血·血气", text)
        self.assertIn("尿·尿常规", text)
        self.assertNotIn("→", text)
        self.assertIn("79g/L", text)
        self.assertIn("9g/dL", text)
        self.assertIn("85g/L", text)
        self.assertIn("86g/L", text)

    def test_lab_summary_keeps_middle_critical_peak(self):
        groups = archive.parse_lab_groups(
            "血气 2026-10-22 07:00:00 动脉血:Lac 2.7mmol/L 高;"
            "血气 2026-10-22 14:00:00 动脉血:Lac 5.1mmol/L 高危急;"
            "血气 2026-10-22 21:00:00 动脉血:Lac 3.5mmol/L 高;"
        )
        summaries, _ = archive.summarize_abnormal_lab_items(archive.abnormal_lab_groups(groups, {}))
        self.assertEqual(len(summaries), 1)
        self.assertIn("5.1mmol/L（14:00，高危急）", summaries[0])
        self.assertIn("2.7mmol/L", summaries[0])
        self.assertIn("3.5mmol/L", summaries[0])

    def test_lab_parser_keeps_digit_in_pco2_name(self):
        parsed = archive.item_name_value_status("pCO2 34.3mmHg 低")

        self.assertEqual(parsed["name"], "pCO2")
        self.assertEqual(parsed["value"], "34.3mmHg")

    def test_lab_summary_prioritizes_critical_and_omits_minor_items(self):
        abnormal_groups = [
            {
                "abnormal_items": [
                    {
                        "name": "红细胞分布宽度-CV",
                        "value": "14.9%",
                        "status": "高",
                        "time": "2025-04-17 08:26:01",
                    },
                    {
                        "name": "血红蛋白量",
                        "value": "67g/L",
                        "status": "低危急",
                        "time": "2025-04-17 08:26:01",
                    },
                    {
                        "name": "C反应蛋白",
                        "value": "84mg/L",
                        "status": "高",
                        "time": "2025-04-17 08:26:01",
                    },
                ]
            }
        ]

        summaries, omitted = archive.summarize_abnormal_lab_items(
            abnormal_groups,
            max_items=2,
        )
        text = "；".join(summaries)

        self.assertIn("血红蛋白量", text)
        self.assertIn("C反应蛋白", text)
        self.assertNotIn("分布宽度", text)
        self.assertEqual(omitted, 1)

    def test_extracts_only_lab_focus_from_existing_llm_summary(self):
        summary = (
            "患者继续机械通气，血压平稳。"
            "实验室检查提示中度贫血，D-二聚体升高。"
            "继续加强伤口换药。"
        )

        focus = archive.extract_llm_focus(summary, archive.LAB_LLM_KEYWORDS)

        self.assertIn("中度贫血", focus)
        self.assertNotIn("伤口换药", focus)

    def test_monitor_series_and_findings_are_condensed(self):
        raw = (
            "###监测:体温 ℃，08:00 38.0,09:00 39.0;"
            "体温 ℃，08:00 38.0,10:00 38.5;"
            "血氧饱和度 %，08:00 90,09:00 88;"
        )

        series, findings = archive.monitor_findings(raw)
        summaries, omitted = archive.summarize_monitor_findings(findings, max_items=1)

        self.assertEqual(len(series), 2)
        self.assertEqual(len(summaries), 1)
        self.assertIn("血氧饱和度", summaries[0])
        self.assertEqual(omitted, 1)


class DailyProgressSummaryTests(unittest.TestCase):
    def test_excludes_encoded_pdf_from_unstructured_fallback(self):
        raw_text = (
            "ProcessRecord-副主任医师查房记录:"
            "JVBERi0xLjQK"
            + ("Q29kZXhQREZQYXlsb2Fk" * 20)
        )

        summary = archive.build_daily_progress_summary(
            raw_text,
            "2025-10-23",
        )

        self.assertEqual(summary, "")

    def test_global_cleaner_removes_consent_clause_and_embedded_null(self):
        raw = "术前已备皮；家属表示理解并签署知情同意书。继续监测。颅内血肿清除术null。"

        cleaned = archive.clean_label_text(raw)

        self.assertEqual(cleaned, "术前已备皮；继续监测。颅内血肿清除术。")

    def test_excludes_consent_null_and_metadata(self):
        raw = """知情同意书-2026/03/24 21:29:18授权委托书:不应出现在档案中。
病程记录-2026/03/24 21:44:20首次病程记录:null。
病程记录-2026/03/24 21:44:20首次病程记录:患者朱孝田，男，63岁，因“车祸伤致意识不清2小时”急诊入院。。
病程记录-2026/03/24 21:44:20首次病程记录:2026-03-24 21:43。
病程记录-2026/03/24 21:44:20首次病程记录:西医诊断：
1.左创伤性硬膜下出血2.创伤性脑疝。"""

        summary = archive.build_daily_progress_summary(raw, "2026-03-24")

        self.assertIn("车祸伤致意识不清2小时", summary)
        self.assertIn("左创伤性硬膜下出血", summary)
        self.assertNotIn("知情同意书", summary)
        self.assertNotIn("授权委托书", summary)
        self.assertNotIn("null", summary.lower())
        self.assertNotIn("2026-03-24 21:43", summary)
        self.assertNotIn("\n", summary)
        self.assertLessEqual(len(summary), 420)

    def test_keeps_only_requested_date_and_deduplicates_values(self):
        raw = """病程记录-2026/03/24 23:10:00抢救记录:患者血压下降，给予升压药后恢复稳定。
病程记录-2026/03/24 23:10:00抢救记录:患者血压下降，给予升压药后恢复稳定。
病程记录-2026/03/25 00:10:00病程记录:患者出现发热，复查感染指标。"""

        summary = archive.build_daily_progress_summary(raw, "2026-03-24")

        self.assertEqual(summary.count("患者血压下降"), 1)
        self.assertNotIn("患者出现发热", summary)

    def test_consent_body_is_not_attached_to_previous_record(self):
        raw = """手术相关记录-2026/03/24 21:22:16手术前小结:颅内血肿清除术。
知情同意书-2026/03/24 21:37:40医患沟通记录:同意书首句。该正文不应挂到手术记录。患者病情危重。
病程记录-2026/03/24 21:44:20首次病程记录:患者因车祸伤后昏迷入院，诊断创伤性硬膜下出血。"""

        summary = archive.build_daily_progress_summary(raw, "2026-03-24")

        self.assertIn("创伤性硬膜下出血", summary)
        self.assertNotIn("该正文不应挂到手术记录", summary)

    def test_returns_empty_when_no_record_matches_the_day(self):
        raw = "病程记录-2026/04/02 08:00:00病程记录:患者病情稳定，继续观察。"

        summary = archive.build_daily_progress_summary(raw, "2026-04-01")

        self.assertEqual(summary, "")

    def test_does_not_select_admission_form_when_progress_exists(self):
        raw = """病程记录-2026/03/24 21:44:20首次病程记录:患者因车祸伤后昏迷入院，诊断创伤性硬膜下出血。
入院记录-2026/03/24 21:54:46专病病历:体温 ℃ 脉搏 次/分 呼吸 次/分 血压 mmHg 一般状况 发育 营养 面容及表情 配合检查 皮肤黏膜 颜色 弹性 皮疹 皮下出血 分布及特点。"""

        summary = archive.build_daily_progress_summary(raw, "2026-03-24")

        self.assertIn("创伤性硬膜下出血", summary)
        self.assertNotIn("一般状况", summary)

    def test_excludes_rounds_already_rendered_in_dedicated_section(self):
        raw = """病程记录-2026/03/29 12:48:00副主任医师查房记录:患者入院D6天，入科D5天，目前存在问题：颅脑损伤术后，继续镇痛镇静。
病程记录-2026/03/29 22:41:00抢救记录:1.左创伤性硬膜下出血。患者出现室性三联律，补钾后恢复窦律，抢救成功。黄丽丽副主任医师。"""

        summary = archive.build_daily_progress_summary(raw, "2026-03-29")

        self.assertIn("室性三联律", summary)
        self.assertIn("抢救成功", summary)
        self.assertNotIn("患者入院D6天", summary)
        self.assertNotIn("查房记录", summary)
        self.assertNotIn("左创伤性硬膜下出血", summary)
        self.assertNotIn("黄丽丽", summary)


class DailyOrderTimelineTests(unittest.TestCase):
    def test_drain_care_does_not_invent_anatomical_site(self):
        for order in (
            "颈部伤口1号引流管护理 1;颈部伤口2号引流管护理 1;",
            "腹腔引流管护理 1;",
            "引流管护理 1;",
        ):
            with self.subTest(order=order):
                text = "\n".join(archive.build_daily_order_timeline(
                    order, "", "2026-10-20",
                ))
                self.assertIn("引流管护理", text)
                self.assertNotIn("头部", text)

    def test_uses_real_procedure_time_and_removes_noise(self):
        orders = """###医嘱：(集采)盐酸肾上腺素注射液 1mg 局部注射;
***气管切开术 1;
(集采7)盐酸利多卡因注射液 0.2g 局部麻醉;
经皮气管切开插管（SCW-6.5～8.5[含配件] 益心达） 1;
请(江北)康复医学科科会诊 1;
静脉输液每瓶加收 250;
一次性注射器（50ml 洁瑞） 0.6;
(集采)丙泊酚中/长链脂肪乳注射液 0.6g 泵入;
(集采)呋塞米注射液 10mg 静推;
静脉采血 1;
(江北)血常规+CRP 1;
(集采)重酒石酸去甲肾上腺素注射液 12mg 泵入;
注射用盐酸瑞芬太尼 6mg 泵入;
气管切开护理 1;
吸痰护理 1;"""
        operation_record = """病程记录-2026/03/30 11:50:00有创诊疗操作记录:经皮穿刺气管导管置入术。
病程记录-2026/03/30 11:50:00有创诊疗操作记录:患者取平卧位，静脉镇痛镇静（瑞芬太尼+咪达唑仑+丙泊酚），2％利多卡因局麻后完成置管。"""

        timeline = archive.build_daily_order_timeline(orders, operation_record, "2026-03-30")
        text = "\n".join(timeline)

        self.assertTrue(timeline[0].startswith("11:50｜"))
        self.assertIn("经皮穿刺气管导管置入术", timeline[0])
        self.assertIn("瑞芬太尼、咪达唑仑、丙泊酚", timeline[0])
        self.assertIn("2%利多卡因", timeline[0])
        self.assertEqual(text.count("丙泊酚"), 1)
        self.assertEqual(text.count("瑞芬太尼"), 1)
        self.assertIn("去甲肾上腺素注射液 12mg 泵入", text)
        self.assertIn("呋塞米注射液 10mg 静推", text)
        self.assertIn("呼吸支持与气道治疗", text)
        self.assertIn("吸痰与气道护理", text)
        self.assertNotIn("注射器", text)
        self.assertNotIn("静脉采血", text)
        self.assertNotIn("血常规", text)
        self.assertNotIn("加收", text)

    def test_does_not_invent_missing_execution_time(self):
        timeline = archive.build_daily_order_timeline(
            "###医嘱：(集采)呋塞米注射液 10mg 静推;",
            "",
            "2026-03-30",
        )

        self.assertEqual(
            timeline,
            ["当日单次给药（具体时间未记录）｜呋塞米注射液 10mg 静推"],
        )
        self.assertEqual(
            archive.summarize_order_timeline(timeline),
            "无带时间记录；归并后当日医嘱 1 组",
        )

    def test_collapses_duplicate_orders_and_generic_administration(self):
        orders = """###医嘱：(集采)硫酸镁注射液 5g 静滴;
静脉输液每瓶加收 5;
(集采)硫酸镁注射液 5g 静滴;
静脉注射 5;
一次性注射器(20ml) 5;"""

        timeline = archive.build_daily_order_timeline(orders, "", "2026-03-30")

        self.assertEqual(
            timeline,
            ["当日单次给药（具体时间未记录）｜硫酸镁注射液 5g 静滴"],
        )

    def test_collapses_drug_product_and_maintenance_order_variants(self):
        orders = """###医嘱：(集采)重酒石酸去甲肾上腺素注射液 12mg 泵入;
去甲肾上腺素持续静脉泵入 1;
(集采)丙泊酚中/长链脂肪乳注射液 0.6g 泵入;
丙泊酚持续静脉泵入 1;
注射用盐酸瑞芬太尼 6mg 泵入;
瑞芬太尼持续静脉泵入 1;"""

        timeline = archive.build_daily_order_timeline(orders, "", "2026-03-24")
        text = "\n".join(timeline)

        self.assertEqual(text.count("去甲肾上腺素"), 1)
        self.assertEqual(text.count("丙泊酚"), 1)
        self.assertEqual(text.count("瑞芬太尼"), 1)

    def test_assigns_cross_midnight_medication_notes_to_actual_calendar_day(self):
        orders = """###医嘱：(集采)重酒石酸去甲肾上腺素注射液 12mg 泵入;
(集采)丙泊酚中/长链脂肪乳注射液 0.6g 泵入;
注射用盐酸瑞芬太尼 6mg 泵入;"""
        operation_record = """病程记录-2026/03/25 03:11:00转入记录:镇痛镇静：瑞芬太尼0.06ug/kg.min，联合丙泊酚50mg/h，根据评分调整。
病程记录-2026/03/25 03:47:00抢救记录:患者血压下降至83/60mmHg，给予去甲肾上腺素泵入增至10ug/min，后血压升高至130/66mmHg。
病程记录-2026/03/25 03:56:08抢救记录:患者血压下降至83/60mmHg，给予去甲肾上腺素泵入增至10ug/min，后血压升高至130/66mmHg。"""

        day_25 = archive.build_daily_order_timeline(
            "",
            operation_record,
            "2026-03-25",
            timed_order_source=orders,
        )
        next_day_events = archive.extract_timed_medication_events(
            operation_record,
            "2026-03-25",
            archive.deduplicate_clinical_orders(orders, ""),
        )
        day_24 = archive.build_daily_order_timeline(
            orders,
            operation_record,
            "2026-03-24",
            timed_order_source=orders,
            suppress_timed_events=next_day_events,
        )
        text = "\n".join(day_25)

        self.assertEqual(day_24, [])
        self.assertEqual(len(day_25), 2)
        self.assertTrue(day_25[0].startswith("03:11｜"))
        self.assertTrue(day_25[1].startswith("03:47｜"))
        self.assertNotIn("03:56", text)
        self.assertIn("病程记录时间", text)
        self.assertNotIn("具体时间未记录", text)

    def test_uses_embedded_surgery_start_and_end_times(self):
        operation_record = """手术相关记录-2026/03/25 01:38:57手术记录:颅内血肿清除术+去骨瓣减压术。
手术相关记录-2026/03/25 01:38:57手术记录:2026-03-24 22:50。
手术相关记录-2026/03/25 01:38:57手术记录:2026-03-25 01:25。"""

        timeline = archive.build_daily_order_timeline("", operation_record, "2026-03-24")

        self.assertEqual(len(timeline), 1)
        self.assertTrue(timeline[0].startswith("03-24 22:50-03-25 01:25｜"))
        self.assertIn("颅内血肿清除术+去骨瓣减压术", timeline[0])


class CalendarDayLabTests(unittest.TestCase):
    def test_indexes_labs_by_actual_report_date_not_source_row_date(self):
        post_rows = [
            {
                "date": "2026-03-24 00:00:00",
                "checkout": (
                    "###检验:(江北)血气分析组套 2026-03-25 02:33:37 "
                    "动脉血:葡萄糖 10.17mmol/L 高;"
                ),
            },
            {
                "date": "2026-03-25 00:00:00",
                "checkout": (
                    "###检验:(江北)血常规 2026-03-25 07:12:07 "
                    "全血:白细胞计数 12.77 10^9/L 高;"
                ),
            },
        ]

        indexed = archive.index_lab_groups_by_calendar_date(post_rows)

        self.assertNotIn("2026-03-24", indexed)
        self.assertEqual(len(indexed["2026-03-25"]), 2)
        self.assertEqual(indexed["2026-03-25"][0]["time"], "2026-03-25 02:33:37")


class CalendarDayOperationIndexTests(unittest.TestCase):
    def test_indexes_surgery_by_start_date_and_rescue_by_record_date(self):
        post_rows = [
            {
                "date": "2026-03-24 00:00:00",
                "operation_record": """手术相关记录-2026/03/25 01:38:57手术记录:颅内血肿清除术+去骨瓣减压术。
手术相关记录-2026/03/25 01:38:57手术记录:2026-03-24 22:50。
手术相关记录-2026/03/25 01:38:57手术记录:2026-03-25 01:25。
病程记录-2026/03/25 03:47:00抢救记录:患者血压下降，给予去甲肾上腺素后恢复。""",
            }
        ]

        indexed = archive.index_operation_records_by_calendar_date(post_rows)

        self.assertIn("手术记录", indexed["2026-03-24"])
        self.assertNotIn("抢救记录", indexed["2026-03-24"])
        self.assertIn("抢救记录", indexed["2026-03-25"])
        self.assertNotIn("手术记录", indexed["2026-03-25"])


class DailyRoundsSummaryTests(unittest.TestCase):
    def test_discards_base64_encoded_pdf_from_rounds_fallback(self):
        encoded_pdf = "###查房记录：JVBERi0xLjQK" + ("Q29kZXhQREZQYXlsb2Fk" * 20)

        rounds = archive.build_daily_rounds_summary(
            encoded_pdf,
            "",
            "2025-12-30",
        )

        self.assertEqual(rounds, [])

    def test_collapses_duplicate_rounds_into_one_concise_event(self):
        narrative = """患者入院D6天，入科D5天，目前存在问题：
1.颅脑损伤术后：患者神志昏迷，GCS评分E1VTM3，双侧瞳孔2mm，对光反射迟钝，继续镇痛镇静及脱水降颅压治疗。
2.神经源性休克：去甲肾上腺素9-12μg/min持续泵入，MAP70-90mmHg。
3.吸入性肺炎：机械通气，培养提示肺炎克雷伯菌，予哌拉西林他唑巴坦抗感染。
4.VTE：双下肢肌间静脉血栓，脑出血术后暂未抗凝。
黄丽丽副主任医师查房后示：主要问题如下：1.颅脑损伤术后：继续镇痛镇静，复查头颅CT。2.神经源性休克：维持外周灌注。3.吸入性肺炎：加强气道管理，监测感染指标。"""
        operation_record = f"""病程记录-2026/03/29 12:48:00副主任医师查房记录:2026-03-29 12:48。
病程记录-2026/03/29 12:48:00副主任医师查房记录:{narrative}
病程记录-2026/03/29 19:46:04副主任医师查房记录:2026-03-29 12:48。
病程记录-2026/03/29 19:46:04副主任医师查房记录:{narrative}"""

        rounds = archive.build_daily_rounds_summary("", operation_record, "2026-03-29")

        self.assertEqual(len(rounds), 1)
        self.assertEqual(rounds[0]["time"], "12:48")
        self.assertNotIn("患者入院D6天", rounds[0]["problems"])
        self.assertIn("颅脑损伤术后", rounds[0]["problems"])
        self.assertIn("复查头颅CT", rounds[0]["plan"])
        self.assertLessEqual(len(rounds[0]["problems"]) + len(rounds[0]["plan"]), 720)

    def test_merges_same_rounds_problems_even_when_plans_differ(self):
        problems = """患者入院D10天，入科D9天，目前存在问题：
1.颅脑损伤术后：患者神志昏迷，GCS评分E1VTM3，继续镇痛镇静。
2.吸入性肺炎：机械通气，继续抗感染。"""
        operation_record = f"""病程记录-2026/03/30 06:56:00副主任医师查房记录:{problems}
黄丽丽副主任医师查房后示：继续抗感染及气道管理。
病程记录-2026/03/30 15:15:00副主任医师查房记录:{problems}
黄丽丽副主任医师查房后示：继续抗感染及气道管理，关注容量及后负荷。"""

        rounds = archive.build_daily_rounds_summary(
            "",
            operation_record,
            "2026-03-30",
        )

        self.assertEqual(len(rounds), 1)
        self.assertEqual(rounds[0]["time"], "15:15")

    def test_postoperative_plan_preserves_withheld_treatments(self):
        plan = archive._round_plan_summary(
            "1.全胃切除术后：今晨停用镇痛镇静药物，评估脱机拔管指征。"
            "患者术后时间短，暂不予以肠内营养及抗凝应用。"
            "2.高血压：继续动态监测循环情况。"
        )
        self.assertIn("停用镇痛镇静", plan)
        self.assertIn("暂不予以肠内营养及抗凝", plan)
        self.assertNotIn("脱水降颅压", plan)
        self.assertNotIn("头颅影像", plan)
        self.assertNotIn("继续肠内营养", plan)

    def test_pneumonia_summary_keeps_antibiotic_stop_status(self):
        summary = archive._round_section_summary(
            "重症肺炎、急性呼吸窘迫综合征：呼吸机辅助通气，10-18停哌拉西林他唑巴坦抗感染。"
        )
        self.assertIn("10-18停哌拉西林他唑巴坦", summary)


if __name__ == "__main__":
    unittest.main()

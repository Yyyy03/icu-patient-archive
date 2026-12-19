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

SCRIPT_PATH = SCRIPTS_DIR / "build_disease_summaries.py"
SPEC = importlib.util.spec_from_file_location("build_disease_summaries", SCRIPT_PATH)
summ = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(summ)


class FakeMessage:
    def __init__(self, content):
        self.content = content
        self.reasoning_content = None


class FakeChoice:
    def __init__(self, content):
        self.message = FakeMessage(content)


class FakeResponse:
    def __init__(self, content):
        self.choices = [FakeChoice(content)]


class FakeCompletions:
    def __init__(self, content):
        self._content = content
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return FakeResponse(self._content)


class FakeChat:
    def __init__(self, content):
        self.completions = FakeCompletions(content)


class FakeClient:
    def __init__(self, content):
        self.chat = FakeChat(content)


class LoadConfigTests(unittest.TestCase):
    def test_adds_safe_context_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(
                '{"base_url":"https://example.invalid/v1",'
                '"api_key":"test-only","model":"qwen3.8-27b"}',
                encoding="utf-8",
            )
            original = summ.CONFIG_PATH
            try:
                summ.CONFIG_PATH = path
                config = summ.load_config()
            finally:
                summ.CONFIG_PATH = original

        self.assertEqual(config["max_tokens"], 4096)
        self.assertEqual(config["max_input_chars"], 15000)


class CallLlmTests(unittest.TestCase):
    def test_passes_bounded_max_tokens(self):
        client = FakeClient("有效摘要")

        result = summ.call_llm(
            client,
            "qwen3.8-27b",
            [{"role": "user", "content": "简短病历"}],
            max_tokens=1536,
        )

        self.assertEqual(result, "有效摘要")
        request = client.chat.completions.calls[0]
        self.assertEqual(request["max_tokens"], 1536)

    def test_uses_safe_default_max_tokens(self):
        client = FakeClient("有效摘要")

        summ.call_llm(
            client,
            "qwen3.8-27b",
            [{"role": "user", "content": "简短病历"}],
        )

        request = client.chat.completions.calls[0]
        self.assertEqual(request["max_tokens"], 4096)

    def test_context_length_error_is_not_retried(self):
        class FakeContextError(Exception):
            status_code = 400

        class FailingCompletions:
            def __init__(self):
                self.call_count = 0

            def create(self, **kwargs):
                self.call_count += 1
                raise FakeContextError(
                    "maximum context length is 133120 tokens; "
                    "please reduce the length of the input prompt"
                )

        completions = FailingCompletions()
        client = type(
            "FakeClient",
            (),
            {"chat": type("FakeChat", (), {"completions": completions})()},
        )()

        with self.assertRaises(summ.ContextLengthError):
            summ.call_llm(
                client,
                "qwen3.8-27b",
                [{"role": "user", "content": "过长病历"}],
            )

        self.assertEqual(completions.call_count, 1)


class ParseSummaryResponseTests(unittest.TestCase):
    def test_parses_merged_pre_transfer_and_reason_part(self):
        parts = summ.parse_summary_response(
            "【转入前病情及转入原因】转入前经过：术前胸闷。\n"
            "转入ICU原因：术后监护。\n转入时呼吸情况：气管插管。\n\n"
            "【转入后病情】病情发展趋势：患者病情改善。\n转出/目前情况：转科。\n\n"
            "【转入科室的问诊、体检及重要检查结果】生命体征平稳"
        )
        self.assertIn(
            "转入前经过：术前胸闷",
            parts["转入前病情及转入原因"],
        )

    def test_parses_delimited_format(self):
        parts = summ.parse_summary_response(
            "【转入前病情及转入原因】转入前经过\n\n"
            "【转入后病情】患者病情描述\n\n"
            "【转入科室的问诊、体检及重要检查结果】生命体征平稳"
        )
        self.assertEqual(parts["转入后病情"], "患者病情描述")
        self.assertEqual(parts["转入前病情及转入原因"], "转入前经过")
        self.assertEqual(
            parts["转入科室的问诊、体检及重要检查结果"], "生命体征平稳"
        )

    def test_parses_json_format(self):
        parts = summ.parse_summary_response(
            '{"转入前病情及转入原因": "经过", "转入后病情": "病情", '
            '"转入科室的问诊、体检及重要检查结果": "体征"}'
        )
        self.assertEqual(parts["转入后病情"], "病情")
        self.assertEqual(parts["转入前病情及转入原因"], "经过")

    def test_raises_on_unparseable(self):
        with self.assertRaises(ValueError):
            summ.parse_summary_response("这不是有效输出")

    def test_partial_parts_ok(self):
        parts = summ.parse_summary_response(
            "【转入前病情及转入原因】经过\n\n【转入后病情】病情描述"
        )
        self.assertEqual(parts["转入后病情"], "病情描述")
        self.assertNotIn("转入科室的问诊、体检及重要检查结果", parts)


class BuildMessagesTests(unittest.TestCase):
    def test_includes_old_summary_when_present(self):
        messages = summ.build_messages("旧摘要内容", "每日记录")
        user = messages[1]["content"]
        self.assertIn("旧摘要内容", user)
        self.assertIn("每日记录", user)
        self.assertEqual(messages[0]["role"], "system")

    def test_omits_old_summary_when_empty(self):
        messages = summ.build_messages("", "每日记录")
        user = messages[1]["content"]
        self.assertNotIn("上次生成", user)
        self.assertIn("每日记录", user)

    def test_includes_required_context_when_present(self):
        messages = summ.build_messages("", "每日记录", "护理单首组生命体征")
        self.assertIn("护理单首组生命体征", messages[1]["content"])

    def test_includes_pre_transfer_context_when_present(self):
        messages = summ.build_messages(
            "", "每日记录", "", "转入前摘要：术前胸闷"
        )
        self.assertIn("转入ICU前的原始资料", messages[1]["content"])
        self.assertIn("术前胸闷", messages[1]["content"])


class PreTransferSummaryTests(unittest.TestCase):
    def test_context_and_summary_only_exist_for_effective_pre_rows(self):
        pre_rows = [{
            "patient_id": "P1",
            "pre_info_id": "PRE1",
            "pre_summary": "患者术前反复胸闷。",
            "pre_exams": "心超示主动脉瓣关闭不全。",
            "pre_check": "",
            "pre_surgery_record": "",
            "pre_pathological_record": "",
        }]

        context = summ.build_pre_transfer_context(pre_rows)
        summary = summ.build_pre_transfer_summary(pre_rows)

        self.assertIn("转入前摘要：患者术前反复胸闷", context)
        self.assertIn("转入前记录：患者术前反复胸闷", summary)
        self.assertIn(
            "转入前主要诊疗：转入前检查：心超示主动脉瓣关闭不全",
            summary,
        )

    def test_empty_pre_rows_do_not_create_optional_part(self):
        self.assertEqual(summ.build_pre_transfer_context([]), "")
        self.assertEqual(summ.build_pre_transfer_summary([]), "")

    def test_validation_selects_first_part_by_pre_transfer_availability(self):
        with_pre = {
            "转入前病情及转入原因": "经过和原因",
            "转入后病情": "病情",
            "转入科室的问诊、体检及重要检查结果": "检查",
        }
        summ.validate_summary_parts(with_pre, require_pre_transfer=True)

        without_pre = {
            "转入原因": "原因",
            "转入后病情": "病情",
            "转入科室的问诊、体检及重要检查结果": "检查",
        }
        summ.validate_summary_parts(without_pre, require_pre_transfer=False)

        with self.assertRaises(ValueError):
            summ.validate_summary_parts(with_pre, require_pre_transfer=False)


class TruncateDailyTextTests(unittest.TestCase):
    def test_short_text_unchanged(self):
        text = "短文本"
        self.assertEqual(summ.truncate_daily_text(text, 100), text)

    def test_long_text_truncated(self):
        text = "a" * 200
        result = summ.truncate_daily_text(text, 100)
        self.assertLessEqual(len(result), 120)
        self.assertIn("省略", result)

    def test_multiday_truncation_keeps_every_date(self):
        text = (
            "患者摘要\n"
            "【2025-01-01】\n" + "甲" * 120 + "\n"
            "【2025-01-02】\n" + "乙" * 120 + "\n"
            "【2025-01-03】\n" + "丙" * 120
        )
        result = summ.truncate_daily_text(text, 210)
        self.assertLessEqual(len(result), 210)
        for date in ("2025-01-01", "2025-01-02", "2025-01-03"):
            self.assertIn(date, result)


class RequiredContextTests(unittest.TestCase):
    def test_build_boundary_vitals_uses_first_and_last_values(self):
        rows = [
            {
                "date": "2025-04-17 00:00:00",
                "monitor": (
                    "###监测:体温,08:00 37.8,20:00 36.9;"
                    "心率,08:00 110,20:00 88;"
                    "收缩压,08:00 96,20:00 118;"
                    "舒张压,08:00 58,20:00 72"
                ),
            }
        ]

        text = summ.build_boundary_vitals(rows)

        self.assertIn("护理单首组生命体征", text)
        self.assertIn("体温 37.8（2025-04-17 08:00）", text)
        self.assertIn("护理单末组生命体征", text)
        self.assertIn("心率 88（2025-04-17 20:00）", text)

    def test_required_context_reports_missing_sources(self):
        text = summ.build_required_context([])
        self.assertIn("未提供可解析的首组和末组生命体征", text)
        self.assertIn("未提供转出当天或最接近转出时点的查体", text)
        self.assertIn("未提供明确的转入或转出病程记录", text)
        self.assertIn("未提供可确认的CT", text)

    def test_nearest_transfer_exam_uses_transfer_day_not_admission_exam(self):
        rows = [
            {
                "date": "2025-01-01 08:00:00",
                "patient_info": "出科时间：2025-01-02 12:00:00",
                "operation_record": (
                    "入院记录-2025/01/01 08:00:00专病病历:"
                    "入院查体：双肺呼吸音粗，未闻及啰音。"
                ),
                "inspection_visit": "",
            },
            {
                "date": "2025-01-02 11:30:00",
                "patient_info": "出科时间：2025-01-02 12:00:00",
                "operation_record": (
                    "病程记录-2025/01/02 11:30:00转出记录:"
                    "目前情况：神志清楚，鼻导管吸氧，血氧稳定，血压平稳。"
                ),
                "inspection_visit": "",
            },
        ]

        text = summ.build_nearest_transfer_out_exam(rows)

        self.assertIn("2025-01-02 11:30", text)
        self.assertIn("鼻导管吸氧", text)
        self.assertNotIn("双肺呼吸音粗", text)

    def test_nearest_transfer_exam_falls_back_to_latest_prior_progress_exam(self):
        rows = [
            {
                "date": "2025-01-02 09:00:00",
                "patient_info": "出科时间：2025-01-03 12:00:00",
                "operation_record": (
                    "病程记录-2025/01/02 09:00:00主治医师查房记录:"
                    "患者神志清楚，鼻导管吸氧，双肺呼吸音清，血压平稳。"
                ),
                "inspection_visit": "",
            },
            {
                "date": "2025-01-03 08:00:00",
                "patient_info": "出科时间：2025-01-03 12:00:00",
                "operation_record": "",
                "inspection_visit": "",
            },
        ]

        text = summ.build_nearest_transfer_out_exam(rows)

        self.assertIn("2025-01-02 09:00", text)
        self.assertIn("鼻导管吸氧", text)


class Section5Tests(unittest.TestCase):
    def _make_doc(self):
        doc = Document()
        archive.add_heading(doc, "4. 追溯索引", 1)
        archive.add_para(doc, "2025-04-17｜原始 1 行｜info_id：1", size=8.7, after=2)
        return doc

    def test_write_and_find_section5(self):
        doc = self._make_doc()
        summ.write_section5(doc, {"转入后病情": "患者病情稳定"})
        idx = summ.find_section5_heading(doc)
        self.assertIsNotNone(idx)

    def test_write_section5_preserves_generated_marker_near_consent_text(self):
        doc = self._make_doc()
        marker = "转入/转出时问诊、查体及关键检验摘要：转出时最近记录："
        summ.write_section5(
            doc,
            {
                "转入科室的问诊、体检及重要检查结果": (
                    "护理单未提供可解析的首组和末组生命体征。\n"
                    + marker
                    + "家属已签署知情同意书。\n重要检查结果：无。"
                )
            },
        )

        text = summ.extract_section5_parts(doc)[summ.EXAM_PART]
        self.assertIn(marker, text)

    def test_merged_transfer_part_is_written_before_post_transfer(self):
        doc = self._make_doc()
        summ.write_section5(
            doc,
            {
                "转入前病情及转入原因": "转入前经过：术前胸闷。\n转入ICU原因：术后监护。",
                "转入后病情": "患者病情稳定",
            },
        )
        texts = [paragraph.text for paragraph in doc.paragraphs]
        self.assertLess(
            texts.index("转入前病情及转入原因"),
            texts.index("转入后病情"),
        )

    def test_replace_section5_on_rewrite(self):
        doc = self._make_doc()
        summ.write_section5(doc, {"转入后病情": "第一版摘要"})
        summ.write_section5(doc, {"转入后病情": "第二版摘要"})
        old = summ.extract_old_summary(doc)
        self.assertIn("第二版摘要", old)
        self.assertNotIn("第一版摘要", old)

    def test_rewrite_preserves_section_properties(self):
        doc = self._make_doc()
        section_properties = doc.element.body.sectPr
        self.assertIsNotNone(section_properties)

        summ.write_section5(doc, {"转入后病情": "第一版摘要"})
        summ.write_section5(doc, {"转入后病情": "第二版摘要"})

        self.assertIs(doc.element.body.sectPr, section_properties)

    def test_extract_old_summary_returns_empty_when_absent(self):
        doc = self._make_doc()
        self.assertEqual(summ.extract_old_summary(doc), "")

    def test_rewrite_preserves_following_top_level_sections(self):
        doc = Document()
        archive.add_heading(doc, "2. 入科前资料", 1)
        archive.add_heading(doc, "3. 建档后按天展示", 1)
        archive.add_para(doc, "每日档案正文", size=9.5)
        archive.add_heading(doc, "4. 追溯索引", 1)
        summ.write_section5(
            doc,
            {
                "转入前病情及转入原因": "第一版经过",
                "转入后病情": "第一版病情",
                "转入科室的问诊、体检及重要检查结果": "第一版检查",
            },
        )

        summ.write_section5(
            doc,
            {
                "转入前病情及转入原因": "第二版经过",
                "转入后病情": "第二版病情",
                "转入科室的问诊、体检及重要检查结果": "第二版检查",
            },
        )

        texts = [paragraph.text for paragraph in doc.paragraphs]
        self.assertIn("3. 建档后按天展示", texts)
        self.assertIn("每日档案正文", texts)
        self.assertIn("4. 追溯索引", texts)
        self.assertNotIn("第一版病情", summ.extract_old_summary(doc))
        self.assertIn("第二版病情", summ.extract_old_summary(doc))

    def test_new_section5_is_inserted_after_chapters_3_and_4(self):
        doc = Document()
        archive.add_heading(doc, "3. 建档后按天展示", 1)
        archive.add_para(doc, "每日档案正文", size=9.5)
        archive.add_heading(doc, "4. 追溯索引", 1)
        archive.add_para(doc, "索引正文", size=9.5)

        summ.write_section5(doc, {"转入后病情": "患者病情稳定"})

        texts = [paragraph.text for paragraph in doc.paragraphs]
        self.assertLess(texts.index("3. 建档后按天展示"), texts.index("4. 追溯索引"))
        self.assertLess(texts.index("4. 追溯索引"), texts.index("5. 病情发展摘要"))

    def test_force_default_position_moves_existing_section5_to_end(self):
        doc = Document()
        archive.add_heading(doc, "5. 病情发展摘要", 1)
        archive.add_heading(doc, "转入后病情", 2)
        archive.add_para(doc, "患者病情稳定", size=9.5)
        archive.add_heading(doc, "3. 建档后按天展示", 1)
        archive.add_heading(doc, "4. 追溯索引", 1)

        summ.write_section5(
            doc,
            {"转入后病情": "患者病情稳定"},
            force_default_position=True,
        )

        texts = [paragraph.text for paragraph in doc.paragraphs]
        self.assertLess(texts.index("4. 追溯索引"), texts.index("5. 病情发展摘要"))


class LocalReformatTests(unittest.TestCase):
    def test_progress_style_condition_integrates_multiday_problem_trend(self):
        post_rows = [
            {
                "patient_id": "P1",
                "date": "2025-01-01 00:00:00",
                "patient_info": "患者信息：姓名：测试，性别：男，年龄：50岁",
                "inspection_visit": (
                    "###查房记录:患者入科D1天，病情危重，目前主要问题如下：\n"
                    "1、呼吸衰竭、肺部感染：气管插管机械通气，氧合指数120mmHg，"
                    "予抗感染及气道管理。"
                ),
                "operation_record": "",
                "doctor_advice": "",
                "checkout": "",
                "monitor": "",
            },
            {
                "patient_id": "P1",
                "date": "2025-01-02 00:00:00",
                "patient_info": "患者信息：姓名：测试，性别：男，年龄：50岁",
                "inspection_visit": (
                    "###查房记录:患者入科D2天，病情好转，目前主要问题如下：\n"
                    "1、呼吸衰竭、肺部感染：氧合指数升至280mmHg，拔除气管插管后"
                    "改高流量氧疗，感染指标下降。"
                ),
                "operation_record": "",
                "doctor_advice": "",
                "checkout": "",
                "monitor": "",
            },
        ]

        text = summ.build_progress_style_condition(post_rows, [], "P1")

        self.assertIn("患者入科D2", text)
        self.assertIn("2025-01-01", text)
        self.assertIn("2025-01-02", text)
        self.assertIn("1、呼吸与气道：", text)
        self.assertIn("拔除气管插管", text)

    def test_local_reformat_adds_requested_labels_without_inventing_facts(self):
        parts = {
            "转入后病情": (
                "患者张三，男，50岁，因发热转入ICU。"
                "入院后予头孢曲松抗感染。治疗后体温下降。"
            ),
            "转入原因": "因重症肺炎需ICU监护治疗。",
            "转入科室的问诊、体检及重要检查结果": "神志清，双肺呼吸音粗。",
        }
        post_rows = [{"date": "2025-01-01 00:00:00", "monitor": ""}]

        result = summ.build_local_reformatted_parts(parts, [], post_rows, "P1")

        self.assertIn("病情发展趋势：患者张三", result["转入后病情"])
        self.assertIn("入院后予头孢曲松抗感染", result["转入后病情"])
        self.assertIn("治疗后体温下降", result["转入后病情"])
        self.assertIn("转出/目前情况：", result["转入后病情"])
        self.assertNotIn("出院记录：", result["转入后病情"])
        self.assertNotIn("主要治疗：", result["转入后病情"])
        self.assertIn("转入ICU原因：", result["转入原因"])
        self.assertIn("转入时呼吸情况：", result["转入原因"])
        self.assertIn("护理单未提供", result["转入科室的问诊、体检及重要检查结果"])
        self.assertIn("转出时最近记录：", result["转入科室的问诊、体检及重要检查结果"])
        self.assertNotIn("急性心肌梗死", str(result))

    def test_local_reformat_merges_pre_transfer_and_reason_when_source_exists(self):
        parts = {
            "转入后病情": "患者入院后予吸氧。",
            "转入原因": "因呼吸困难转入ICU。",
            "转入科室的问诊、体检及重要检查结果": "双肺呼吸音粗。",
        }
        pre_rows = [{
            "patient_id": "P1",
            "pre_info_id": "PRE1",
            "pre_summary": "患者转入前呼吸困难加重。",
            "pre_exams": "胸部CT提示肺部感染。",
            "pre_check": "",
            "pre_surgery_record": "",
            "pre_pathological_record": "",
        }]

        result = summ.build_local_reformatted_parts(parts, pre_rows, [], "P1")

        self.assertIn("转入前病情及转入原因", result)
        merged = result["转入前病情及转入原因"]
        self.assertIn("转入前经过：", merged)
        self.assertIn("患者转入前呼吸困难加重", merged)
        self.assertIn("转入ICU原因：", merged)

    def test_local_reformat_uses_reason_only_part_without_pre_source(self):
        parts = {
            "转入后病情": "患者入院后予吸氧。",
            "转入原因": "因呼吸困难转入ICU。",
            "转入科室的问诊、体检及重要检查结果": "双肺呼吸音粗。",
        }
        result = summ.build_local_reformatted_parts(parts, [], [], "P1")
        self.assertIn("转入原因", result)
        self.assertNotIn("转入前病情及转入原因", result)
        self.assertIn("转入ICU原因：", result["转入原因"])

    def test_outgoing_text_is_not_reused_as_incoming_reason(self):
        values = summ._transfer_reason_values(
            (
                "转入ICU原因：患者病情好转，转入康复科继续治疗。\n"
                "转入时呼吸情况：住院期间先后机械通气，治疗后转出。"
            ),
            "患者因脑出血术后收入ICU监护治疗。",
            {},
            [],
        )

        self.assertNotIn("康复科", values["转入ICU原因："])
        self.assertIn("脑出血", values["转入ICU原因："])
        self.assertNotIn("住院期间", values["转入时呼吸情况："])


class ProcessPatientTests(unittest.TestCase):
    def test_process_patient_summarizes_and_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            post_rows = [{
                "patient_id": "P1", "date": "2025-04-17 00:00:00", "info_id": "1",
                "patient_info": "患者信息：姓名：测试，性别：男，年龄：50岁",
                "doctor_advice": "###医嘱：氯化钠注射液 100ml",
                "monitor": "", "inspection_visit": "", "operation_record": "",
                "llm_day_summary": "", "chief_complaint": "", "history_illness": "",
            }]
            archive.build_document_from_rows("P1", [], post_rows, out_dir)

            client = FakeClient(
                "【转入原因】转入ICU原因：继续治疗。\n转入时呼吸情况：未提供。\n\n"
                "【转入后病情】病情发展趋势：患者病情稳定。\n"
                "转出/目前情况：仍在ICU，呼吸情况未提供。\n\n"
                "【转入科室的问诊、体检及重要检查结果】体征平稳"
            )
            config = {"base_url": "x", "api_key": "x", "model": "m"}
            task = (client, "P1", str(out_dir), config, [], post_rows, False)

            pid, status = summ.process_patient(task)
            self.assertEqual(status, "summarized")

            docx_path = next(out_dir.glob("P1_*.docx"))
            doc = Document(str(docx_path))
            self.assertIsNotNone(summ.find_section5_heading(doc))
            self.assertIn("患者病情稳定", summ.extract_old_summary(doc))

    def test_process_patient_skips_existing_without_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            post_rows = [{
                "patient_id": "P1", "date": "2025-04-17 00:00:00", "info_id": "1",
                "patient_info": "患者信息：姓名：测试，性别：男，年龄：50岁",
                "doctor_advice": "", "monitor": "",
            }]
            archive.build_document_from_rows("P1", [], post_rows, out_dir)
            docx_path = next(out_dir.glob("P1_*.docx"))
            doc = Document(str(docx_path))
            summ.write_section5(doc, {"转入后病情": "已有摘要"})
            doc.save(str(docx_path))

            client = FakeClient("【转入后病情】新")
            config = {"base_url": "x", "api_key": "x", "model": "m"}
            task = (client, "P1", str(out_dir), config, [], post_rows, False)

            pid, status = summ.process_patient(task)
            self.assertEqual(status, "skipped_existing")

    def test_process_patient_reports_no_docx(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = FakeClient("{}")
            config = {"base_url": "x", "api_key": "x", "model": "m"}
            task = (client, "NOPE", str(tmp), config, [], [], False)
            pid, status = summ.process_patient(task)
            self.assertEqual(status, "no_docx")

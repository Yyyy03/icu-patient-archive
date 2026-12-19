import datetime as dt
import json
import re
import sys
import types
import unittest
from pathlib import Path
from unittest import mock


SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import sync_patient_archives_db as sync


def source_row(patient_id="P001", date="2026-03-24 00:00:00", info_id="1", **values):
    row = {
        "patient_id": patient_id,
        "date": date,
        "info_id": info_id,
        "doctor_advice": "",
        "operation_record": "",
        "inspection_visit": "",
        "checkout": "",
        "monitor": "",
        "llm_day_summary": "",
        "instrument_test": "",
        "examine": "",
        "surgery_record": "",
        "patient_info": "",
    }
    row.update(values)
    return row


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows
        self.description = None
        self.sql = ""
        self.params = ()
        self.closed = False

    def execute(self, sql, params):
        self.sql = sql
        self.params = params

    def fetchall(self):
        return self.rows

    def close(self):
        self.closed = True


class CursorConnection:
    def __init__(self, cursor_rows):
        self.cursor_rows = list(cursor_rows)
        self.cursors = []

    def cursor(self):
        cursor = FakeCursor(self.cursor_rows.pop(0))
        self.cursors.append(cursor)
        return cursor


class ReadWindowTests(unittest.TestCase):
    def test_target_query_uses_half_open_date_window_and_bound_patient(self):
        connection = CursorConnection([[source_row()]])

        rows = sync.fetch_source_rows(
            connection, dt.date(2026, 3, 24), patient_id="P001"
        )

        cursor = connection.cursors[0]
        self.assertNotIn("SELECT *", cursor.sql)
        self.assertIn("`info_id`, `patient_id`, `date`", cursor.sql)
        self.assertIn("`date` >= %s AND `date` < %s", cursor.sql)
        self.assertIn("`patient_id` = %s", cursor.sql)
        self.assertEqual(
            cursor.params,
            ("2026-03-24 00:00:00", "2026-03-25 00:00:00", "P001"),
        )
        self.assertTrue(cursor.closed)
        self.assertEqual(rows[0]["patient_id"], "P001")

    def test_candidate_histories_are_loaded_without_source_date_filter(self):
        connection = CursorConnection(
            [[source_row("P001"), source_row("P002", "2026-03-25 00:00:00")]]
        )

        rows = sync.fetch_patient_history_rows(
            connection, ["P002", "P001", "P001"], chunk_size=200
        )

        cursor = connection.cursors[0]
        self.assertIn("`patient_id` IN (%s, %s)", cursor.sql)
        self.assertNotIn("`date` >=", cursor.sql)
        self.assertEqual(cursor.params, ("P001", "P002"))
        self.assertEqual(len(rows), 2)


class CrossDayRegressionTests(unittest.TestCase):
    def test_history_reindex_recovers_target_day_events_stored_in_next_source_row(self):
        target_row = source_row()
        next_source_row = source_row(
            date="2026-03-25 00:00:00",
            info_id="2",
            operation_record=(
                "手术相关记录-2026/03/25 01:38:57手术记录:颅内血肿清除术+去骨瓣减压术。\n"
                "手术相关记录-2026/03/25 01:38:57手术记录:2026-03-24 22:50。\n"
                "手术相关记录-2026/03/25 01:38:57手术记录:2026-03-25 01:25。\n"
                "病程记录-2026/03/24 23:10:00抢救记录:"
                "患者血压下降，给予升压药后恢复稳定。"
            ),
            checkout=(
                "###检验:血气分析 2026-03-24 23:30:00 "
                "动脉血:乳酸 5.2mmol/L 高;"
            ),
        )

        target_only, _, _ = sync.build_preprocessed_daily_facts(
            "P001", dt.date(2026, 3, 24), [target_row]
        )
        with_history, stats, _ = sync.build_preprocessed_daily_facts(
            "P001", dt.date(2026, 3, 24), [target_row, next_source_row]
        )

        self.assertNotIn("颅内血肿清除术", target_only["orders_execution"])
        self.assertIn("颅内血肿清除术", with_history["orders_execution"])
        self.assertIn("血压下降", with_history["progress_record"])
        self.assertIn("乳酸", with_history["abnormal_labs_summary"])
        self.assertEqual(stats["source_rows"], 2)
        self.assertEqual(stats["lab_items"], 1)

    def test_daily_input_keeps_unflagged_labs_and_excludes_old_generated_values(self):
        day=dt.date(2026,3,24)
        row=source_row(checkout="血气 2026-03-24 08:00:00 动脉血:钾 4mmol/L 正常;细胞外液剩余碱 -1.8mmol/L;无法解析的原文",
                       llm_day_summary="乳酸99mmol/L")
        facts,stats,ids=sync.build_preprocessed_daily_facts("P001",day,[row])
        messages=sync.build_daily_messages(day,facts,ids)
        self.assertIn("-1.8mmol/L",messages[-1]["content"])
        self.assertIn("无法解析的原文",messages[-1]["content"])
        self.assertNotIn("99mmol/L",messages[-1]["content"])
        self.assertEqual(stats["lab_unparsed"],1)

    def test_large_daily_request_groups_preserve_all_fields_and_values(self):
        day=dt.date(2026,3,24)
        facts={key:(key+" synthetic observation. ")*420 for key in sync.DAILY_JSON_KEYS}
        batches=list(sync.daily_generation_messages(day,facts,[],200_000))
        self.assertGreater(len(batches),1)
        restored={}
        for keys,messages in batches:
            body=messages[1]['content'].split("<clinical_data>\n",1)[1].split("\n</clinical_data>",1)[0]
            values=json.loads(body)
            self.assertEqual(set(values),set(keys))
            self.assertFalse(restored.keys() & values.keys())
            restored.update(values)
        self.assertEqual(restored,{k:v.strip() for k,v in facts.items()})


class StructureAndPrivacyTests(unittest.TestCase):
    def test_patient_info_identifier_changes_source_hash(self):
        before = source_row(patient_info="姓名：旧姓名")
        after = source_row(patient_info="姓名：新姓名")
        self.assertNotEqual(
            sync.source_rows_sha256([before]),
            sync.source_rows_sha256([after]),
        )

    def test_exact_json_rejects_missing_or_extra_fields(self):
        valid = {key: sync.NO_RECORD for key in sync.DAILY_JSON_KEYS}
        self.assertEqual(
            set(sync.parse_exact_json(json.dumps(valid), sync.DAILY_JSON_KEYS)),
            set(sync.DAILY_JSON_KEYS),
        )
        invalid = {**valid, "unexpected": "value"}
        with self.assertRaises(sync.ModelOutputError):
            sync.parse_exact_json(json.dumps(invalid), sync.DAILY_JSON_KEYS)

    def test_exact_json_accepts_one_json_code_fence(self):
        valid = {key: sync.NO_RECORD for key in sync.DAILY_JSON_KEYS}
        fenced = "```json\n" + json.dumps(valid, ensure_ascii=False) + "\n```"

        result = sync.parse_exact_json(fenced, sync.DAILY_JSON_KEYS)

        self.assertEqual(result, valid)

    def test_nonempty_truncated_response_is_rejected_before_repair(self):
        response = types.SimpleNamespace(choices=[types.SimpleNamespace(
            finish_reason="length",
            message=types.SimpleNamespace(content='{"value":"partial"}'),
        )])
        with self.assertRaises(sync.ModelOutputError):
            sync._extract_response_text(response)

    def test_exact_json_repairs_minor_gateway_syntax_but_keeps_schema(self):
        malformed = (
            '{"orders_execution":"已执行",'
            '"rounds_record":"病情平稳",'
            '"progress_record":"继续治疗",'
            '"abnormal_labs_summary":"未见有效记录。",'
            '"monitoring_data":"生命体征平稳",}'
        )

        result = sync.parse_exact_json(malformed, sync.DAILY_JSON_KEYS)

        self.assertEqual(set(result), set(sync.DAILY_JSON_KEYS))
        self.assertEqual(result["orders_execution"], "已执行")

    def test_tagged_fallback_requires_each_exact_field_once(self):
        text = "\n".join(
            f"<{key}>{key}内容</{key}>" for key in sync.DAILY_JSON_KEYS
        )

        result = sync.parse_exact_tagged_fields(text, sync.DAILY_JSON_KEYS)

        self.assertEqual(set(result), set(sync.DAILY_JSON_KEYS))
        with self.assertRaises(sync.ModelOutputError):
            sync.parse_exact_tagged_fields(text + "\n额外说明", sync.DAILY_JSON_KEYS)

    def test_qwen_embedded_json_extractor_requires_exact_schema(self):
        valid = {key: sync.NO_RECORD for key in sync.DAILY_JSON_KEYS}
        prose = "以下为结果：\n" + json.dumps(valid, ensure_ascii=False)

        extracted = sync.extract_embedded_exact_json(
            prose, sync.DAILY_JSON_KEYS
        )

        self.assertEqual(
            sync.parse_exact_json(extracted, sync.DAILY_JSON_KEYS), valid
        )
        wrong = json.dumps({**valid, "unexpected": "value"}, ensure_ascii=False)
        self.assertEqual(
            sync.extract_embedded_exact_json(wrong, sync.DAILY_JSON_KEYS),
            wrong,
        )

    def test_fallback_is_limited_to_qwen_model_output_errors(self):
        config = sync.ModelConfig(
            base_url="https://example.invalid/v1",
            api_key="secret",
            model="qwen3.8-27b",
            timeout_seconds=1,
            max_retries=1,
            retry_base_seconds=1,
            daily_max_tokens=1,
            summary_max_tokens=1,
            max_input_chars=1,
        )
        self.assertTrue(
            sync._should_try_fallback_model(sync.ModelOutputError("bad"), config)
        )
        self.assertFalse(sync._should_try_fallback_model(sync.HistoryGapError(["x"]), config))

    def test_empty_length_limited_response_is_classified(self):
        response = types.SimpleNamespace(
            choices=[
                types.SimpleNamespace(
                    finish_reason="length",
                    message=types.SimpleNamespace(content=None),
                )
            ]
        )
        with self.assertRaisesRegex(sync.ModelOutputError, "内部推理耗尽"):
            sync._extract_response_text(response)

    def test_deidentification_keeps_short_clinical_numbers_and_dates(self):
        text = "姓名：张三，床位号：01，2026-01-02 去甲肾上腺素 12mg。"

        result = sync.deidentify_text(text, ["张三", "01"])

        self.assertNotIn("张三", result)
        self.assertIn("2026-01-02", result)
        self.assertIn("12mg", result)

    def test_deidentification_removes_short_alphanumeric_ids_and_latin_names(self):
        result = sync.deidentify_text(
            "患者 P001 由 Li 接诊，床号 01。",
            ["P001", "Li", "01"],
        )
        self.assertNotIn("P001", result)
        self.assertNotIn(" Li ", result)
        self.assertIn("01", result)

    def test_deidentification_removes_unlabelled_national_ids(self):
        result = sync.deidentify_text(
            "患者：110101199001011234；联系人 11010119900101123X。"
            "2026-09-30，Hb 111g/L，乳酸1.2mmol/L。"
        )
        self.assertNotIn("110101199001011234", result)
        self.assertNotIn("11010119900101123X", result)
        self.assertIn("2026-09-30", result)
        self.assertIn("Hb 111g/L", result)
        self.assertIn("乳酸1.2mmol/L", result)

    def test_deidentification_removes_embedded_other_patient_name(self):
        result = sync.deidentify_text(
            "患者王小明，男性，73岁；患者赵小芳，女，50岁。"
            "患者神志清，精神可，医师陈某签名。"
        )
        self.assertNotIn("王小明", result)
        self.assertNotIn("赵小芳", result)
        self.assertIn("男性，73岁", result)
        self.assertIn("患者神志清", result)
        self.assertIn("医师陈某", result)

    def test_model_http_client_explicitly_ignores_proxy_environment(self):
        http_client = object()
        httpx_client = mock.Mock(return_value=http_client)
        fake_httpx = types.SimpleNamespace(
            Client=httpx_client,
            Timeout=lambda value: ("timeout", value),
        )
        openai_constructor = mock.Mock(return_value=object())
        fake_openai = types.SimpleNamespace(OpenAI=openai_constructor)
        config = sync.ModelConfig("base", "key", "model", 30, 2, 1, 100, 100, 1000)

        with mock.patch.dict(
            sys.modules, {"httpx": fake_httpx, "openai": fake_openai}
        ):
            _, returned_http_client = sync.create_model_client(config)

        self.assertIs(returned_http_client, http_client)
        httpx_client.assert_called_once_with(
            trust_env=False,
            timeout=("timeout", 30),
        )
        openai_constructor.assert_called_once_with(
            base_url="base",
            api_key="key",
            http_client=http_client,
            max_retries=0,
        )

    def test_post_transfer_output_keeps_every_date_then_trend_last(self):
        value = (
            "2026-03-24：病情危重，继续监护。\n"
            "2026-03-25：病情较前稳定。\n"
            "病情发展趋势：截至2026-03-25，病情趋于稳定。"
        )
        self.assertEqual(
            sync.validate_summary_model_output(
                value,
                ["2026-03-24", "2026-03-25"],
                [],
                history_text=value,
            ),
            value,
        )
        with self.assertRaises(sync.ModelOutputError):
            sync.validate_summary_model_output(
                "2026-03-25：病情稳定。\n病情发展趋势：截至2026-03-25。",
                ["2026-03-24", "2026-03-25"],
                [],
            )
        with self.assertRaises(sync.ModelOutputError):
            sync.validate_summary_model_output(
                (
                    "2026-03-24：病情危重。\n"
                    "2026-03-25：病情稳定。\n"
                    "病情发展趋势：截至2026-03-24，后于2026-03-25复核。"
                ),
                ["2026-03-24", "2026-03-25"],
                [],
            )

    def test_generated_daily_record_contains_audit_metadata(self):
        generated_at = dt.datetime(2026, 3, 25, 1, 2, 3)
        sections = {key: sync.NO_RECORD for key in sync.DAILY_JSON_KEYS}
        row = sync.make_daily_record(
            "P001",
            dt.date(2026, 3, 24),
            "概览",
            sections,
            "a" * 64,
            source_info_ids=["7", "8"],
            source_row_count=2,
            model_name="test-model",
            generated_at=generated_at,
        )
        self.assertEqual(row["origin"], "daily_job")
        self.assertEqual(row["generation_status"], "generated")
        self.assertEqual(row["source_info_ids"], ["7", "8"])
        self.assertEqual(row["source_row_count"], 2)
        self.assertEqual(row["model_name"], "test-model")
        self.assertEqual(row["prompt_version"], sync.DAILY_PROMPT_VERSION)
        self.assertEqual(row["generated_at"], generated_at)

    def test_patient_log_reference_does_not_reveal_identifier(self):
        patient_id = "SENSITIVE-PATIENT-001"
        reference = sync.patient_log_reference(patient_id)
        self.assertNotIn(patient_id, reference)
        self.assertRegex(reference, r"^[0-9a-f]{12}$")


class IncrementalSummaryTests(unittest.TestCase):
    @staticmethod
    def _facts():
        return {key: sync.NO_RECORD for key in sync.DAILY_JSON_KEYS}

    @staticmethod
    def _values(target_date="2026-03-25", through_date="2026-03-25"):
        return {
            **{key: sync.NO_RECORD for key in sync.DAILY_JSON_KEYS},
            "target_day_line": f"{target_date}：当日病情按记录继续观察。",
            "trend": f"病情发展趋势：截至{through_date}，按连续记录继续观察。",
        }

    def test_incremental_insert_preserves_every_prior_date(self):
        prior = {
            "2026-03-23": "2026-03-23：首日病情危重。",
            "2026-03-24": "2026-03-24：治疗后继续监护。",
        }

        sections, summary = sync.validate_incremental_model_output(
            self._values(),
            dt.date(2026, 3, 25),
            ["2026-03-23", "2026-03-24", "2026-03-25"],
            [],
            self._facts(),
            prior,
            "病情发展趋势：截至2026-03-24，持续监护。",
        )

        self.assertEqual(set(sections), set(sync.DAILY_JSON_KEYS))
        self.assertIn(prior["2026-03-23"], summary)
        self.assertIn(prior["2026-03-24"], summary)
        self.assertIn("2026-03-25：当日病情按记录继续观察。", summary)
        self.assertEqual(summary.count("病情发展趋势："), 1)

    def test_incremental_replace_changes_only_target_date_and_trend(self):
        prior = {"2026-03-23": "2026-03-23：原有内容保持不变。"}

        _, summary = sync.validate_incremental_model_output(
            self._values(target_date="2026-03-24", through_date="2026-03-24"),
            dt.date(2026, 3, 24),
            ["2026-03-23", "2026-03-24"],
            [],
            self._facts(),
            prior,
            "病情发展趋势：截至2026-03-24，旧趋势。",
        )

        self.assertTrue(summary.startswith(prior["2026-03-23"] + "\n"))
        self.assertIn("2026-03-24：当日病情按记录继续观察。", summary)
        self.assertNotIn("旧趋势", summary)

    def test_incremental_rejects_missing_history_date_and_wrong_trend_cutoff(self):
        with self.assertRaisesRegex(sync.ModelOutputError, "合并后日期"):
            sync.validate_incremental_model_output(
                self._values(),
                dt.date(2026, 3, 25),
                ["2026-03-23", "2026-03-24", "2026-03-25"],
                [],
                self._facts(),
                {"2026-03-23": "2026-03-23：已有记录。"},
                "病情发展趋势：截至2026-03-24，持续监护。",
            )
        with self.assertRaisesRegex(sync.ModelOutputError, "总结日期"):
            sync.validate_incremental_model_output(
                self._values(through_date="2026-03-24"),
                dt.date(2026, 3, 25),
                ["2026-03-24", "2026-03-25"],
                [],
                self._facts(),
                {"2026-03-24": "2026-03-24：已有记录。"},
                "病情发展趋势：截至2026-03-24，持续监护。",
            )

    def test_nonstandard_old_summary_uses_full_recalculation_fallback(self):
        summary_row = {
            "post_transfer_condition": "患者转入后继续监护治疗。",
            "summary_through_date": "2026-03-24",
        }
        rows = [{"archive_date": "2026-03-24"}]

        with mock.patch.object(sync, "call_json_model") as model_call:
            with self.assertRaises(sync.IncrementalSummaryUnavailable):
                sync.generate_incremental_daily_and_summary(
                    object(),
                    sync.ModelConfig("base", "key", "model", 1, 1, 1, 100, 100, 1000),
                    dt.date(2026, 3, 25),
                    self._facts(),
                    [],
                    rows,
                    summary_row,
                )
        model_call.assert_not_called()

    def test_one_combined_call_replaces_old_target_line(self):
        rows = [
            {"archive_date": "2026-03-23"},
            {"archive_date": "2026-03-24"},
        ]
        summary_row = {
            "post_transfer_condition": (
                "2026-03-23：前一日内容。\n"
                "2026-03-24：旧目标日内容。\n"
                "病情发展趋势：截至2026-03-24，旧趋势。"
            ),
            "summary_through_date": "2026-03-24",
        }
        config = sync.ModelConfig(
            "base", "key", "model", 1, 1, 1, 100, 100, 10000
        )

        def fake_call(
            client, received_config, messages, expected_keys, max_tokens, validator=None
        ):
            self.assertEqual(tuple(expected_keys), sync.INCREMENTAL_JSON_KEYS)
            self.assertNotIn("旧目标日内容", messages[-1]["content"])
            return validator(
                self._values(target_date="2026-03-24", through_date="2026-03-24")
            )

        with mock.patch.object(sync, "call_json_model", side_effect=fake_call) as call:
            _, result = sync.generate_incremental_daily_and_summary(
                object(),
                config,
                dt.date(2026, 3, 24),
                self._facts(),
                [],
                rows,
                summary_row,
            )

        self.assertEqual(call.call_count, 1)
        self.assertIn("2026-03-23：前一日内容。", result)
        self.assertIn("2026-03-24：当日病情按记录继续观察。", result)
        self.assertNotIn("旧目标日内容", result)

    def test_combined_json_rejects_missing_or_extra_fields(self):
        valid = self._values()
        self.assertEqual(
            set(sync.parse_exact_json(json.dumps(valid), sync.INCREMENTAL_JSON_KEYS)),
            set(sync.INCREMENTAL_JSON_KEYS),
        )
        for invalid in (
            {key: value for key, value in valid.items() if key != "trend"},
            {**valid, "unexpected": "value"},
        ):
            with self.assertRaises(sync.ModelOutputError):
                sync.parse_exact_json(json.dumps(invalid), sync.INCREMENTAL_JSON_KEYS)


class LongHistoryBatchingTests(unittest.TestCase):
    @staticmethod
    def _config(max_input_chars):
        return sync.ModelConfig(
            "base", "key", "model", 1, 1, 1, 4096, 8192, max_input_chars
        )

    def test_ninety_one_long_days_are_split_without_truncating_a_day(self):
        start = dt.date(2026, 1, 1)
        blocks = [
            (
                (start + dt.timedelta(days=index)).isoformat(),
                f"【{(start + dt.timedelta(days=index)).isoformat()}】\n"
                + "完整当日事实。" * 210,
            )
            for index in range(91)
        ]
        limit = 50000

        batches = sync.greedy_summary_batches(blocks, limit)

        self.assertGreater(len(batches), 1)
        self.assertEqual([item for batch in batches for item in batch], blocks)
        for batch in batches:
            _, _, messages = sync._history_batch_payload(batch)
            self.assertLessEqual(sync._message_chars(messages), limit)

    def test_day_count_limit_splits_even_when_text_is_short(self):
        blocks = [
            (f"2026-05-{day:02d}", f"【2026-05-{day:02d}】\n短事实")
            for day in range(1, 12)
        ]
        batches = sync.greedy_summary_batches(
            blocks, max_input_chars=100000, max_days_per_batch=4
        )
        self.assertEqual([len(batch) for batch in batches], [4, 4, 3])

    def test_trend_reduction_still_converges_when_day_batch_limit_is_one(self):
        dates = ["2026-05-01", "2026-05-02"]
        trends = [
            (date, date, f"病情发展趋势：截至{date}，当日持续观察。")
            for date in dates
        ]
        config = sync.ModelConfig(
            "base", "key", "model", 1, 1, 1, 100, 100, 5000, 1
        )

        def fake_call(
            client, received_config, messages, expected_keys, max_tokens, validator=None
        ):
            payload = {
                "post_transfer_condition":
                    "病情发展趋势：截至2026-05-02，按两日记录持续观察。"
            }
            return validator(payload) if validator else payload

        with mock.patch.object(sync, "call_json_model", side_effect=fake_call):
            result = sync.generate_global_trend(
                object(), config, trends, dates, [], "\n".join(dates)
            )
        self.assertIn("截至2026-05-02", result)

    def test_batched_generation_keeps_every_date_and_one_global_trend(self):
        start = dt.date(2026, 4, 1)
        blocks = [
            (
                (start + dt.timedelta(days=index)).isoformat(),
                f"【{(start + dt.timedelta(days=index)).isoformat()}】\n"
                + "病情事实。" * 180,
            )
            for index in range(25)
        ]
        expected_dates = [date for date, _ in blocks]
        config = self._config(5000)
        call_count = 0

        def fake_model_call(
            client,
            received_config,
            messages,
            expected_keys,
            max_tokens,
            validator=None,
        ):
            nonlocal call_count
            call_count += 1
            self.assertIs(received_config, config)
            self.assertLessEqual(sync._message_chars(messages), config.max_input_chars)
            if messages[0]["content"] == sync.TREND_ONLY_SYSTEM_PROMPT:
                mentioned_dates = sync.DATE_RE.findall(messages[-1]["content"])
                text = f"病情发展趋势：截至{mentioned_dates[-1]}，按记录持续观察。"
            else:
                batch_dates = sync.DATE_RE.findall(messages[-1]["content"])
                # The range sentence repeats the first and last date; the
                # bracketed day headings are the authoritative ordered set.
                batch_dates = re.findall(r"【(\d{4}-\d{2}-\d{2})】", messages[-1]["content"])
                text = "\n".join(
                    [
                        *(f"{date}：当日事实已整理。" for date in batch_dates),
                        f"病情发展趋势：截至{batch_dates[-1]}，本批按记录观察。",
                    ]
                )
            payload = {"post_transfer_condition": text}
            return validator(payload) if validator is not None else payload

        with mock.patch.object(sync, "call_json_model", side_effect=fake_model_call):
            result = sync.generate_post_transfer_condition(
                object(), config, blocks, identifiers=[]
            )

        result_dates = [
            match.group(1)
            for line in result.splitlines()[:-1]
            if (match := re.match(r"^(\d{4}-\d{2}-\d{2})：", line))
        ]
        self.assertEqual(result_dates, expected_dates)
        self.assertEqual(result.count("病情发展趋势："), 1)
        self.assertGreater(call_count, 2)

    def test_single_oversized_day_fails_before_model_call(self):
        blocks = [("2026-04-01", "【2026-04-01】\n" + "事实" * 5000)]
        config = self._config(1000)
        with mock.patch.object(sync, "call_json_model") as model_call:
            with self.assertRaises(sync.SyncError):
                sync.generate_post_transfer_condition(
                    object(), config, blocks, identifiers=[]
                )
        model_call.assert_not_called()

    def test_semantic_validator_failure_is_retried(self):
        class Completions:
            def __init__(self):
                self.calls = 0
                self.requests = []

            def create(self, **kwargs):
                self.calls += 1
                self.requests.append(kwargs)
                value = "bad" if self.calls == 1 else "good"
                message = types.SimpleNamespace(content=json.dumps({"value": value}))
                return types.SimpleNamespace(
                    choices=[types.SimpleNamespace(message=message)]
                )

        completions = Completions()
        client = types.SimpleNamespace(
            chat=types.SimpleNamespace(completions=completions)
        )
        config = sync.ModelConfig(
            "base", "key", "model", 1, 2, 0.001, 100, 100, 1000
        )

        def validate(payload):
            if payload["value"] != "good":
                raise sync.ModelOutputError("semantic mismatch")
            return payload["value"]

        with mock.patch.object(sync.time, "sleep"):
            result = sync.call_json_model(
                client,
                config,
                [{"role": "user", "content": "test"}],
                ("value",),
                100,
                validator=validate,
            )

        self.assertEqual(result, "good")
        self.assertEqual(completions.calls, 2)
        self.assertTrue(
            all(request["reasoning_effort"] == "none" for request in completions.requests)
        )


class ValidationRetryTests(unittest.TestCase):
    def test_date_failure_uses_specific_feedback_without_failed_draft(self):
        config=sync.ModelConfig("https://example.invalid/v1","synthetic","DeepSeek-V4-Flash",
                                1,2,0,128,128,5000)
        messages=[{"role":"user","content":"2026-03-24 synthetic source"}]
        key="progress_record"
        client=mock.Mock()

        def response(value):
            return types.SimpleNamespace(choices=[types.SimpleNamespace(
                finish_reason="stop",message=types.SimpleNamespace(content=json.dumps({key:value})))])

        create=client.chat.completions.create
        create.side_effect=[response("2026-03-30 unsupported draft"),response("2026-03-24 original day")]
        result=sync.call_json_model(client,config,messages,[key],128,validator=lambda payload:
            sync.validate_daily_model_output(payload,dt.date(2026,3,24),[],keys=[key]))
        self.assertEqual(result[key],"2026-03-24 original day")
        self.assertEqual(create.call_args_list[0].kwargs["messages"],messages)
        feedback=create.call_args_list[1].kwargs["messages"][-1]["content"]
        self.assertIn("只使用目标日",feedback)
        self.assertNotIn("2026-03-30",feedback)


class FakeTransactionConnection:
    def __init__(self):
        self.commits = 0
        self.rollbacks = 0

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def ping(self, reconnect=True):
        return None


class IdempotenceAndSummaryTests(unittest.TestCase):
    def test_prior_source_day_missing_from_table_is_detected(self):
        rows = [
            source_row(date="2026-03-23 00:00:00", info_id="1"),
            source_row(date="2026-03-24 00:00:00", info_id="2"),
        ]
        self.assertEqual(
            sync.missing_archive_dates(rows, [], dt.date(2026, 3, 24)),
            ["2026-03-23"],
        )

    def test_new_patient_with_only_target_day_has_no_history_gap(self):
        rows = [source_row(date="2026-03-24 00:00:00", info_id="1")]
        self.assertEqual(
            sync.missing_archive_dates(rows, [], dt.date(2026, 3, 24)),
            [],
        )

    def test_dry_run_marks_absent_patient_for_document_bootstrap(self):
        class Database:
            def fetch_patient_daily_archives(self, connection, patient_id):
                return []

        connection = FakeTransactionConnection()
        rows = [
            source_row(date="2026-03-23 00:00:00", info_id="1"),
            source_row(date="2026-03-24 00:00:00", info_id="2"),
        ]
        stats = sync.run_dry_run(
            Database(), connection, {"P001": rows}, dt.date(2026, 3, 24)
        )
        self.assertEqual(stats["patients"], 1)
        self.assertEqual(stats["new_patient_bootstraps"], 1)
        self.assertEqual(stats["gap_patients"], 0)
        self.assertEqual(stats["gap_days"], 0)
        self.assertEqual(stats["failed"], 0)
        self.assertEqual(connection.commits, 1)

    def test_dry_run_still_blocks_a_real_gap_in_an_existing_archive(self):
        class Database:
            def fetch_patient_daily_archives(self, connection, patient_id):
                return [{"archive_date": "2026-03-22"}]

        connection = FakeTransactionConnection()
        rows = [
            source_row(date="2026-03-23 00:00:00", info_id="1"),
            source_row(date="2026-03-24 00:00:00", info_id="2"),
        ]
        stats = sync.run_dry_run(
            Database(), connection, {"P001": rows}, dt.date(2026, 3, 24)
        )
        self.assertEqual(stats["patients"], 0)
        self.assertEqual(stats["new_patient_bootstraps"], 0)
        self.assertEqual(stats["gap_patients"], 1)
        self.assertEqual(stats["gap_days"], 1)

    def test_source_hash_match_skips_models_and_writes(self):
        row = source_row()
        source_hash = sync.source_rows_sha256([row])

        class Database:
            def __init__(self):
                self.through_date = "not-called"

            def fetch_patient_daily_archives(
                self, connection, patient_id, through_date=None
            ):
                self.through_date = through_date
                return [
                    {
                        "patient_id": patient_id,
                        "archive_date": dt.date(2026, 3, 24),
                        "source_sha256": source_hash,
                    }
                ]

        connection = FakeTransactionConnection()
        config = sync.ModelConfig("", "", "", 1, 1, 1, 1, 1, 100)

        database = Database()
        result = sync.sync_one_patient(
            database,
            connection,
            object(),
            config,
            "P001",
            dt.date(2026, 3, 24),
            [row],
        )

        self.assertEqual(result, "unchanged")
        self.assertIsNone(database.through_date)
        self.assertEqual(connection.commits, 1)
        self.assertEqual(connection.rollbacks, 0)

    def test_absent_patient_bootstraps_document_before_normal_sync(self):
        row = source_row()
        source_hash = sync.source_rows_sha256([row])

        class Database:
            def __init__(self):
                self.fetches = 0

            def fetch_patient_daily_archives(self, connection, patient_id):
                self.fetches += 1
                if self.fetches == 1:
                    return []
                return [
                    {
                        "patient_id": patient_id,
                        "archive_date": dt.date(2026, 3, 24),
                        "source_sha256": source_hash,
                    }
                ]

        connection = FakeTransactionConnection()
        config = sync.ModelConfig("", "", "", 1, 1, 1, 1, 1, 100)
        database = Database()
        with mock.patch(
            "bootstrap_patient_archive.ensure_patient_archive"
        ) as ensure:
            result = sync.sync_one_patient(
                database,
                connection,
                object(),
                config,
                "P001",
                dt.date(2026, 3, 24),
                [row],
            )

        ensure.assert_called_once_with(
            database,
            connection,
            "P001",
            [row],
            dt.date(2026, 3, 24),
        )
        self.assertEqual(result, "unchanged")
        self.assertEqual(database.fetches, 2)

    def test_missing_summary_is_initialized_then_only_post_condition_is_updated(self):
        history = [{"archive_date": "2026-03-24", "content_sha256": "a" * 64}]

        class Database:
            def __init__(self):
                self.exists = False
                self.stub = None
                self.updates = []

            def update_post_transfer_condition(self, connection, patient_id, text):
                if not self.exists:
                    raise KeyError(patient_id)
                self.updates.append((patient_id, text))

            def upsert_disease_summary(self, connection, row):
                self.stub = dict(row)
                self.exists = True

        database = Database()
        text = "病情发展趋势：截至2026-03-24，按当日档案继续监护治疗。"

        result = sync.update_or_create_post_transfer_condition(
            database, object(), "P001", text, history
        )

        self.assertEqual(result, "created")
        self.assertEqual(database.stub["first_section_type"], "转入原因")
        self.assertEqual(database.stub["post_transfer_condition"], "")
        self.assertEqual(
            database.stub["transfer_before_or_reason"],
            sync.MISSING_TRANSFER_CONTEXT,
        )
        self.assertEqual(database.updates, [("P001", text)])
        self.assertEqual(len(database.stub["source_sha256"]), 64)

    def test_summary_update_forwards_generation_metadata(self):
        class Database:
            def __init__(self):
                self.kwargs = None

            def update_post_transfer_condition(
                self, connection, patient_id, text, **kwargs
            ):
                self.kwargs = kwargs

        database = Database()
        metadata = {
            "summary_through_date": "2026-03-24",
            "daily_set_sha256_value": "b" * 64,
            "origin": "daily_job",
            "model_name": "test-model",
            "prompt_version": sync.SUMMARY_PROMPT_VERSION,
            "generation_status": "generated",
            "generated_at": dt.datetime(2026, 3, 25, 1, 2, 3),
        }

        result = sync.update_or_create_post_transfer_condition(
            database,
            object(),
            "P001",
            "病情文本",
            [],
            metadata=metadata,
        )

        self.assertEqual(result, "updated")
        self.assertEqual(database.kwargs, metadata)


class ParallelSyncTests(unittest.TestCase):
    def test_parallel_sync_aggregates_isolated_patient_outcomes(self):
        grouped = {
            "P001": [source_row("P001")],
            "P002": [source_row("P002")],
            "P003": [source_row("P003")],
        }

        def isolated(db, config, index, patient_id, rows, target_date, force):
            if patient_id == "P003":
                return {
                    "index": index,
                    "patient_id": patient_id,
                    "error_type": "SyncError",
                    "gap_dates": (),
                }
            return {
                "index": index,
                "patient_id": patient_id,
                "status": "created" if patient_id == "P001" else "unchanged",
            }

        config = sync.ModelConfig("", "", "", 1, 1, 1, 1, 1, 100)
        with mock.patch.object(sync, "_sync_one_isolated", side_effect=isolated):
            counters, return_code = sync.run_parallel_sync(
                object(),
                config,
                grouped,
                dt.date(2026, 3, 24),
                force=False,
                workers=2,
            )

        self.assertEqual(
            counters,
            {"created": 1, "updated": 0, "unchanged": 1, "failed": 1},
        )
        self.assertEqual(return_code, 1)


if __name__ == "__main__":
    unittest.main()

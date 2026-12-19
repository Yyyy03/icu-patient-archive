import importlib.util
import sys
from pathlib import Path

import pytest


SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "scripts"
    / "prepend_daily_records_to_deepseek_archives.py"
)
SPEC = importlib.util.spec_from_file_location(
    "prepend_daily_records_to_deepseek_archives", SCRIPT
)
module = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
sys.modules[SPEC.name] = module
SPEC.loader.exec_module(module)


def test_extract_daily_records_excludes_legacy_trend():
    source = (
        "2026-09-17：病情危重。\n"
        "2026-09-18：循环改善。\n"
        "病情发展趋势：这是旧版总结，不应复制。"
    )
    assert module.extract_daily_records(source) == (
        "2026-09-17：病情危重。\n2026-09-18：循环改善。"
    )


def test_extract_daily_records_accepts_date_block_without_trend_marker():
    source = "2026-09-18：继续机械通气。"
    assert module.extract_daily_records(source) == source


@pytest.mark.parametrize("source", ["", "病情发展趋势：仅有旧版总结。", "无日期内容。"])
def test_extract_daily_records_rejects_missing_daily_content(source):
    with pytest.raises(RuntimeError, match="legacy_daily_records"):
        module.extract_daily_records(source)


def test_daily_records_or_empty_accepts_explicit_legacy_no_daily_case():
    source = "病情发展趋势：原始每日建档未提供可整合的病情变化。"
    assert module.daily_records_or_empty(source) == ""


def test_daily_records_or_empty_still_rejects_unstructured_text():
    with pytest.raises(RuntimeError, match="legacy_daily_records_missing_date"):
        module.daily_records_or_empty("没有日期且没有趋势标记。")


def test_combine_preserves_enhanced_summary_body():
    daily = "2026-09-18：循环改善。"
    enhanced = "患者入ICU后接受循环支持，后逐步稳定。"
    combined = module.combine_daily_and_enhanced_summary(daily, enhanced)
    assert combined == daily + "\n病情发展趋势：" + enhanced
    actual_daily, actual_summary = module.split_combined_condition(combined)
    assert actual_daily == daily
    assert actual_summary == enhanced


def test_combine_does_not_duplicate_existing_trend_marker():
    daily = "2026-09-18：循环改善。"
    enhanced = "病情发展趋势：患者循环逐步稳定。"
    combined = module.combine_daily_and_enhanced_summary(daily, enhanced)
    assert combined.count("病情发展趋势：") == 1
    assert combined.endswith(enhanced)


def test_split_requires_trend_marker():
    with pytest.raises(RuntimeError, match="missing_trend_marker"):
        module.split_combined_condition("2026-09-18：循环改善。")

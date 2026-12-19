import importlib.util
import sys
from datetime import date
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "compare_deepseek_five_cases.py"
SPEC = importlib.util.spec_from_file_location("compare_deepseek_five_cases", SCRIPT)
module = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
sys.modules[SPEC.name] = module
SPEC.loader.exec_module(module)


def test_anonymize_text_removes_identifiers_and_relativizes_dates():
    text = (
        "患者姓名：张三，patient_id：ZY000000000001，手机号13800138000，"
        "2026-09-10 08:30入科，年龄67岁，床号12A。王小明主治医师查房。"
    )
    value = module.anonymize_text(
        text,
        {"张三", "ZY000000000001", "13800138000"},
        date(2026, 9, 10),
    )
    assert "张三" not in value
    assert "ZY000000000001" not in value
    assert "13800138000" not in value
    assert "2026-09-10" not in value
    assert "ICU D1" in value
    assert "67岁" not in value
    assert "老年患者" in value
    assert "12A" not in value
    assert "王小明" not in value


def test_anonymize_text_relativizes_month_day_without_year():
    value = module.anonymize_text(
        "术前CT（01-28），02-02 11:20完成手术。",
        (),
        date(2026, 2, 2),
    )
    assert "01-28" not in value
    assert "02-02" not in value
    assert "ICU D-4" in value
    assert "ICU D1 11:20" in value


def test_anonymize_text_relativizes_shorthand_month_day_range():
    value = module.anonymize_text(
        "心电图（11-06/07）复查。",
        (),
        date(2025, 11, 18),
    )
    assert "11-06/07" not in value
    assert "ICU D-11/ICU D-10" in value
    assert "calendar_date" not in module._privacy_findings(value, ())


def test_anonymize_text_preserves_decimal_and_removes_staff_facility_and_ward():
    value = module.anonymize_text(
        "东 南 大 学 附 属 中 大 医 院 科别 肾内科一 病区 209E肾科1 "
        "医务人员 王彬 科主任查房，Glu 09.3mmol/L，江北院区复查。",
        (),
        date(2026, 2, 2),
    )
    assert "中 大 医 院" not in value
    assert "209E" not in value
    assert "王彬" not in value
    assert "江北" not in value
    assert "09.3mmol/L" in value


def test_anonymize_text_preserves_lab_and_clock_ranges_that_resemble_dates():
    value = module.anonymize_text(
        "葡萄糖9.05-10.06mmol/L，白细胞10.10-12.19×10^9/L，"
        "08:05-08:08复查血气，CVP 12-14mmHg，白细胞09-10×10^9/L，"
        "呋塞米10-20mg/h；"
        "09-12完成CT。",
        (),
        date(2025, 9, 11),
    )
    assert "9.05-10.06mmol/L" in value
    assert "10.10-12.19×10^9/L" in value
    assert "08:05-08:08" in value
    assert "CVP 12-14mmHg" in value
    assert "09-10×10^9/L" in value
    assert "10-20mg/h" in value
    assert "calendar_date" not in module._privacy_findings(value, ())
    assert "09-12" not in value
    assert "ICU D2完成CT" in value


def test_parse_json_response_accepts_required_english_keys():
    result = module._parse_json_response(
        '{"post_transfer_condition":"病情A",'
        '"transfer_exam_results":"检查B"}'
    )
    assert result == {
        "post_transfer_condition": "病情A",
        "transfer_exam_results": "检查B",
    }


def test_privacy_guard_detects_calendar_date_and_patient_id():
    findings = module._privacy_findings(
        "2026-09-10 patient_id：ZY000000000001",
        (),
    )
    assert "calendar_date" in findings
    assert "identifier_pattern" in findings


def test_privacy_guard_ignores_numeric_token_inside_generated_icu_day_only():
    assert module._privacy_findings('{"icu_day":"ICU D12"}', {"12"}) == []
    findings = module._privacy_findings(
        '{"icu_day":"ICU D12","source":"床位仍为12"}',
        {"12"},
    )
    assert "known_identifier" in findings


def test_choose_candidates_contains_both_strata():
    values = []
    for category in (module.CATEGORY_WITH_PRE, module.CATEGORY_WITHOUT_PRE):
        for index in range(4):
            values.append(
                module.Candidate(
                    path=Path(f"{category}-{index}.docx"),
                    category=category,
                    patient_id=f"p-{category}-{index}",
                    daily_count=3,
                    source_chars=1500,
                )
            )
    selected = module.choose_candidates(values, 42)
    assert len(selected) == 5
    assert {item.category for item in selected} == {
        module.CATEGORY_WITH_PRE,
        module.CATEGORY_WITHOUT_PRE,
    }

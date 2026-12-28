import importlib.util
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from docx import Document


SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "scripts"
    / "regenerate_deepseek_fifth_chapters.py"
)
SPEC = importlib.util.spec_from_file_location(
    "regenerate_deepseek_fifth_chapters", SCRIPT
)
module = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
sys.modules[SPEC.name] = module
SPEC.loader.exec_module(module)


def test_source_units_and_packing_preserve_all_source_text():
    context = {
        "transfer_or_pre_icu_source": "转入资料" * 100,
        "daily_archives": [
            {
                "icu_day": "ICU D1",
                "rounds_record": "查房内容" * 200,
                "monitoring_data": "监测内容" * 150,
            }
        ],
    }
    units = module.source_units(context, 180)
    chunks = module.pack_units(units, 500)
    assert len(chunks) > 1
    transfer = "".join(
        unit["text"]
        for unit in units
        if unit.get("source") == "transfer_or_pre_icu_source"
    )
    rounds = "".join(
        unit["text"] for unit in units if unit.get("field") == "rounds_record"
    )
    monitoring = "".join(
        unit["text"] for unit in units if unit.get("field") == "monitoring_data"
    )
    assert transfer == context["transfer_or_pre_icu_source"]
    assert rounds == context["daily_archives"][0]["rounds_record"]
    assert monitoring == context["daily_archives"][0]["monitoring_data"]


def test_restore_relative_dates_uses_real_anchor():
    value = module.restore_relative_dates(
        "ICU D1病情危重，D3好转，ICU D-1完成检查。",
        date(2026, 9, 10),
        {-1, 1, 3},
    )
    assert value == "2026-09-10病情危重，2026-09-12好转，2026-09-08完成检查。"


def test_restore_relative_dates_rejects_unknown_day():
    with pytest.raises(ValueError, match="unknown relative day"):
        module.restore_relative_dates("ICU D2病情变化。", date(2026, 9, 10), {1})


def test_validate_model_result_rejects_unknown_day_and_template_phrase():
    valid = {
        "post_transfer_condition": "ICU D1接受监护治疗。",
        "transfer_exam_results": "ICU D1影像学提示肺部感染。",
    }
    assert module._validate_model_result(valid, allowed_days={1}) == valid
    with pytest.raises(RuntimeError, match="unknown_relative_day"):
        module._validate_model_result(
            {**valid, "post_transfer_condition": "ICU D2病情恶化。"},
            allowed_days={1},
        )
    with pytest.raises(RuntimeError, match="forbidden_template_phrase"):
        module._validate_model_result(
            {**valid, "post_transfer_condition": "重点问题：感染。"},
            allowed_days={1},
        )


def test_validate_model_result_allows_bare_laboratory_range():
    result = {
        "post_transfer_condition": "ICU D1接受监护治疗。",
        "transfer_exam_results": "白细胞计数维持在09-10×10^9/L。",
    }
    assert module._validate_model_result(result, allowed_days={1}) == result


def test_default_model_is_the_blind_comparison_model():
    assert module.DEFAULT_MODEL == "DeepSeek-V4.1-Flash"
    assert module.DEFAULT_MODEL == module.blind.DEFAULT_MODEL


def test_patient_ref_does_not_expose_source_filename(tmp_path):
    root = tmp_path / "root"
    path = root / module.CATEGORIES[0] / "ZY123456_某患者_档案.docx"
    path.parent.mkdir(parents=True)
    value = module._patient_ref(root, path)
    assert len(value) == 12
    assert "ZY123456" not in value
    assert "某患者" not in value


def test_repair_missing_section_properties_restores_archive_a4_geometry(tmp_path):
    source = tmp_path / "source.docx"
    output = tmp_path / "output.docx"
    source_doc = Document()
    source_doc.add_paragraph("source")
    source_doc.element.body.remove(source_doc.element.body.sectPr)
    source_doc.save(source)
    output_doc = Document()
    output_doc.add_paragraph("output")
    output_doc.element.body.remove(output_doc.element.body.sectPr)
    output_doc.save(output)

    assert module.repair_missing_section_properties(source, output) is True
    repaired = Document(output)
    assert repaired.element.body.sectPr is not None
    assert abs(repaired.sections[0].page_width - module.Mm(210)) < 1000
    assert abs(repaired.sections[0].page_height - module.Mm(297)) < 1000
    assert abs(repaired.sections[0].top_margin - module.Mm(22)) < 1000
    assert abs(repaired.sections[0].bottom_margin - module.Mm(20)) < 1000
    assert module.repair_missing_section_properties(source, output) is False


def test_write_archive_repairs_new_file_before_structural_validation(
    tmp_path, monkeypatch
):
    source = tmp_path / "source.docx"
    output_root = tmp_path / "output"
    output = output_root / module.CATEGORIES[0] / "ZY123456_某患者_档案.docx"

    source_doc = Document()
    source_doc.add_paragraph("源病例")
    source_doc.sections[0].footer.paragraphs[0].text = "第 1 页"
    source_doc.element.body.remove(source_doc.element.body.sectPr)
    source_doc.save(source)

    task = module.ArchiveTask(
        source_path=source,
        output_path=output,
        category=module.CATEGORIES[0],
        patient_ref="anonymous-ref",
    )
    prepared = module.PreparedCase(
        task=task,
        source_context={},
        anchor=date(2026, 9, 10),
        allowed_days={1},
        source_chars=0,
        structured_daily=True,
    )

    monkeypatch.setattr(module.disease, "extract_section5_parts", lambda _doc: {"x": "y"})
    monkeypatch.setattr(module.disease, "write_section5", lambda _doc, _parts: None)

    def parse_after_repair(path, _root):
        written = Document(path)
        sect_pr = written.element.body.sectPr
        assert sect_pr is not None
        footer_refs = sect_pr.findall(module.qn("w:footerReference"))
        assert len(footer_refs) == 1
        footer_rid = footer_refs[0].get(module.qn("r:id"))
        assert footer_rid in written.part.rels
        assert written.part.rels[footer_rid].reltype == module.RT.FOOTER
        return SimpleNamespace(
            is_valid=True,
            errors=[],
            summary_row={
                "post_transfer_condition": "2026-09-10病情危重。",
                "transfer_exam_results": "2026-09-10胸部CT异常。",
            },
        )

    monkeypatch.setattr(module.archive_parser, "parse_patient_archive", parse_after_repair)

    digest = module.write_archive(
        prepared,
        {
            "post_transfer_condition": "ICU D1病情危重。",
            "transfer_exam_results": "ICU D1胸部CT异常。",
        },
        output_root,
    )

    assert output.exists()
    assert digest == module.archive_parser.sha256_file(output)
    written = Document(output)
    assert abs(written.sections[0].page_width - module.Mm(210)) < 1000
    assert abs(written.sections[0].page_height - module.Mm(297)) < 1000


def test_flexible_parser_accepts_array_values_and_nested_result():
    parsed = module._parse_flexible_model_response(
        '{"result":{"转入后病情":["ICU D1病情危重。","ICU D2改善。"],'
        '"重要检查结果":["胸部CT提示感染。"]}}'
    )
    assert parsed == {
        "post_transfer_condition": "ICU D1病情危重。\nICU D2改善。",
        "transfer_exam_results": "胸部CT提示感染。",
    }


def test_flexible_parser_accepts_labeled_plain_text():
    parsed = module._parse_flexible_model_response(
        "转入后病情：ICU D1接受监护。\n重要检查结果：ICU D1胸部CT异常。"
    )
    assert parsed == {
        "post_transfer_condition": "ICU D1接受监护。",
        "transfer_exam_results": "ICU D1胸部CT异常。",
    }


def _prepared_with_daily_rows(rows):
    task = module.ArchiveTask(
        source_path=Path("source.docx"),
        output_path=Path("output.docx"),
        category=module.CATEGORIES[1],
        patient_ref="anonymous-ref",
    )
    return module.PreparedCase(
        task=task,
        source_context={
            "transfer_or_pre_icu_source": "",
            "daily_archives": rows,
        },
        anchor=date(2026, 9, 10),
        allowed_days={1, 2, 3},
        source_chars=0,
        structured_daily=True,
    )


def test_quality_gate_requires_final_day_death_and_critical_lactate():
    prepared = _prepared_with_daily_rows(
        [
            {"icu_day": "ICU D1", "progress_record": "气管插管机械通气。"},
            {"icu_day": "ICU D2", "progress_record": "继续抗感染治疗。"},
            {
                "icu_day": "ICU D3",
                "orders_execution": "ICU D3 18:17宣布临床死亡。",
                "abnormal_labs_summary": "Lac 8.2mmol/L（高危急）。",
            },
        ]
    )
    result = {
        "post_transfer_condition": "ICU D1气管插管，ICU D2病情稳定。",
        "transfer_exam_results": "乳酸曾升高。",
    }
    issues = module.validate_summary_quality(prepared, result)
    assert "missing_required_day:ICU_D3:death" in issues
    assert "missing_required_day:ICU_D3:critical_lactate" in issues


def test_quality_ledger_uses_explicit_death_day_from_source_text():
    prepared = _prepared_with_daily_rows(
        [
            {
                "icu_day": "ICU D19",
                "orders_execution": "于ICU D20日00:07宣布临床死亡。",
            }
        ]
    )
    prepared.allowed_days = {19, 20}
    death_facts = [
        fact
        for fact in module.build_quality_ledger(prepared)["required_facts"]
        if fact["event"] == "death"
    ]
    assert [fact["icu_day"] for fact in death_facts] == [20]


def test_quality_gate_accepts_covered_final_events():
    prepared = _prepared_with_daily_rows(
        [
            {"icu_day": "ICU D1", "progress_record": "气管插管机械通气。"},
            {
                "icu_day": "ICU D2",
                "orders_execution": "行腹腔脓肿切开引流术。",
            },
            {
                "icu_day": "ICU D3",
                "orders_execution": "转外科继续治疗。",
                "abnormal_labs_summary": "Lac 5.2mmol/L（高危急）。",
            },
        ]
    )
    result = {
        "post_transfer_condition": (
            "ICU D1气管插管机械通气。ICU D2行腹腔脓肿切开引流术。"
            "ICU D3乳酸升至5.2mmol/L，转外科继续治疗。"
        ),
        "transfer_exam_results": "乳酸最高5.2mmol/L。",
    }
    assert module.validate_summary_quality(prepared, result) == []


def test_quality_gate_rejects_stable_word_with_final_adverse_fact():
    prepared = _prepared_with_daily_rows(
        [
            {"icu_day": "ICU D1", "progress_record": "继续监护。"},
            {"icu_day": "ICU D2", "progress_record": "继续监护。"},
            {
                "icu_day": "ICU D3",
                "abnormal_labs_summary": "Lac 8.6mmol/L（高危急）。",
            },
        ]
    )
    result = {
        "post_transfer_condition": "ICU D3乳酸升至8.6mmol/L，但病情相对稳定。",
        "transfer_exam_results": "ICU D3乳酸8.6mmol/L。",
    }
    issues = module.validate_summary_quality(prepared, result)
    assert any(issue.startswith("stable_conflicts_with_final_adverse_fact") for issue in issues)


def test_quality_gate_rejects_editorial_question_and_unsupported_death():
    prepared = _prepared_with_daily_rows(
        [{"icu_day": "ICU D1", "progress_record": "转心外科继续治疗。"}]
    )
    result = {
        "post_transfer_condition": "ICU D1死亡出科或转科？",
        "transfer_exam_results": "未见新增检查。",
    }
    issues = module.validate_summary_quality(prepared, result)
    assert "unresolved_question_or_editorial_doubt" in issues
    assert "unsupported_outcome:death" in issues


def test_finalize_rewrites_questioned_findings_without_losing_uncertainty():
    prepared = _prepared_with_daily_rows(
        [{"icu_day": "ICU D1", "progress_record": "继续监护。"}]
    )
    result = {
        "post_transfer_condition": "ICU D1血压141-153/53-？mmHg。",
        "transfer_exam_results": "心电图示交界性逸搏心律？。",
    }
    repaired = module.finalize_residual_quality_issues(prepared, result)
    serialized = str(repaired)
    assert "?" not in serialized and "？" not in serialized
    assert "141-153/53mmHg（舒张压上限未完整记录）" in serialized
    assert "疑似交界性逸搏心律" in serialized
    assert module.validate_summary_quality(prepared, repaired) == []


def test_quality_gate_uses_g_per_dl_threshold_for_hemoglobin():
    prepared = _prepared_with_daily_rows(
        [
            {"icu_day": "ICU D1", "abnormal_labs_summary": "血红蛋白9.0g/dL（低）。"},
            {"icu_day": "ICU D2", "abnormal_labs_summary": "血红蛋白5.8g/dL（低危急）。"},
        ]
    )
    ledger = module.build_quality_ledger(prepared)
    facts = [
        (item["icu_day"], item["event"])
        for item in ledger["required_facts"]
    ]
    assert (1, "critical_hemoglobin") not in facts
    assert (2, "critical_hemoglobin") in facts


def test_quality_gate_accepts_mechanical_ventilation_as_intubation_support():
    prepared = _prepared_with_daily_rows(
        [{"icu_day": "ICU D1", "progress_record": "气管插管接呼吸机机械通气。"}]
    )
    result = {
        "post_transfer_condition": "患者入科后接受机械通气。",
        "transfer_exam_results": "双肺呼吸音粗。",
    }
    assert module.validate_summary_quality(prepared, result) == []


def test_quality_ledger_does_not_assign_historical_operation_to_current_day():
    prepared = _prepared_with_daily_rows(
        [
            {
                "icu_day": "ICU D15",
                "progress_record": "出院记录：入院后于ICU D-7行右人工股骨头置换术。",
            }
        ]
    )
    prepared.allowed_days = {-7, 15}
    facts = module.build_quality_ledger(prepared)["required_facts"]
    assert not any(
        fact["event"] == "operation" and fact["icu_day"] == 15
        for fact in facts
    )


def test_quality_ledger_does_not_promote_shock_risk_to_confirmed_shock():
    prepared = _prepared_with_daily_rows(
        [
            {
                "icu_day": "ICU D1",
                "progress_record": (
                    "肺部感染仍有进展可能，必要时需插管，并有继发脓毒症、"
                    "休克风险，已告知家属。"
                ),
            }
        ]
    )
    ledger = module.build_quality_ledger(prepared)
    assert "shock" not in ledger["source_events"]
    assert module._summary_has_event("shock", "仍有继发休克风险。") is False
    assert module._summary_has_event("shock", "发生感染性休克，予升压治疗。") is True
    assert module._summary_has_event(
        "shock", "心肌梗死可能；发生心源性休克。"
    ) is True


def test_quality_ledger_keeps_only_latest_repeated_final_disposition():
    prepared = _prepared_with_daily_rows(
        [
            {"icu_day": "ICU D1", "progress_record": "继续监护。"},
            {"icu_day": "ICU D2", "orders_execution": "今日出院，转外科。"},
            {"icu_day": "ICU D3", "orders_execution": "今日出院，转外科。"},
        ]
    )
    facts = module.build_quality_ledger(prepared)["required_facts"]
    disposition_days = [
        item["icu_day"] for item in facts if item["event"] == "disposition"
    ]
    assert disposition_days == [3]


def test_quality_ledger_keeps_only_latest_repeated_death():
    prepared = _prepared_with_daily_rows(
        [
            {"icu_day": "ICU D1", "progress_record": "继续监护。"},
            {"icu_day": "ICU D2", "orders_execution": "病情恶化，死亡出科。"},
            {"icu_day": "ICU D3", "orders_execution": "病情恶化，死亡出科。"},
        ]
    )
    facts = module.build_quality_ledger(prepared)["required_facts"]
    death_days = [item["icu_day"] for item in facts if item["event"] == "death"]
    assert death_days == [3]


def test_quality_ledger_death_suppresses_same_course_disposition_template():
    prepared = _prepared_with_daily_rows(
        [
            {"icu_day": "ICU D1", "progress_record": "继续监护。"},
            {
                "icu_day": "ICU D2",
                "orders_execution": "ICU D2 今日出院。抢救无效，死亡出科。",
            },
        ]
    )
    facts = module.build_quality_ledger(prepared)["required_facts"]
    assert any(item["event"] == "death" for item in facts)
    assert not any(item["event"] == "disposition" for item in facts)


def test_quality_ledger_marks_same_day_critical_fact_as_preterminal():
    prepared = _prepared_with_daily_rows(
        [
            {"icu_day": "ICU D1", "progress_record": "继续监护。"},
            {
                "icu_day": "ICU D2",
                "orders_execution": "抢救无效，死亡出科。",
                "abnormal_labs_summary": "氧分压45mmHg（低危急）。",
            },
        ]
    )
    facts = module.build_quality_ledger(prepared)["required_facts"]
    oxygen = next(item for item in facts if item["event"] == "critical_oxygen")
    assert oxygen["terminal_context"] is True
    assert module._required_fact_clause(oxygen).startswith("死亡前氧分压")


def test_quality_ledger_neurologic_event_prefers_current_exam_over_diagnosis_list():
    prepared = _prepared_with_daily_rows(
        [
            {"icu_day": "ICU D1", "progress_record": "继续监护。"},
            {
                "icu_day": "ICU D2",
                "progress_record": (
                    "目前诊断：蛛网膜下腔出血、脑疝形成。"
                    "患者持续中昏迷，双侧瞳孔不等大。"
                ),
            },
        ]
    )
    facts = module.build_quality_ledger(prepared)["required_facts"]
    neurologic = next(item for item in facts if item["event"] == "neurologic")
    assert "昏迷" in neurologic["source_match"]
    assert "脑疝" not in neurologic["source_match"]
    assert module._required_fact_clause(neurologic) == "仍处于中昏迷状态。"


def test_inject_missing_required_facts_adds_source_grounded_clauses_in_day_order():
    prepared = _prepared_with_daily_rows(
        [
            {"icu_day": "ICU D1", "progress_record": "气管插管机械通气。"},
            {"icu_day": "ICU D2", "progress_record": "继续监护。"},
            {
                "icu_day": "ICU D3",
                "orders_execution": "转外科继续治疗。",
                "abnormal_labs_summary": "Lac 6.2mmol/L（高危急）。",
            },
        ]
    )
    current = {
        "post_transfer_condition": "ICU D2：继续监护。",
        "transfer_exam_results": "乳酸曾升高。",
    }
    repaired, inserted = module.inject_missing_required_facts(prepared, current)
    assert inserted == 3
    assert repaired["post_transfer_condition"].index("ICU D1") < repaired["post_transfer_condition"].index("ICU D2")
    assert repaired["post_transfer_condition"].index("ICU D2") < repaired["post_transfer_condition"].index("ICU D3")
    assert "机械通气" in repaired["post_transfer_condition"]
    assert "6.2mmol/L" in repaired["post_transfer_condition"]
    assert "转外科" in repaired["post_transfer_condition"]
    assert module.validate_summary_quality(prepared, repaired) == []


def test_inject_missing_required_facts_merges_with_existing_day_segment():
    prepared = _prepared_with_daily_rows(
        [
            {"icu_day": "ICU D1", "progress_record": "继续监护。"},
            {
                "icu_day": "ICU D2",
                "abnormal_labs_summary": "氧分压 45mmHg（低危急）。",
            },
        ]
    )
    current = {
        "post_transfer_condition": "ICU D1：继续监护。ICU D2：呼吸困难。",
        "transfer_exam_results": "氧合下降。",
    }
    repaired, inserted = module.inject_missing_required_facts(prepared, current)
    assert inserted == 1
    assert repaired["post_transfer_condition"].count("ICU D2") == 1
    assert "45mmHg" in repaired["post_transfer_condition"]
    assert module.validate_summary_quality(prepared, repaired) == []


def test_insert_day_clause_uses_last_repeated_day_without_splitting_sentence():
    text = "ICU D2：病情恶化，最终于ICU D2死亡。"
    repaired = module._insert_day_clause(text, 2, "乳酸危急升高至8.0mmol/L。")
    assert "最终于；" not in repaired
    assert "ICU D2死亡；乳酸危急升高至8.0mmol/L。" in repaired


def test_insert_day_clause_does_not_break_icu_day_range():
    text = "ICU D20病情变化。ICU D24-ICU D26病情逐步改善。"
    repaired = module._insert_day_clause(text, 24, "行气管切开。")
    assert "ICU D24-；" not in repaired
    assert "ICU D24：行气管切开。 ICU D24-ICU D26" in repaired


def test_quality_gate_requires_final_course_coverage_for_large_gap():
    prepared = _prepared_with_daily_rows(
        [
            {"icu_day": f"ICU D{day}", "progress_record": "继续监护。"}
            for day in range(1, 11)
        ]
    )
    prepared.allowed_days = set(range(1, 11))
    result = {
        "post_transfer_condition": "ICU D1病情危重。ICU D2继续治疗。",
        "transfer_exam_results": "入科检查提示异常。",
    }
    issues = module.validate_summary_quality(prepared, result)
    assert "missing_final_course_coverage:ICU_D2->ICU_D10" in issues
    assert module.quality_requires_full_regeneration(issues) is True


def test_finalize_adds_source_bounded_final_course_fallback():
    prepared = _prepared_with_daily_rows(
        [
            {"icu_day": f"ICU D{day}", "progress_record": "继续监护。"}
            for day in range(1, 11)
        ]
    )
    prepared.allowed_days = set(range(1, 11))
    result = {
        "post_transfer_condition": "ICU D1病情危重。ICU D2继续治疗。",
        "transfer_exam_results": "重要检查结果见病程。",
    }
    repaired = module.finalize_residual_quality_issues(prepared, result)
    assert "ICU D10" in repaired["post_transfer_condition"]
    assert module.validate_summary_quality(prepared, repaired) == []


def test_finalize_refits_condition_after_required_fact_injection():
    prepared = _prepared_with_daily_rows(
        [
            {"icu_day": "ICU D1", "progress_record": "继续监护。"},
            {
                "icu_day": "ICU D2",
                "orders_execution": "转外科并行气管切开术。",
                "abnormal_labs_summary": "Lac 8.2mmol/L（高危急）。",
            },
        ]
    )
    result = {
        "post_transfer_condition": "ICU D1继续监护。" + ("病情变化，继续治疗。" * 250),
        "transfer_exam_results": "重要检查结果见病程。",
    }
    repaired = module.finalize_residual_quality_issues(prepared, result)
    assert len(repaired["post_transfer_condition"]) <= 1800
    assert module.validate_summary_quality(prepared, repaired) == []


def test_quality_gate_accepts_summary_covering_one_of_final_two_days():
    prepared = _prepared_with_daily_rows(
        [
            {"icu_day": f"ICU D{day}", "progress_record": "继续监护。"}
            for day in range(1, 11)
        ]
    )
    prepared.allowed_days = set(range(1, 11))
    result = {
        "post_transfer_condition": "ICU D1病情危重。ICU D9病情仍需监护。",
        "transfer_exam_results": "重要检查结果见病程。",
    }
    issues = module.validate_summary_quality(prepared, result)
    assert not any(issue.startswith("missing_final_course_coverage:") for issue in issues)


def test_quality_gate_accepts_sparse_but_source_backed_late_day():
    prepared = _prepared_with_daily_rows(
        [
            {"icu_day": "ICU D1", "progress_record": "继续监护。"},
            {"icu_day": "ICU D38", "progress_record": "转科继续治疗。"},
        ]
    )
    prepared.allowed_days = {1, 38}
    result = {
        "post_transfer_condition": "ICU D1接受监护，ICU D38转科继续治疗。",
        "transfer_exam_results": "ICU D1完成入科检查。",
    }
    assert not any(
        issue.startswith("summary_uses_unknown_day:")
        for issue in module.validate_summary_quality(prepared, result)
    )


def test_quality_gate_rejects_unknown_day_in_exam_section():
    prepared = _prepared_with_daily_rows(
        [{"icu_day": "ICU D1", "progress_record": "继续监护。"}]
    )
    prepared.allowed_days = {1}
    result = {
        "post_transfer_condition": "ICU D1接受监护。",
        "transfer_exam_results": "ICU D-115葡萄糖升高。",
    }
    assert "summary_uses_unknown_day:ICU_D-115" in module.validate_summary_quality(
        prepared, result
    )


def test_finalize_rewrites_unsupported_relative_days_without_inventing_dates():
    prepared = _prepared_with_daily_rows(
        [{"icu_day": "ICU D1", "progress_record": "继续监护。"}]
    )
    prepared.allowed_days = {1}
    result = {
        "post_transfer_condition": "ICU D0行手术，ICU D1转入监护。",
        "transfer_exam_results": "ICU D38复查影像。",
    }
    repaired = module.finalize_residual_quality_issues(prepared, result)
    assert "入ICU前行手术" in repaired["post_transfer_condition"]
    assert "住院期间复查影像" in repaired["transfer_exam_results"]
    assert module.validate_summary_quality(prepared, repaired) == []


def test_finalize_residual_quality_issues_resolves_stable_conflict_and_exam_length():
    prepared = _prepared_with_daily_rows(
        [
            {"icu_day": "ICU D1", "progress_record": "继续监护。"},
            {
                "icu_day": "ICU D2",
                "abnormal_labs_summary": "血红蛋白52g/L（低危急）。",
            },
        ]
    )
    current = {
        "post_transfer_condition": "ICU D2：血红蛋白降至52g/L，但病情相对稳定。",
        "transfer_exam_results": ("检查结果提示异常。" * 300),
    }
    repaired = module.finalize_residual_quality_issues(prepared, current)
    assert "病情相对稳定" not in repaired["post_transfer_condition"]
    assert "仍需严密监护" in repaired["post_transfer_condition"]
    assert len(repaired["transfer_exam_results"]) <= 1600
    assert module.validate_summary_quality(prepared, repaired) == []


def test_truncate_without_sentence_boundary_never_exceeds_limit():
    value = module._truncate_at_sentence_boundary("异常" * 1000, 1600)
    assert len(value) <= 1600
    assert value.endswith("。")


def test_finalize_residual_quality_issues_removes_unsupported_death_but_keeps_risk():
    prepared = _prepared_with_daily_rows(
        [
            {"icu_day": "ICU D1", "progress_record": "病情危重，死亡风险极大。"},
            {"icu_day": "ICU D2", "orders_execution": "今日出院。"},
        ]
    )
    current = {
        "post_transfer_condition": (
            "ICU D1病情危重，死亡风险极大。"
            "ICU D2循环难以维持，最终于ICU D2死亡；今日出院。"
        ),
        "transfer_exam_results": "重要检查提示异常。",
    }
    assert "unsupported_outcome:death" in module.validate_summary_quality(prepared, current)
    repaired = module.finalize_residual_quality_issues(prepared, current)
    assert "死亡风险极大" in repaired["post_transfer_condition"]
    assert "于ICU D2死亡" not in repaired["post_transfer_condition"]
    assert module.validate_summary_quality(prepared, repaired) == []


def test_quality_gate_does_not_treat_death_possibility_as_death_outcome():
    prepared = _prepared_with_daily_rows(
        [
            {
                "icu_day": "ICU D1",
                "progress_record": (
                    "病情危重，仍有不可预期变化导致患者死亡可能。"
                    "由于病情可能反复，甚至死亡可能。"
                ),
            }
        ]
    )
    ledger = module.build_quality_ledger(prepared)
    assert "death" not in ledger["source_events"]


def test_enforce_summary_quality_applies_residual_cleanup_without_model_call(monkeypatch):
    prepared = _prepared_with_daily_rows(
        [
            {"icu_day": "ICU D1", "progress_record": "继续监护。"},
            {
                "icu_day": "ICU D2",
                "abnormal_labs_summary": "Lac 6.8mmol/L（高危急）。",
            },
        ]
    )
    current = {
        "post_transfer_condition": "ICU D2：乳酸6.8mmol/L，但病情相对稳定。",
        "transfer_exam_results": "检查结果异常。" * 300,
    }
    model_result = dict(current)
    called = []

    def fake_repair(*_args, **_kwargs):
        called.append(True)
        return model_result

    monkeypatch.setattr(module, "repair_summary_quality", fake_repair)
    repaired, calls = module.enforce_summary_quality(
        prepared,
        current,
        config={},
        model="test-model",
        timeout_seconds=1,
        max_retries=1,
        max_tokens=100,
    )
    assert calls == 0
    assert len(called) == 0
    assert module.validate_summary_quality(prepared, repaired) == []


def test_repair_summary_quality_caps_output_tokens_to_character_budget(monkeypatch):
    prepared = _prepared_with_daily_rows(
        [
            {"icu_day": f"ICU D{day}", "progress_record": "继续监护。"}
            for day in range(1, 15)
        ]
    )
    prepared.allowed_days = set(range(1, 15))
    captured = {}

    def fake_request_json(**kwargs):
        captured.update(kwargs)
        return {
            "post_transfer_condition": "ICU D14继续监护。",
            "transfer_exam_results": "重要检查结果。",
        }

    monkeypatch.setattr(module, "request_json", fake_request_json)
    module.repair_summary_quality(
        prepared,
        {
            "post_transfer_condition": "ICU D14继续监护。",
            "transfer_exam_results": "重要检查结果。",
        },
        ["exam_summary_too_long:3000>2000"],
        config={},
        model="test-model",
        timeout_seconds=1,
        max_retries=1,
        max_tokens=8192,
    )
    assert captured["max_tokens"] == 5112


def test_enforce_summary_quality_polishes_three_or_more_injected_facts(monkeypatch):
    prepared = _prepared_with_daily_rows(
        [
            {"icu_day": "ICU D1", "progress_record": "气管插管机械通气。"},
            {"icu_day": "ICU D2", "progress_record": "行气管切开。"},
            {"icu_day": "ICU D3", "progress_record": "行CRRT治疗。"},
        ]
    )
    current = {
        "post_transfer_condition": "ICU D1病情危重。ICU D3继续监护。",
        "transfer_exam_results": "重要检查结果。",
    }
    captured = {}

    def fake_repair(_prepared, result, issues, **_kwargs):
        captured["issues"] = issues
        return result

    monkeypatch.setattr(module, "repair_summary_quality", fake_repair)
    repaired, calls = module.enforce_summary_quality(
        prepared,
        current,
        config={},
        model="test-model",
        timeout_seconds=1,
        max_retries=1,
        max_tokens=100,
    )
    assert calls == 1
    assert captured["issues"] == ["integrate_injected_required_facts"]
    assert module.validate_summary_quality(prepared, repaired) == []

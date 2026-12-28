#!/usr/bin/env python3
"""Regenerate the two evaluated section-5 summaries for every ICU archive.

The pipeline mirrors the blinded five-case comparison: it removes direct
identifiers, converts calendar dates to relative ICU days, never sends the
existing fifth chapter to the model, and disables proxy-environment use.
Short cases are summarized in one request.  Long cases are summarized in
date-aware chunks and then consolidated by the same model so no source chunk
is silently discarded.

Successful DOCX files are written atomically to a new two-category output
tree.  Existing output files are skipped, which makes the command resumable.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Optional

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.shared import Mm
from docx.table import Table
from docx.text.paragraph import Paragraph


SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import build_disease_summaries as disease  # noqa: E402
import compare_deepseek_five_cases as blind  # noqa: E402
import import_patient_archives_to_db as archive_parser  # noqa: E402


DEFAULT_SOURCE_ROOT = Path(
    "output/patient_archives_template_style_20260909_repaired_20260913_"
    "semantic_no_first_day_patient_info/修复后Word"
)
DEFAULT_OUTPUT_ROOT = Path("output/patient_archives_deepseek_chapter5_20260914")
DEFAULT_MODEL = "DeepSeek-V4.1-Flash"
DEFAULT_WORKERS = 16
DEFAULT_MAX_INPUT_CHARS = 24_000
DEFAULT_MAX_TOKENS = 8192
CATEGORIES = (blind.CATEGORY_WITH_PRE, blind.CATEGORY_WITHOUT_PRE)
DAILY_FIELDS = (
    "daily_overview",
    "orders_execution",
    "rounds_record",
    "progress_record",
    "abnormal_labs_summary",
    "monitoring_data",
)
RELATIVE_DAY_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:ICU\s*)?D(?P<day>-?\d+)(?!\d)",
    re.IGNORECASE,
)
SECTION_ONE_RE = re.compile(r"^1(?:\.|、|\s)")
SECTION_TWO_RE = re.compile(r"^2(?:\.|、|\s)")
SECTION_FIVE_RE = re.compile(r"^5(?:\.|、|\s)")


MAP_SYSTEM_PROMPT = blind.SYSTEM_PROMPT + """

补充说明：本次输入可能只是同一病例的一部分。请只总结当前片段中明确存在的事实；
不要因为片段不完整而推测其他日期、检查或结局。"""

CONSOLIDATE_SYSTEM_PROMPT = """你是一名资深重症医学科医师。以下材料是同一病例不同源记录片段的独立摘要。
请在不新增事实的前提下去重、合并并重写第五章中的两个部分。

选择原则：
1. 只保留会影响病情判断、治疗方向、风险分层、器官功能趋势或转归判断的事实。
2. 转入后病情应体现主要问题、关键干预、反应或趋势、恶化与转折、最终转归；没有新变化的日期可以不写。
3. 不罗列全部异常检验，只保留危急值、显著变化、持续异常、与主要问题直接相关或影响处置的检验。
4. 重要检查结果优先保留转入时问诊和查体、关键影像、心电或超声、病原学、器官功能及解释诊断或处置的检验结果，并区分已完成结果与计划检查。
5. 保留不确定性，不补写不存在的诊断、因果关系、疗效或结局，不使用“重点问题：”模板句。
6. 保留输入中的 ICU D1、ICU D2 等相对时间；语言自然、连贯、专业，避免残句和重复。

只返回一个 JSON 对象，键必须严格为 post_transfer_condition 和 transfer_exam_results，
两个值均为非空字符串，不要返回 Markdown 或额外解释。"""

FORMAT_REPAIR_SYSTEM_PROMPT = """只做格式整理，不做医学推断。把输入中的两部分现有文字原样整理为一个 JSON 对象，
键严格为 post_transfer_condition 和 transfer_exam_results，值必须是字符串。不得补充、删减或改写事实。
如果输入确实缺少任一部分，对应值返回空字符串。不要返回 Markdown 或额外解释。"""

CONSTRAINT_REPAIR_SYSTEM_PROMPT = """只做合规校正，不新增、删减或改写医学事实。
输入提供允许出现的 ICU 相对日集合和两部分摘要。删除所有绝对日历日期；如上下文已明确给出对应的允许相对日，
可改写为该 ICU Dn，否则只删除日期标记并保留其余事实。不得创造不在允许集合内的 ICU 日期。
把“重点问题：”等模板标签改成自然句，不改变后续医学内容。
只返回键严格为 post_transfer_condition 和 transfer_exam_results 的 JSON 对象，两个值必须是非空字符串。"""

QUALITY_REPAIR_SYSTEM_PROMPT = """你是一名负责重症病例摘要质控的资深医师。请依据输入中的匿名事实清单，
修正现有第五章摘要。事实清单来自原始每日档案的确定性提取，是本次修订的硬性约束条件。

要求：
1. required_facts 中的每一项都必须在“转入后病情”中按对应 ICU Dn 明确体现；必须使用该项 label
   或 source_match 中可识别的医学关键词，不得只用含混近义表达，不得改日、合并到错误日期或弱化最终状态。
2. 必须准确保留死亡、自动出院、转科、手术、插管/拔管/气切、ECMO、IABP、CRRT、休克、昏迷、瞳孔变化及末段危急值等关键事实。
3. 原始事实同时存在恶化或危急表现时，不得只写“稳定”“好转”；可以客观并列局部改善与仍存在的风险。
4. 不得新增事实、诊断、因果关系、疗效或结局；不得把含混原文解释成确定结论；不得保留问号、自我质疑或编辑说明。
5. “重要检查结果”按临床主题概括峰值、最低值和趋势，避免逐日罗列。
6. character_limits 是硬性字符上限。两个字段都必须分别控制在对应上限内；压缩时优先删除重复和次要细节，绝不能删除 required_facts。
7. 使用自然、连贯、专业的中文，不使用“重点问题：”模板句。
8. 若 quality_issues 含 integrate_injected_required_facts，必须把后补的孤立短句合并到相应病程阶段，
   使用自然的时间与因果衔接；不得保留“ICU Dn：事件。”连续堆叠的补丁式写法。

只返回一个 JSON 对象，键必须严格为 post_transfer_condition 和 transfer_exam_results，两个值均为非空字符串。"""


QUALITY_EVENT_PATTERNS: dict[str, re.Pattern[str]] = {
    "death": re.compile(
        r"(?:宣布(?:临床)?死亡|临床死亡|死亡出科|抢救无效[^，。；;\n]{0,16}死亡|"
        r"于(?:ICU\s*D\d+|D\d+|今日|当日|\d{1,2}:\d{2})"
        r"[^，。；;\n]{0,20}死亡(?!风险|率|可能)|"
        r"(?:患者)?死亡(?!风险|率|可能))"
    ),
    "disposition": re.compile(
        r"(?:今日出院|自动出院|放弃治疗|转出ICU|转出重症|"
        r"转(?:至|回|入)?(?!(?:ICU|重症))[^，。；;\n]{0,12}(?:科|病房)|死亡出科)"
    ),
    "operation": re.compile(
        r"(?:行|接受|完成|实施)[^，。；;\n]{0,80}(?:切除术|清除术|引流术|"
        r"置换术|成形术|修补术|缝合术|开颅术|钻孔术|分流术|造瘘术|"
        r"取栓术|栓塞术|移植术|截肢术|消融术|搭桥术|介入治疗|手术治疗)"
    ),
    "tracheotomy": re.compile(r"(?:气管切开|气切)"),
    "extubation": re.compile(r"(?:拔除|撤除)气管插管|(?:脱机)?拔管"),
    "intubation": re.compile(r"气管插管|有创通气|机械通气"),
    "ecmo": re.compile(r"ECMO", re.IGNORECASE),
    "iabp": re.compile(r"IABP", re.IGNORECASE),
    "crrt": re.compile(r"CRRT|连续性肾脏替代|连续性血液净化", re.IGNORECASE),
    "shock": re.compile(r"(?:感染性|心源性|失血性|分布性|血容量不足性)?休克"),
    "neurologic": re.compile(r"(?:深|中|浅)?昏迷|脑疝|对光反射消失|瞳孔[^，。；;\n]{0,24}(?:散大|不等大)"),
}
QUALITY_EVENT_LABELS = {
    "death": "死亡结局",
    "disposition": "出院或转科去向",
    "operation": "关键手术",
    "tracheotomy": "气管切开",
    "extubation": "拔除气管插管",
    "intubation": "气管插管或有创通气",
    "ecmo": "ECMO支持",
    "iabp": "IABP支持",
    "crrt": "CRRT或连续性血液净化",
    "shock": "休克",
    "neurologic": "严重神经系统状态",
    "critical_lactate": "乳酸危急升高",
    "critical_hemoglobin": "重度贫血",
    "critical_oxygen": "严重低氧",
}
STRICT_ALL_COURSE_EVENTS = {
    "ecmo",
    "iabp",
    "tracheotomy",
    "intubation",
    "crrt",
    "shock",
}
FINAL_PERIOD_EVENTS = {
    "death",
    "disposition",
    "operation",
    "extubation",
    "neurologic",
    "critical_lactate",
    "critical_hemoglobin",
    "critical_oxygen",
}
FIRST_PERIOD_EVENTS = {"operation"}
ADVERSE_EVENTS = {
    "death",
    "shock",
    "critical_lactate",
    "critical_hemoglobin",
    "critical_oxygen",
}


@dataclass(frozen=True)
class ArchiveTask:
    source_path: Path
    output_path: Path
    category: str
    patient_ref: str


@dataclass
class PreparedCase:
    task: ArchiveTask
    source_context: dict[str, Any]
    anchor: date
    allowed_days: set[int]
    source_chars: int
    structured_daily: bool


_thread_state = threading.local()


def _patient_ref(source_root: Path, path: Path) -> str:
    relative = path.relative_to(source_root).as_posix()
    return hashlib.sha256(relative.encode("utf-8")).hexdigest()[:12]


def discover_tasks(
    source_root: Path,
    output_root: Path,
    *,
    patient_id: Optional[str] = None,
    limit: Optional[int] = None,
) -> list[ArchiveTask]:
    tasks: list[ArchiveTask] = []
    for category in CATEGORIES:
        source_dir = source_root / category
        output_dir = output_root / category
        if not source_dir.is_dir():
            raise RuntimeError(f"missing source category: {source_dir}")
        for source_path in sorted(source_dir.glob("*.docx"), key=lambda p: p.name.casefold()):
            if patient_id and not source_path.name.startswith(f"{patient_id}_"):
                continue
            tasks.append(
                ArchiveTask(
                    source_path=source_path,
                    output_path=output_dir / source_path.name,
                    category=category,
                    patient_ref=_patient_ref(source_root, source_path),
                )
            )
    if patient_id and not tasks:
        raise RuntimeError("patient-id did not match any source archive")
    if limit is not None:
        tasks = tasks[:limit]
    return tasks


def _section_number(text: str) -> int:
    match = re.match(r"^(\d+)(?:\.|、|\s)", text.strip())
    return int(match.group(1)) if match else 0


def _extract_sections_two_to_four(document: Any) -> tuple[str, str]:
    """Return section 2 and sections 3-4 without reading section 5."""

    section = 0
    second: list[str] = []
    later: list[str] = []
    for block in blind._iter_block_items(document):
        if isinstance(block, Paragraph):
            text = re.sub(r"\s+", " ", block.text or "").strip()
            level = blind._heading_level(block)
            if level == 1:
                found = _section_number(text)
                if found:
                    section = found
                if section >= 5:
                    break
            if not text or section not in {2, 3, 4}:
                continue
            (second if section == 2 else later).append(text)
        elif isinstance(block, Table) and section in {2, 3, 4}:
            (second if section == 2 else later).extend(blind._table_lines(block))
    return "\n".join(second).strip(), "\n".join(later).strip()


def _calendar_dates(text: str) -> list[date]:
    values: list[date] = []
    for match in blind.DATE_RE.finditer(text):
        try:
            values.append(
                date(
                    int(match.group("year")),
                    int(match.group("month")),
                    int(match.group("day")),
                )
            )
        except ValueError:
            continue
    for match in blind.COMPACT_DATE_RE.finditer(text):
        try:
            values.append(date(int(match.group(1)), int(match.group(2)), int(match.group(3))))
        except ValueError:
            continue
    return values


def prepare_case(task: ArchiveTask, source_root: Path) -> PreparedCase:
    parsed = archive_parser.parse_patient_archive(task.source_path, source_root)
    document = Document(str(task.source_path))
    tokens = blind._known_sensitive_tokens(document, task.source_path)
    section_two, sections_three_four = _extract_sections_two_to_four(document)

    if parsed.daily_rows:
        anchor = blind._daily_anchor(parsed.daily_rows)
        daily_rows = blind._anonymized_daily_rows(parsed.daily_rows, tokens, anchor)
        structured_daily = True
    else:
        dates = _calendar_dates(section_two + "\n" + sections_three_four)
        anchor = min(dates) if dates else date(2000, 1, 1)
        fallback_text = blind.anonymize_text(sections_three_four, tokens, anchor)
        daily_rows = []
        if fallback_text:
            daily_rows.append(
                {
                    "source_type": "第二至第四章后备提取",
                    "source_excerpt": fallback_text,
                }
            )
        structured_daily = False

    source_context = {
        "transfer_or_pre_icu_source": blind.anonymize_text(section_two, tokens, anchor),
        "daily_archives": daily_rows,
    }
    serialized = json.dumps(source_context, ensure_ascii=False, separators=(",", ":"))
    findings = blind._privacy_findings(serialized, tokens)
    if findings:
        raise RuntimeError("privacy_guard:" + ",".join(findings))
    allowed_days = {
        int(match.group("day")) for match in RELATIVE_DAY_RE.finditer(serialized)
    }
    return PreparedCase(
        task=task,
        source_context=source_context,
        anchor=anchor,
        allowed_days=allowed_days,
        source_chars=len(serialized),
        structured_daily=structured_daily,
    )


def _row_relative_day(row: dict[str, Any]) -> Optional[int]:
    match = re.fullmatch(r"\s*ICU\s*D(-?\d+)\s*", str(row.get("icu_day", "")), re.I)
    return int(match.group(1)) if match else None


def _source_excerpt(text: str, match: re.Match[str], limit: int = 220) -> str:
    start = max(0, match.start() - limit // 2)
    end = min(len(text), match.end() + limit // 2)
    for marker in ("\n", "。", "；", ";"):
        found = text.rfind(marker, start, match.start())
        if found >= start:
            start = found + 1
    for marker in ("\n", "。", "；", ";"):
        found = text.find(marker, match.end(), end)
        if found >= 0:
            end = min(end, found + 1)
    return re.sub(r"\s+", " ", text[start:end]).strip()[:limit]


def _numeric_event(
    text: str,
    pattern: re.Pattern[str],
    predicate: Any,
) -> Optional[tuple[re.Match[str], float]]:
    selected: Optional[tuple[re.Match[str], float]] = None
    for match in pattern.finditer(text):
        try:
            value = float(match.group("value"))
        except (TypeError, ValueError):
            continue
        if predicate(value) and (selected is None or predicate(value)):
            selected = (match, value)
    return selected


CRITICAL_LACTATE_RE = re.compile(
    r"(?:Lac|乳酸)[^\d\n]{0,16}(?P<value>\d+(?:\.\d+)?)\s*mmol/L",
    re.IGNORECASE,
)
CRITICAL_HEMOGLOBIN_RE = re.compile(
    r"(?:血红蛋白(?:量|浓度)?|Hb)[^\d\n]{0,16}(?P<value>\d+(?:\.\d+)?)\s*"
    r"(?P<unit>g/L|g/dL)",
    re.IGNORECASE,
)
CRITICAL_OXYGEN_RE = re.compile(
    r"(?:氧分压(?:（体温）)?|PaO2|pO2)[^\d\n]{0,16}(?P<value>\d+(?:\.\d+)?)\s*mmHg",
    re.IGNORECASE,
)


def _row_events(row: dict[str, Any]) -> list[dict[str, Any]]:
    day = _row_relative_day(row)
    if day is None or day < 1:
        return []
    fields = [
        str(row.get(key, "") or "")
        for key in DAILY_FIELDS
        if str(row.get(key, "") or "").strip()
    ]
    text = "\n".join(fields)
    events: list[dict[str, Any]] = []
    for event, pattern in QUALITY_EVENT_PATTERNS.items():
        matches = list(pattern.finditer(text))
        if event == "operation":
            current_matches = []
            for candidate in matches:
                clause_start = max(
                    text.rfind(marker, 0, candidate.start())
                    for marker in ("。", "；", ";", "\n")
                )
                clause_ends = [
                    position
                    for position in (
                        text.find("。", candidate.end()),
                        text.find("；", candidate.end()),
                        text.find(";", candidate.end()),
                        text.find("\n", candidate.end()),
                    )
                    if position >= 0
                ]
                clause_end = min(clause_ends) if clause_ends else len(text)
                clause = text[clause_start + 1 : clause_end]
                explicit_days = {
                    int(day_match.group("day"))
                    for day_match in RELATIVE_DAY_RE.finditer(clause)
                }
                if explicit_days and day not in explicit_days:
                    continue
                current_matches.append(candidate)
            matches = current_matches
        if event == "shock":
            matches = [
                candidate
                for candidate in matches
                if not _shock_match_is_hypothetical(text, candidate)
            ]
        if event == "neurologic":
            current_matches = []
            for candidate in matches:
                sentence_start = max(
                    text.rfind("。", 0, candidate.start()),
                    text.rfind("\n", 0, candidate.start()),
                )
                context = text[sentence_start + 1 : candidate.start()]
                if re.search(r"(?:目前|现有|入院)?诊断\s*[：:]", context):
                    continue
                current_matches.append(candidate)
            matches = current_matches or matches
        match = matches[0] if matches else None
        if match:
            event_day = day
            if event == "death":
                explicit_days = [
                    int(day_match.group("day"))
                    for day_match in RELATIVE_DAY_RE.finditer(match.group(0))
                ]
                if explicit_days:
                    event_day = max(explicit_days)
            events.append(
                {
                    "icu_day": event_day,
                    "event": event,
                    "label": QUALITY_EVENT_LABELS[event],
                    "source_match": re.sub(r"\s+", " ", match.group(0)).strip(),
                    "source_excerpt": _source_excerpt(text, match),
                }
            )

    numeric_specs = (
        (
            "critical_lactate",
            CRITICAL_LACTATE_RE,
            lambda value: value >= 4.0,
        ),
        (
            "critical_oxygen",
            CRITICAL_OXYGEN_RE,
            lambda value: value <= 60.0,
        ),
    )
    for event, pattern, predicate in numeric_specs:
        selected = _numeric_event(text, pattern, predicate)
        if selected:
            match, value = selected
            events.append(
                {
                    "icu_day": day,
                    "event": event,
                    "label": QUALITY_EVENT_LABELS[event],
                    "source_match": re.sub(r"\s+", " ", match.group(0)).strip(),
                    "value": value,
                    "source_excerpt": _source_excerpt(text, match),
                }
            )
    hemoglobin_matches = list(CRITICAL_HEMOGLOBIN_RE.finditer(text))
    for match in hemoglobin_matches:
        value = float(match.group("value"))
        unit = match.group("unit").lower()
        threshold = 6.0 if unit == "g/dl" else 60.0
        if value <= threshold:
            events.append(
                {
                    "icu_day": day,
                    "event": "critical_hemoglobin",
                    "label": QUALITY_EVENT_LABELS["critical_hemoglobin"],
                    "source_match": re.sub(r"\s+", " ", match.group(0)).strip(),
                    "value": value,
                    "unit": match.group("unit"),
                    "source_excerpt": _source_excerpt(text, match),
                }
            )
            break
    return events


def build_quality_ledger(prepared: PreparedCase) -> dict[str, Any]:
    rows = list(prepared.source_context.get("daily_archives", []))
    day_rows = [
        (day, row)
        for row in rows
        if (day := _row_relative_day(row)) is not None and day >= 1
    ]
    day_rows.sort(key=lambda item: item[0])
    daily_days = sorted({day for day, _row in day_rows})
    first_days = set(daily_days[:2])
    final_days = set(daily_days[-2:])
    all_events: list[dict[str, Any]] = []
    for _day, row in day_rows:
        all_events.extend(_row_events(row))

    required: list[dict[str, Any]] = []
    seen: set[tuple[int, str]] = set()
    first_all_course: dict[str, dict[str, Any]] = {}
    latest_death: Optional[dict[str, Any]] = None
    for event in all_events:
        key = (int(event["icu_day"]), str(event["event"]))
        if key in seen:
            continue
        seen.add(key)
        event_name = str(event["event"])
        day = int(event["icu_day"])
        if event_name in STRICT_ALL_COURSE_EVENTS:
            first_all_course.setdefault(event_name, {**event, "scope": "all_course"})
        if event_name == "death":
            candidate = {**event, "scope": "exact_day"}
            if latest_death is None or day > int(latest_death["icu_day"]):
                latest_death = candidate
        elif day in final_days and event_name in FINAL_PERIOD_EVENTS:
            required.append({**event, "scope": "exact_day"})
        elif day in first_days and event_name in FIRST_PERIOD_EVENTS:
            required.append({**event, "scope": "exact_day"})
    required.extend(first_all_course.values())
    if latest_death is not None:
        required = [item for item in required if item["event"] != "disposition"]
        required.append(latest_death)
    retained: list[dict[str, Any]] = []
    latest_final: dict[str, dict[str, Any]] = {}
    for item in required:
        event_name = str(item["event"])
        day = int(item["icu_day"])
        if (
            item.get("scope") == "exact_day"
            and day in final_days
            and event_name not in {"death", "operation"}
        ):
            current = latest_final.get(event_name)
            if current is None or int(current["icu_day"]) < day:
                latest_final[event_name] = item
        else:
            retained.append(item)
    required = retained + list(latest_final.values())
    if latest_death is not None:
        death_day = int(latest_death["icu_day"])
        for item in required:
            if (
                int(item["icu_day"]) == death_day
                and item["event"]
                in {"critical_lactate", "critical_hemoglobin", "critical_oxygen"}
            ):
                item["terminal_context"] = True
    required.sort(key=lambda item: (int(item["icu_day"]), str(item["event"])))
    return {
        "daily_days": daily_days,
        "first_days": sorted(first_days),
        "final_days": sorted(final_days),
        "required_facts": required,
        "source_events": sorted({str(item["event"]) for item in all_events}),
        "final_adverse_events": sorted(
            {
                str(item["event"])
                for item in all_events
                if int(item["icu_day"]) in final_days
                and str(item["event"]) in ADVERSE_EVENTS
            }
        ),
    }


def _summary_day_segments(text: str) -> dict[int, str]:
    matches = list(RELATIVE_DAY_RE.finditer(text or ""))
    segments: dict[int, list[str]] = {}
    for index, match in enumerate(matches):
        day = int(match.group("day"))
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        segments.setdefault(day, []).append(text[match.start() : end].strip())
    return {day: " ".join(values) for day, values in segments.items()}


def _summary_has_event(event: str, text: str) -> bool:
    if event == "critical_lactate":
        return bool(re.search(r"Lac|乳酸", text, re.IGNORECASE))
    if event == "critical_hemoglobin":
        return bool(re.search(r"血红蛋白|\bHb\b", text, re.IGNORECASE))
    if event == "critical_oxygen":
        return bool(re.search(r"氧分压|PaO2|pO2|低氧|氧合", text, re.IGNORECASE))
    if event == "shock":
        return any(
            not _shock_match_is_hypothetical(text, match)
            for match in QUALITY_EVENT_PATTERNS["shock"].finditer(text)
        )
    synonyms = {
        "disposition": re.compile(r"出院|出(?:ICU|重症)|转(?:至|回|入)?[^，。；;\n]{0,12}(?:科|病房)"),
        "tracheotomy": re.compile(r"气管切开|气切|气管造口"),
        "extubation": re.compile(r"拔除气管插管|撤除气管插管|脱机拔管|成功拔管"),
        "intubation": re.compile(r"气管插管|有创通气|机械通气|呼吸机辅助|有创呼吸支持"),
        "crrt": re.compile(r"CRRT|连续性肾脏替代|连续性血液净化|床旁血滤|CVVH", re.I),
        "neurologic": re.compile(r"(?:深|中|浅)?昏迷|脑疝|对光反射消失|瞳孔[^，。；;\n]{0,24}(?:散大|不等大)"),
    }
    pattern = synonyms.get(event, QUALITY_EVENT_PATTERNS.get(event))
    return bool(pattern and pattern.search(text))


def _shock_match_is_hypothetical(text: str, match: re.Match[str]) -> bool:
    start = max(
        text.rfind(marker, 0, match.start())
        for marker in ("。", "；", ";", "\n")
    )
    end_candidates = [
        position
        for position in (
            text.find("。", match.end()),
            text.find("；", match.end()),
            text.find(";", match.end()),
            text.find("\n", match.end()),
        )
        if position >= 0
    ]
    end = min(end_candidates) if end_candidates else len(text)
    sentence = text[start + 1 : end]
    return bool(re.search(r"可能|风险|必要时|警惕|预防|若.*休克", sentence))


def quality_character_limits(prepared: PreparedCase) -> dict[str, int]:
    day_count = len(build_quality_ledger(prepared)["daily_days"])
    return {
        "post_transfer_condition": 2600 if day_count >= 14 else 1800,
        "transfer_exam_results": 2000 if day_count >= 14 else 1600,
    }


def _required_fact_clause(fact: dict[str, Any]) -> str:
    event = str(fact["event"])
    source_match = re.sub(r"\s+", " ", str(fact.get("source_match", ""))).strip(" ，。；;:")
    if event == "death":
        return (source_match or "记录显示患者死亡出科") + "。"
    if event == "disposition":
        return (source_match or "记录显示患者出院或转科") + "。"
    if event == "operation":
        return (source_match or "完成关键手术治疗") + "。"
    if event == "tracheotomy":
        return "行气管切开。"
    if event == "extubation":
        return "拔除气管插管。"
    if event == "intubation":
        if "插管" in source_match:
            return "行气管插管并接受有创机械通气支持。"
        return "接受机械通气支持。"
    if event == "ecmo":
        return "接受ECMO支持。"
    if event == "iabp":
        return "接受IABP支持。"
    if event == "crrt":
        return "接受CRRT或连续性血液净化治疗。"
    if event == "shock":
        return (source_match or "病程中存在休克") + "。"
    if event == "neurologic":
        if "昏迷" in source_match:
            return f"仍处于{source_match}状态。"
        return (source_match or "出现严重神经系统状态变化") + "。"
    value = fact.get("value")
    prefix = "死亡前" if fact.get("terminal_context") else ""
    if event == "critical_lactate":
        return f"{prefix}乳酸危急升高至{value:g}mmol/L。" if isinstance(value, (int, float)) else f"{prefix}乳酸危急升高。"
    if event == "critical_oxygen":
        return f"{prefix}氧分压降至{value:g}mmHg，提示严重低氧。" if isinstance(value, (int, float)) else f"{prefix}出现严重低氧。"
    if event == "critical_hemoglobin":
        unit = str(fact.get("unit", "g/L"))
        return f"{prefix}血红蛋白降至{value:g}{unit}，达到危急水平。" if isinstance(value, (int, float)) else f"{prefix}血红蛋白降至危急水平。"
    return (source_match or str(fact.get("label", "关键病情变化"))) + "。"


def _insert_day_clause(condition: str, day: int, clause: str) -> str:
    value = str(condition or "").strip()
    matches = list(RELATIVE_DAY_RE.finditer(value))
    for index in range(len(matches) - 1, -1, -1):
        match = matches[index]
        if int(match.group("day")) != day:
            continue
        range_tail = value[match.end() : match.end() + 24]
        if re.match(r"\s*(?:-|—|~|至)\s*(?:ICU\s*)?D\d+", range_tail, re.I):
            sentence = f"ICU D{day}：{clause.rstrip('。；; ')}。"
            left = value[: match.start()].rstrip()
            right = value[match.start() :].lstrip()
            return " ".join(part for part in (left, sentence, right) if part).strip()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(value)
        left = value[:end].rstrip()
        right = value[end:].lstrip()
        left = left.rstrip("。；; ") + "；" + clause.rstrip("。；; ") + "。"
        return (left + (" " if right else "") + right).strip()

    insert_at = len(value)
    for match in matches:
        if int(match.group("day")) > day:
            insert_at = match.start()
            break
    sentence = f"ICU D{day}：{clause.rstrip('。；; ')}。"
    left = value[:insert_at].rstrip()
    right = value[insert_at:].lstrip()
    return " ".join(part for part in (left, sentence, right) if part).strip()


def inject_missing_required_facts(
    prepared: PreparedCase,
    result: dict[str, str],
) -> tuple[dict[str, str], int]:
    """Add concise source-grounded clauses for facts omitted by a summary."""

    issues = set(validate_summary_quality(prepared, result))
    ledger = build_quality_ledger(prepared)
    condition = str(result.get("post_transfer_condition", "") or "").strip()
    inserted = 0
    for fact in ledger["required_facts"]:
        day = int(fact["icu_day"])
        event = str(fact["event"])
        if fact.get("scope") == "all_course":
            issue = f"missing_required_fact:all_course:{event}"
        else:
            missing_day = f"missing_required_day:ICU_D{day}:{event}"
            missing_fact = f"missing_required_fact:ICU_D{day}:{event}"
            issue = missing_day if missing_day in issues else missing_fact
        if issue not in issues:
            continue
        condition = _insert_day_clause(condition, day, _required_fact_clause(fact))
        inserted += 1
    return {
        "post_transfer_condition": condition,
        "transfer_exam_results": str(result.get("transfer_exam_results", "") or "").strip(),
    }, inserted


def _replace_stable_wording_for_day(text: str, day: int) -> str:
    value = str(text or "")
    matches = list(RELATIVE_DAY_RE.finditer(value))
    stable_re = re.compile(r"(?:病情|生命体征|循环)?(?:相对)?稳定|明显好转")
    for index, match in enumerate(matches):
        if int(match.group("day")) != day:
            continue
        end = matches[index + 1].start() if index + 1 < len(matches) else len(value)
        segment = value[match.start() : end]
        if not stable_re.search(segment):
            continue
        segment = stable_re.sub("仍需严密监护", segment)
        return value[: match.start()] + segment + value[end:]
    return value


def _truncate_at_sentence_boundary(text: str, limit: int) -> str:
    value = str(text or "").strip()
    if len(value) <= limit:
        return value
    candidate = value[:limit].rstrip()
    cuts = [candidate.rfind(marker) for marker in ("。", "；", ";", "\n")]
    cut = max(cuts)
    if cut >= int(limit * 0.72):
        candidate = candidate[: cut + 1].rstrip()
    else:
        candidate = candidate.rstrip("，、：:；; ")
        candidate = candidate[: max(0, limit - 1)].rstrip("，、：:；; ") + "。"
    return candidate


def _remove_unsupported_death_outcome(text: str) -> str:
    value = QUALITY_EVENT_PATTERNS["death"].sub("", str(text or ""))
    value = re.sub(r"最终\s*(?=[，。；;]|$)", "", value)
    value = re.sub(r"[，；;]\s*[。；;]", "。", value)
    value = re.sub(r"。{2,}", "。", value)
    return re.sub(r"\s+", " ", value).strip()


def _normalize_question_mark_uncertainty(text: str) -> str:
    """Preserve source uncertainty without leaving editorial question marks."""

    value = str(text or "")
    # Repair a common incomplete blood-pressure range before handling clinical
    # uncertainty.  Keeping the documented values is preferable to guessing
    # the missing upper bound.
    value = re.sub(
        r"(?P<systolic>\d+(?:-\d+)?)/(?P<diastolic>\d+)-[?？]\s*mmHg",
        r"\g<systolic>/\g<diastolic>mmHg（舒张压上限未完整记录）",
        value,
        flags=re.I,
    )
    # Turn a questioned finding into an explicitly uncertain finding.  The
    # character class deliberately stops at punctuation so surrounding prose
    # is not pulled into the qualifier.
    value = re.sub(
        r"(?P<lead>示|提示|考虑|诊断为)(?P<phrase>"
        r"[A-Za-z\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff+\-/]{1,30})[?？]",
        lambda match: match.group("lead") + "疑似" + match.group("phrase"),
        value,
    )
    value = re.sub(
        r"(?P<phrase>[A-Za-z\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff+\-/]{1,20})[?？]",
        lambda match: "疑似" + match.group("phrase"),
        value,
    )
    value = re.sub(r"[?？]+", "（原记录未明确）", value)
    return re.sub(r"\s+", " ", value).strip()


def _normalize_unknown_relative_days(
    text: str,
    allowed_days: set[int],
) -> str:
    def replace(match: re.Match[str]) -> str:
        day = int(match.group("day"))
        if day in allowed_days:
            return match.group(0)
        return "入ICU前" if day <= 0 else "住院期间"

    return RELATIVE_DAY_RE.sub(replace, str(text or ""))


def _ensure_final_course_coverage(
    prepared: PreparedCase,
    result: dict[str, str],
) -> dict[str, str]:
    issues = validate_summary_quality(prepared, result)
    if not any(issue.startswith("missing_final_course_coverage:") for issue in issues):
        return result
    final_day = max(build_quality_ledger(prepared)["daily_days"], default=0)
    if final_day <= 0:
        return result
    current = dict(result)
    current["post_transfer_condition"] = _insert_day_clause(
        current.get("post_transfer_condition", ""),
        final_day,
        "末次日档案显示患者继续接受监护及相应治疗。",
    )
    return current


def _fit_condition_with_required_facts(
    prepared: PreparedCase,
    result: dict[str, str],
    limit: int,
) -> dict[str, str]:
    current = dict(result)
    for _ in range(4):
        condition = str(current.get("post_transfer_condition", "") or "").strip()
        if len(condition) <= limit:
            break
        overflow = len(condition) - limit
        target = max(320, limit - overflow - 96)
        current["post_transfer_condition"] = _truncate_at_sentence_boundary(
            condition,
            target,
        )
        current, _inserted = inject_missing_required_facts(prepared, current)
        current = _ensure_final_course_coverage(prepared, current)
    return current


def finalize_residual_quality_issues(
    prepared: PreparedCase,
    result: dict[str, str],
) -> dict[str, str]:
    """Resolve bounded mechanical defects after model-based clinical rewriting."""

    current = dict(result)
    issues = validate_summary_quality(prepared, current)
    for key in ("post_transfer_condition", "transfer_exam_results"):
        current[key] = _normalize_unknown_relative_days(
            current.get(key, ""),
            prepared.allowed_days,
        )
    issues = validate_summary_quality(prepared, current)
    if "unsupported_outcome:death" in issues:
        current["post_transfer_condition"] = _remove_unsupported_death_outcome(
            current.get("post_transfer_condition", "")
        )
    if "unresolved_question_or_editorial_doubt" in issues:
        for key in ("post_transfer_condition", "transfer_exam_results"):
            current[key] = _normalize_question_mark_uncertainty(
                current.get(key, "")
            )
    conflict_days = sorted(
        {
            int(match.group(1))
            for issue in issues
            if (
                match := re.match(
                    r"stable_conflicts_with_final_adverse_fact:ICU_D(\d+):",
                    issue,
                )
            )
        }
    )
    for day in conflict_days:
        current["post_transfer_condition"] = _replace_stable_wording_for_day(
            current.get("post_transfer_condition", ""),
            day,
        )

    limits = quality_character_limits(prepared)
    current["transfer_exam_results"] = _truncate_at_sentence_boundary(
        current.get("transfer_exam_results", ""),
        limits["transfer_exam_results"],
    )
    current["post_transfer_condition"] = _truncate_at_sentence_boundary(
        current.get("post_transfer_condition", ""),
        limits["post_transfer_condition"],
    )
    current, _inserted = inject_missing_required_facts(prepared, current)
    current = _ensure_final_course_coverage(prepared, current)
    current = _fit_condition_with_required_facts(
        prepared,
        current,
        limits["post_transfer_condition"],
    )
    return current


def validate_summary_quality(
    prepared: PreparedCase,
    result: dict[str, str],
) -> list[str]:
    ledger = build_quality_ledger(prepared)
    condition = str(result.get("post_transfer_condition", "") or "").strip()
    exams = str(result.get("transfer_exam_results", "") or "").strip()
    combined = condition + "\n" + exams
    segments = _summary_day_segments(condition)
    issues: list[str] = []

    condition_days = {
        int(match.group("day")) for match in RELATIVE_DAY_RE.finditer(condition)
    }
    summary_days = {
        int(match.group("day")) for match in RELATIVE_DAY_RE.finditer(combined)
    }
    unknown_summary_days = summary_days.difference(prepared.allowed_days)
    for day in sorted(unknown_summary_days):
        issues.append(f"summary_uses_unknown_day:ICU_D{day}")

    daily_days = list(ledger["daily_days"])
    if len(daily_days) >= 4:
        final_days = set(ledger["final_days"])
        latest_summary_day = max(condition_days, default=0)
        if (
            not condition_days.intersection(final_days)
            and latest_summary_day < max(daily_days) - 2
        ):
            issues.append(
                "missing_final_course_coverage:"
                f"ICU_D{latest_summary_day}->ICU_D{max(daily_days)}"
            )

    if "?" in combined or "？" in combined:
        issues.append("unresolved_question_or_editorial_doubt")
    if re.search(r"ICU\s*D-?\d{2,}\s*(?:cmH2O|mmHg)", combined, re.I):
        issues.append("relative_day_malformed_as_measurement")

    source_events = set(ledger["source_events"])
    for outcome in ("death",):
        if _summary_has_event(outcome, condition) and outcome not in source_events:
            issues.append(f"unsupported_outcome:{outcome}")

    for fact in ledger["required_facts"]:
        day = int(fact["icu_day"])
        event = str(fact["event"])
        if fact.get("scope") == "all_course":
            if not _summary_has_event(event, condition):
                issues.append(f"missing_required_fact:all_course:{event}")
            continue
        segment = segments.get(day, "")
        if not segment:
            issues.append(f"missing_required_day:ICU_D{day}:{event}")
            continue
        if not _summary_has_event(event, segment):
            issues.append(f"missing_required_fact:ICU_D{day}:{event}")

    stable_re = re.compile(r"(?:病情|生命体征|循环)?(?:相对)?稳定|明显好转")
    final_days = set(ledger["final_days"])
    for fact in ledger["required_facts"]:
        day = int(fact["icu_day"])
        event = str(fact["event"])
        if (
            fact.get("scope") != "exact_day"
            or day not in final_days
            or event not in ADVERSE_EVENTS
        ):
            continue
        segment = segments.get(day, "")
        if stable_re.search(segment):
            issues.append(f"stable_conflicts_with_final_adverse_fact:ICU_D{day}:{event}")

    limits = quality_character_limits(prepared)
    exam_limit = limits["transfer_exam_results"]
    condition_limit = limits["post_transfer_condition"]
    if len(exams) > exam_limit:
        issues.append(f"exam_summary_too_long:{len(exams)}>{exam_limit}")
    if len(condition) > condition_limit:
        issues.append(f"condition_summary_too_long:{len(condition)}>{condition_limit}")
    return sorted(set(issues))


def quality_requires_full_regeneration(issues: Iterable[str]) -> bool:
    return any(
        str(issue).startswith("missing_final_course_coverage:")
        for issue in issues
    )


def repair_summary_quality(
    prepared: PreparedCase,
    result: dict[str, str],
    issues: list[str],
    *,
    config: dict[str, Any],
    model: str,
    timeout_seconds: float,
    max_retries: int,
    max_tokens: int,
) -> dict[str, str]:
    ledger = build_quality_ledger(prepared)
    limits = quality_character_limits(prepared)
    payload = {
        "case": prepared.task.patient_ref,
        "archive_type": prepared.task.category,
        "allowed_relative_days": sorted(prepared.allowed_days),
        "quality_issues": issues,
        "fact_ledger": ledger,
        "character_limits": limits,
        "current_summary": result,
    }
    repair_max_tokens = min(max_tokens, max(4096, sum(limits.values()) + 512))
    return request_json(
        config=config,
        model=model,
        system_prompt=QUALITY_REPAIR_SYSTEM_PROMPT,
        payload=payload,
        allowed_days=prepared.allowed_days,
        timeout_seconds=timeout_seconds,
        max_retries=max_retries,
        max_tokens=repair_max_tokens,
    )


def enforce_summary_quality(
    prepared: PreparedCase,
    result: dict[str, str],
    *,
    config: dict[str, Any],
    model: str,
    timeout_seconds: float,
    max_retries: int,
    max_tokens: int,
    max_repairs: int = 3,
) -> tuple[dict[str, str], int]:
    current, inserted = inject_missing_required_facts(prepared, result)
    needs_integration = inserted >= 3
    current = finalize_residual_quality_issues(prepared, current)
    calls = 0
    for attempt in range(max_repairs + 1):
        issues = validate_summary_quality(prepared, current)
        if not issues and not needs_integration:
            return current, calls
        if not issues and needs_integration:
            issues = ["integrate_injected_required_facts"]
        if attempt >= max_repairs:
            current = finalize_residual_quality_issues(prepared, current)
            issues = validate_summary_quality(prepared, current)
            if not issues:
                return current, calls
            raise RuntimeError("quality_gate_failed:" + "|".join(issues[:12]))
        current = repair_summary_quality(
            prepared,
            current,
            issues,
            config=config,
            model=model,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            max_tokens=max_tokens,
        )
        current, _inserted = inject_missing_required_facts(prepared, current)
        current = finalize_residual_quality_issues(prepared, current)
        needs_integration = False
        calls += 1
    raise AssertionError("unreachable")


def _split_text(text: str, max_chars: int) -> list[str]:
    value = str(text or "").strip()
    if not value:
        return []
    if len(value) <= max_chars:
        return [value]
    parts: list[str] = []
    start = 0
    while start < len(value):
        end = min(len(value), start + max_chars)
        if end < len(value):
            candidates = [
                value.rfind(marker, start, end)
                for marker in ("\n", "。", "；", ";")
            ]
            cut = max(candidates)
            if cut > start + max_chars // 3:
                end = cut + 1
        piece = value[start:end].strip()
        if piece:
            parts.append(piece)
        start = end
    return parts


def source_units(source_context: dict[str, Any], unit_limit: int) -> list[dict[str, Any]]:
    units: list[dict[str, Any]] = []
    transfer = str(source_context.get("transfer_or_pre_icu_source", "") or "")
    transfer_parts = _split_text(transfer, unit_limit)
    for index, piece in enumerate(transfer_parts, 1):
        units.append(
            {
                "source": "transfer_or_pre_icu_source",
                "segment": index,
                "text": piece,
            }
        )

    for row in source_context.get("daily_archives", []):
        row_meta = {
            key: value
            for key, value in row.items()
            if key not in DAILY_FIELDS and key != "source_excerpt"
        }
        fields = [key for key in DAILY_FIELDS if row.get(key)]
        if row.get("source_excerpt"):
            fields.append("source_excerpt")
        for field in fields:
            pieces = _split_text(str(row[field]), unit_limit)
            for index, piece in enumerate(pieces, 1):
                unit = dict(row_meta)
                unit.update({"field": field, "segment": index, "text": piece})
                units.append(unit)
    return units


def pack_units(units: Iterable[dict[str, Any]], max_chars: int) -> list[list[dict[str, Any]]]:
    chunks: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    current_size = 2
    for unit in units:
        size = len(json.dumps(unit, ensure_ascii=False, separators=(",", ":"))) + 1
        if current and current_size + size > max_chars:
            chunks.append(current)
            current = []
            current_size = 2
        current.append(unit)
        current_size += size
    if current:
        chunks.append(current)
    return chunks


def _proxy_free_opener() -> urllib.request.OpenerDirector:
    opener = getattr(_thread_state, "proxy_free_opener", None)
    if opener is None:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        _thread_state.proxy_free_opener = opener
    return opener


def _post_chat_completion(
    config: dict[str, Any],
    payload: dict[str, Any],
    timeout_seconds: float,
) -> dict[str, Any]:
    url = config["base_url"].rstrip("/") + "/chat/completions"
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {config['api_key']}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "patient-archive-deepseek-batch/1.0",
        },
        method="POST",
    )
    try:
        with _proxy_free_opener().open(request, timeout=timeout_seconds) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"model_http_{exc.code}") from exc
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("model_non_json_http_response") from exc
    if not isinstance(value, dict):
        raise RuntimeError("model_http_response_not_object")
    return value


def _response_text(response: dict[str, Any]) -> str:
    choices = response.get("choices") or []
    if not choices:
        raise RuntimeError("model_no_choices")
    message = choices[0].get("message") or {}
    content = (message.get("content") or "").strip()
    if not content:
        content = (message.get("reasoning_content") or "").strip()
    if not content:
        raise RuntimeError("model_empty_content")
    return content


def _coerce_model_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts = [_coerce_model_text(item) for item in value]
        return "\n".join(part for part in parts if part).strip()
    if isinstance(value, dict):
        parts = []
        for key, item in value.items():
            item_text = _coerce_model_text(item)
            if item_text:
                parts.append(f"{key}：{item_text}")
        return "\n".join(parts).strip()
    return ""


def _parse_flexible_model_response(text: str) -> Optional[dict[str, str]]:
    strict = blind._parse_json_response(text)
    if strict:
        return strict

    cleaned = re.sub(r"^```(?:json)?\s*", "", (text or "").strip())
    cleaned = re.sub(r"\s*```$", "", cleaned)
    start, end = cleaned.find("{"), cleaned.rfind("}")
    data: Any = None
    if start >= 0 and end > start:
        try:
            data = json.loads(cleaned[start : end + 1])
        except (json.JSONDecodeError, ValueError):
            data = None
    if isinstance(data, dict):
        for container_key in ("data", "result", "summary", "第五章"):
            nested = data.get(container_key)
            if isinstance(nested, dict):
                data = {**data, **nested}
        aliases = {
            "post_transfer_condition": (
                "post_transfer_condition",
                "postTransferCondition",
                "转入后病情",
            ),
            "transfer_exam_results": (
                "transfer_exam_results",
                "transferExamResults",
                "转入科室的问诊、体检及重要检查结果",
                "重要检查结果",
            ),
        }
        result: dict[str, str] = {}
        for target, options in aliases.items():
            for option in options:
                value = _coerce_model_text(data.get(option))
                if value:
                    result[target] = value
                    break
        if len(result) == 2:
            return result

    label_pattern = re.compile(
        r"(?:^|\n)\s*(post_transfer_condition|转入后病情)\s*[：:]\s*(.*?)"
        r"(?=\n\s*(?:transfer_exam_results|转入科室的问诊、体检及重要检查结果|重要检查结果)\s*[：:]|\Z)",
        re.IGNORECASE | re.DOTALL,
    )
    exam_pattern = re.compile(
        r"(?:^|\n)\s*(?:transfer_exam_results|转入科室的问诊、体检及重要检查结果|重要检查结果)\s*[：:]\s*(.*)\Z",
        re.IGNORECASE | re.DOTALL,
    )
    condition_match = label_pattern.search(cleaned)
    exam_match = exam_pattern.search(cleaned)
    if condition_match and exam_match:
        condition = condition_match.group(2).strip()
        exam = exam_match.group(1).strip()
        if condition and exam:
            return {
                "post_transfer_condition": condition,
                "transfer_exam_results": exam,
            }
    return None


def _repair_response_format(
    raw: str,
    *,
    config: dict[str, Any],
    model: str,
    timeout_seconds: float,
    max_tokens: int,
) -> Optional[dict[str, str]]:
    response = _post_chat_completion(
        config,
        {
            "model": model,
            "messages": [
                {"role": "system", "content": FORMAT_REPAIR_SYSTEM_PROMPT},
                {"role": "user", "content": raw},
            ],
            "temperature": 0,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
            "reasoning_effort": "none",
        },
        timeout_seconds,
    )
    return _parse_flexible_model_response(_response_text(response))


def _repair_response_constraints(
    result: dict[str, str],
    *,
    allowed_days: set[int],
    config: dict[str, Any],
    model: str,
    timeout_seconds: float,
    max_tokens: int,
) -> Optional[dict[str, str]]:
    response = _post_chat_completion(
        config,
        {
            "model": model,
            "messages": [
                {"role": "system", "content": CONSTRAINT_REPAIR_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "allowed_relative_days": sorted(allowed_days),
                            "summary": result,
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                },
            ],
            "temperature": 0,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
            "reasoning_effort": "none",
        },
        timeout_seconds,
    )
    return _parse_flexible_model_response(_response_text(response))


def _validate_model_result(
    result: dict[str, str],
    *,
    allowed_days: set[int],
) -> dict[str, str]:
    serialized = json.dumps(result, ensure_ascii=False)
    findings = blind._privacy_findings(serialized, ())
    # The model never receives calendar dates. A bare value such as 09-10 in
    # its output can therefore be a laboratory range, not a recoverable
    # patient date. Keep blocking full/compact dates while preserving ranges.
    if (
        findings == ["calendar_date"]
        and not blind.DATE_RE.search(serialized)
        and not blind.COMPACT_DATE_RE.search(serialized)
    ):
        findings = []
    if findings:
        detail = ""
        if "calendar_date" in findings:
            detail = (
                f":full={len(blind.DATE_RE.findall(serialized))}"
                f":compact={len(blind.COMPACT_DATE_RE.findall(serialized))}"
                f":partial={len(blind.PARTIAL_DATE_RE.findall(serialized))}"
            )
        raise RuntimeError("model_privacy_guard:" + ",".join(findings) + detail)
    used_days = {
        int(match.group("day")) for match in RELATIVE_DAY_RE.finditer(serialized)
    }
    if not used_days.issubset(allowed_days):
        raise RuntimeError("model_unknown_relative_day")
    if "重点问题：" in serialized or "重点问题:" in serialized:
        raise RuntimeError("model_forbidden_template_phrase")
    return {key: re.sub(r"\s+", " ", value).strip() for key, value in result.items()}


def request_json(
    *,
    config: dict[str, Any],
    model: str,
    system_prompt: str,
    payload: dict[str, Any],
    allowed_days: set[int],
    timeout_seconds: float,
    max_retries: int,
    max_tokens: int,
) -> dict[str, str]:
    last_error: Optional[BaseException] = None
    for attempt in range(1, max_retries + 1):
        try:
            response = _post_chat_completion(
                config,
                {
                    "model": model,
                    "messages": [
                    {"role": "system", "content": system_prompt},
                    {
                        "role": "user",
                        "content": "以下为已脱敏的病例源记录：\n"
                        + json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    },
                    ],
                    "temperature": 0.1,
                    "max_tokens": max_tokens,
                    "response_format": {"type": "json_object"},
                    "reasoning_effort": "none",
                },
                timeout_seconds,
            )
            raw = _response_text(response)
            parsed = _parse_flexible_model_response(raw)
            if not parsed:
                parsed = _repair_response_format(
                    raw,
                    config=config,
                    model=model,
                    timeout_seconds=timeout_seconds,
                    max_tokens=max_tokens,
                )
            if not parsed:
                raise RuntimeError("model_invalid_json_fields")
            try:
                return _validate_model_result(parsed, allowed_days=allowed_days)
            except RuntimeError as validation_error:
                repairable = str(validation_error).startswith(
                    (
                        "model_privacy_guard:calendar_date",
                        "model_unknown_relative_day",
                        "model_forbidden_template_phrase",
                    )
                )
                if not repairable:
                    raise
                repaired = _repair_response_constraints(
                    parsed,
                    allowed_days=allowed_days,
                    config=config,
                    model=model,
                    timeout_seconds=timeout_seconds,
                    max_tokens=max_tokens,
                )
                if not repaired:
                    raise
                return _validate_model_result(repaired, allowed_days=allowed_days)
        except Exception as exc:  # noqa: BLE001 - bounded API retry
            last_error = exc
            if attempt < max_retries:
                time.sleep(min(2 ** attempt, 10))
    raise RuntimeError(f"model_request_failed:{type(last_error).__name__}") from last_error


def _call_map_chunk(
    prepared: PreparedCase,
    chunk: list[dict[str, Any]],
    chunk_index: int,
    chunk_total: int,
    **request_options: Any,
) -> dict[str, str]:
    payload = {
        "case": prepared.task.patient_ref,
        "archive_type": prepared.task.category,
        "chunk": f"{chunk_index}/{chunk_total}",
        "source_context": {"records": chunk},
    }
    try:
        return request_json(
            system_prompt=MAP_SYSTEM_PROMPT,
            payload=payload,
            allowed_days=prepared.allowed_days,
            **request_options,
        )
    except Exception as exc:
        raise RuntimeError(f"map_chunk_{chunk_index}_of_{chunk_total}_failed") from exc


def _consolidate(
    summaries: list[dict[str, str]],
    *,
    prepared: PreparedCase,
    max_input_chars: int,
    request_options: dict[str, Any],
) -> tuple[dict[str, str], int]:
    calls = 0
    current = summaries
    # Large one-shot consolidations can exhaust the model's output budget and
    # return truncated JSON even when the input technically fits.  A smaller
    # hierarchical fan-in is slower by a few calls but reliably preserves all
    # cached map summaries and produces valid compact JSON.
    consolidation_input_chars = min(max_input_chars, 8_000)
    while len(current) > 1:
        units = [
            {"summary_index": index, **summary}
            for index, summary in enumerate(current, 1)
        ]
        groups = pack_units(units, consolidation_input_chars)
        next_round_by_index: dict[int, dict[str, str]] = {}

        def consolidate_group(
            group_index: int,
            group: list[dict[str, Any]],
        ) -> dict[str, str]:
            payload = {
                "case": prepared.task.patient_ref,
                "archive_type": prepared.task.category,
                "consolidation_group": f"{group_index}/{len(groups)}",
                "candidate_summaries": group,
            }
            try:
                return request_json(
                    system_prompt=CONSOLIDATE_SYSTEM_PROMPT,
                    payload=payload,
                    allowed_days=prepared.allowed_days,
                    **request_options,
                )
            except Exception as exc:
                raise RuntimeError(
                    f"consolidation_group_{group_index}_of_{len(groups)}_failed"
                ) from exc

        if len(groups) == 1:
            next_round_by_index[1] = consolidate_group(1, groups[0])
        else:
            with ThreadPoolExecutor(max_workers=min(4, len(groups))) as executor:
                futures = {
                    executor.submit(consolidate_group, index, group): index
                    for index, group in enumerate(groups, 1)
                }
                for future in as_completed(futures):
                    next_round_by_index[futures[future]] = future.result()
        next_round = [
            next_round_by_index[index]
            for index in range(1, len(groups) + 1)
        ]
        calls += len(groups)
        if len(next_round) >= len(current):
            # This only occurs when one unusually large candidate exceeds the
            # configured limit. Pair adjacent candidates so consolidation
            # still makes progress without dropping either candidate.
            next_round = []
            for index in range(0, len(current), 2):
                pair = current[index : index + 2]
                if len(pair) == 1:
                    next_round.append(pair[0])
                    continue
                payload = {
                    "case": prepared.task.patient_ref,
                    "archive_type": prepared.task.category,
                    "candidate_summaries": pair,
                }
                try:
                    next_round.append(request_json(
                        system_prompt=CONSOLIDATE_SYSTEM_PROMPT,
                        payload=payload,
                        allowed_days=prepared.allowed_days,
                        **request_options,
                    ))
                except Exception as exc:
                    raise RuntimeError("pairwise_consolidation_failed") from exc
                calls += 1
        current = next_round
    return current[0], calls


def generate_summary(
    prepared: PreparedCase,
    *,
    config: dict[str, Any],
    model: str,
    max_input_chars: int,
    timeout_seconds: float,
    max_retries: int,
    max_tokens: int,
    checkpoint_path: Optional[Path] = None,
) -> tuple[dict[str, str], int]:
    request_options = {
        "config": config,
        "model": model,
        "timeout_seconds": timeout_seconds,
        "max_retries": max_retries,
        "max_tokens": max_tokens,
    }
    short_payload = {
        "case": prepared.task.patient_ref,
        "archive_type": prepared.task.category,
        "source_context": prepared.source_context,
    }
    serialized_size = len(
        json.dumps(short_payload, ensure_ascii=False, separators=(",", ":"))
    )
    if serialized_size <= max_input_chars:
        result = request_json(
            system_prompt=blind.SYSTEM_PROMPT,
            payload=short_payload,
            allowed_days=prepared.allowed_days,
            **request_options,
        )
        result, quality_calls = enforce_summary_quality(
            prepared,
            result,
            **request_options,
        )
        return result, 1 + quality_calls

    unit_limit = max(2_000, max_input_chars // 2)
    units = source_units(prepared.source_context, unit_limit)
    chunks = pack_units(units, max_input_chars)
    source_digest = hashlib.sha256(
        json.dumps(
            prepared.source_context,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    checkpoint: dict[str, Any] = {
        "patient_ref": prepared.task.patient_ref,
        "source_digest": source_digest,
        "model": model,
        "max_input_chars": max_input_chars,
        "chunk_count": len(chunks),
        "partials": {},
    }
    if checkpoint_path and checkpoint_path.exists():
        try:
            loaded = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            loaded = {}
        if all(
            loaded.get(key) == checkpoint[key]
            for key in ("patient_ref", "source_digest", "model", "max_input_chars", "chunk_count")
        ) and isinstance(loaded.get("partials"), dict):
            checkpoint = loaded

    partials: list[dict[str, str]] = []
    for index, chunk in enumerate(chunks, 1):
        key = str(index)
        cached = checkpoint["partials"].get(key)
        if isinstance(cached, dict):
            try:
                partials.append(
                    _validate_model_result(cached, allowed_days=prepared.allowed_days)
                )
                continue
            except RuntimeError:
                checkpoint["partials"].pop(key, None)
        result = _call_map_chunk(
            prepared,
            chunk,
            index,
            len(chunks),
            **request_options,
        )
        partials.append(result)
        checkpoint["partials"][key] = result
        if checkpoint_path:
            checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_json(checkpoint_path, checkpoint)
    result, consolidation_calls = _consolidate(
        partials,
        prepared=prepared,
        max_input_chars=max_input_chars,
        request_options=request_options,
    )
    result, quality_calls = enforce_summary_quality(
        prepared,
        result,
        **request_options,
    )
    return result, len(chunks) + consolidation_calls + quality_calls


def restore_relative_dates(text: str, anchor: date, allowed_days: set[int]) -> str:
    def replace(match: re.Match[str]) -> str:
        day = int(match.group("day"))
        if day not in allowed_days:
            raise ValueError("unknown relative day")
        return (anchor + timedelta(days=day - 1)).isoformat()

    return RELATIVE_DAY_RE.sub(replace, text)


def write_archive(
    prepared: PreparedCase,
    model_result: dict[str, str],
    output_root: Path,
) -> str:
    output_path = prepared.task.output_path
    output_path.parent.mkdir(parents=True, exist_ok=True)
    # Keep the patient-id filename prefix intact because the structural parser
    # verifies it against the patient master table before atomic replacement.
    temp_path = output_path.with_name(f"{output_path.stem}.deepseek_tmp.docx")
    if temp_path.exists():
        temp_path.unlink()
    shutil.copy2(prepared.task.source_path, temp_path)
    try:
        document = Document(str(temp_path))
        parts = disease.extract_section5_parts(document)
        if not parts:
            raise RuntimeError("missing_section5")
        parts[disease.POST_TRANSFER_PART] = restore_relative_dates(
            model_result["post_transfer_condition"],
            prepared.anchor,
            prepared.allowed_days,
        )
        parts[disease.EXAM_PART] = restore_relative_dates(
            model_result["transfer_exam_results"],
            prepared.anchor,
            prepared.allowed_days,
        )
        disease.write_section5(document, parts)
        document.save(str(temp_path))
        repair_missing_section_properties(prepared.task.source_path, temp_path)

        repaired_document = Document(str(temp_path))
        if repaired_document.element.body.sectPr is None:
            raise RuntimeError("written_archive_missing_section_properties")

        parsed = archive_parser.parse_patient_archive(temp_path, output_root)
        if not parsed.is_valid or not parsed.summary_row:
            issue_codes = "|".join(parsed.errors[:8]) if parsed.errors else "unknown"
            raise RuntimeError("written_archive_validation_failed:" + issue_codes)
        if not parsed.summary_row.get("post_transfer_condition", "").strip():
            raise RuntimeError("written_post_transfer_condition_empty")
        if not parsed.summary_row.get("transfer_exam_results", "").strip():
            raise RuntimeError("written_transfer_exam_results_empty")
        os.replace(temp_path, output_path)
        return archive_parser.sha256_file(output_path)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def repair_missing_section_properties(source_path: Path, output_path: Path) -> bool:
    """Restore the archive A4 layout and reconnect its existing footer."""

    output_document = Document(str(output_path))
    if output_document.element.body.sectPr is not None:
        return False
    source_document = Document(str(source_path))
    source_sect_pr = source_document.element.body.sectPr
    if source_sect_pr is not None:
        section_properties = copy.deepcopy(source_sect_pr)
    else:
        layout_document = Document()
        section = layout_document.sections[0]
        section.page_width = Mm(210)
        section.page_height = Mm(297)
        section.top_margin = Mm(22)
        section.bottom_margin = Mm(20)
        section.left_margin = Mm(21)
        section.right_margin = Mm(21)
        section.header_distance = Mm(10)
        section.footer_distance = Mm(10)
        section_properties = copy.deepcopy(layout_document.element.body.sectPr)

    for reference in list(section_properties):
        if reference.tag in {qn("w:headerReference"), qn("w:footerReference")}:
            section_properties.remove(reference)
    footer_relationships = [
        relationship_id
        for relationship_id, relationship in output_document.part.rels.items()
        if relationship.reltype == RT.FOOTER
    ]
    if footer_relationships:
        footer_reference = OxmlElement("w:footerReference")
        footer_reference.set(qn("w:type"), "default")
        footer_reference.set(qn("r:id"), footer_relationships[0])
        section_properties.insert(0, footer_reference)
    output_document.element.body.append(section_properties)
    temp_path = output_path.with_name(f"{output_path.stem}.sectpr_tmp.docx")
    try:
        output_document.save(str(temp_path))
        os.replace(temp_path, output_path)
    finally:
        if temp_path.exists():
            temp_path.unlink()
    return True


def process_task(
    task: ArchiveTask,
    *,
    source_root: Path,
    output_root: Path,
    config: dict[str, Any],
    model: str,
    max_input_chars: int,
    timeout_seconds: float,
    max_retries: int,
    max_tokens: int,
    overwrite: bool,
    checkpoint_dir: Path,
) -> dict[str, Any]:
    started = time.perf_counter()
    checkpoint_path = checkpoint_dir / f"{task.patient_ref}.json"
    if task.output_path.exists() and not overwrite:
        section_properties_repaired = repair_missing_section_properties(
            task.source_path, task.output_path
        )
        if checkpoint_path.exists():
            checkpoint_path.unlink()
        return {
            "patient_ref": task.patient_ref,
            "category": task.category,
            "status": "skipped_existing",
            "section_properties_repaired": section_properties_repaired,
            "elapsed_seconds": 0.0,
        }
    try:
        prepared = prepare_case(task, source_root)
        summary, calls = generate_summary(
            prepared,
            config=config,
            model=model,
            max_input_chars=max_input_chars,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            max_tokens=max_tokens,
            checkpoint_path=checkpoint_path,
        )
        digest = write_archive(prepared, summary, output_root)
        if checkpoint_path.exists():
            checkpoint_path.unlink()
        return {
            "patient_ref": task.patient_ref,
            "category": task.category,
            "status": "created",
            "structured_daily": prepared.structured_daily,
            "source_chars": prepared.source_chars,
            "model_calls": calls,
            "output_sha256": digest,
            "elapsed_seconds": round(time.perf_counter() - started, 3),
        }
    except Exception as exc:  # noqa: BLE001 - per-file isolation is required
        chain: list[dict[str, Any]] = []
        current: Optional[BaseException] = exc
        while current is not None and len(chain) < 4:
            item: dict[str, Any] = {"type": type(current).__name__}
            status_code = getattr(current, "status_code", None)
            if status_code is not None:
                item["status_code"] = status_code
            message = re.sub(r"\s+", " ", str(current)).strip()
            if message:
                item["message"] = message[:240]
            chain.append(item)
            current = current.__cause__
        return {
            "patient_ref": task.patient_ref,
            "category": task.category,
            "status": "failed",
            "error_type": type(exc).__name__,
            "error_stage": str(exc).split(":", 1)[0][:100],
            "error_chain": chain,
            "elapsed_seconds": round(time.perf_counter() - started, 3),
        }


def load_config(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not data.get("base_url") or not data.get("api_key"):
        raise RuntimeError("config.json must contain base_url and api_key")
    return data


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(temp, path)


def run(args: argparse.Namespace) -> int:
    source_root = args.source_root.resolve()
    output_root = args.output_root.resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    for category in CATEGORIES:
        (output_root / category).mkdir(parents=True, exist_ok=True)
    checkpoint_dir = output_root / ".checkpoints"
    checkpoint_dir.mkdir(parents=True, exist_ok=True)

    tasks = discover_tasks(
        source_root,
        output_root,
        patient_id=args.patient_id,
        limit=args.limit,
    )
    config = load_config(args.config)
    manifest_path = output_root / "generation_manifest.jsonl"
    summary_path = output_root / "generation_summary.json"
    counts = {"created": 0, "skipped_existing": 0, "failed": 0}
    model_calls = 0
    started = time.perf_counter()

    options = {
        "source_root": source_root,
        "output_root": output_root,
        "config": config,
        "model": args.model,
        "max_input_chars": args.max_input_chars,
        "timeout_seconds": args.timeout_seconds,
        "max_retries": args.max_retries,
        "max_tokens": args.max_tokens,
        "overwrite": args.overwrite,
        "checkpoint_dir": checkpoint_dir,
    }
    with manifest_path.open("a", encoding="utf-8") as manifest:
        with ThreadPoolExecutor(max_workers=args.workers) as executor:
            futures = {
                executor.submit(process_task, task, **options): task.patient_ref
                for task in tasks
            }
            for completed, future in enumerate(as_completed(futures), 1):
                result = future.result()
                counts[result["status"]] += 1
                model_calls += int(result.get("model_calls", 0))
                result["recorded_at"] = datetime.now().astimezone().isoformat(
                    timespec="seconds"
                )
                manifest.write(json.dumps(result, ensure_ascii=False) + "\n")
                manifest.flush()
                if completed == 1 or completed % 5 == 0 or completed == len(tasks):
                    elapsed = max(time.perf_counter() - started, 0.001)
                    rate = completed / elapsed * 60
                    print(
                        f"progress={completed}/{len(tasks)} created={counts['created']} "
                        f"skipped={counts['skipped_existing']} failed={counts['failed']} "
                        f"model_calls={model_calls} rate={rate:.2f}/min",
                        flush=True,
                    )
                    _atomic_json(
                        summary_path,
                        {
                            "status": "running" if completed < len(tasks) else "complete",
                            "model": args.model,
                            "proxy_environment_used": False,
                            "source_root": str(source_root),
                            "output_root": str(output_root),
                            "total": len(tasks),
                            "completed": completed,
                            "counts": counts,
                            "model_calls": model_calls,
                            "elapsed_seconds": round(time.perf_counter() - started, 3),
                        },
                    )

    return 0 if counts["failed"] == 0 else 2


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=DEFAULT_SOURCE_ROOT)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument("--config", type=Path, default=Path("config.json"))
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    parser.add_argument("--max-input-chars", type=int, default=DEFAULT_MAX_INPUT_CHARS)
    parser.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS)
    parser.add_argument("--timeout-seconds", type=float, default=120.0)
    parser.add_argument("--max-retries", type=int, default=3)
    parser.add_argument("--patient-id")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--overwrite", action="store_true")
    return parser.parse_args(argv)


if __name__ == "__main__":
    raise SystemExit(run(parse_args()))

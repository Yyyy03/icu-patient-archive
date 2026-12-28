#!/usr/bin/env python3
"""Create a blinded five-case comparison dataset for ICU archive summaries.

The script samples completed patient archives with a fixed seed, strips direct
identifiers, converts calendar dates to relative ICU days, and sends only the
anonymized source sections (never the existing fifth chapter) to DeepSeek.  It
writes an anonymized JSON evidence bundle and a Markdown draft that can be
clinically reviewed before delivery.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, Optional

from docx import Document
from docx.document import Document as DocumentType
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph


SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import import_patient_archives_to_db as archive_parser  # noqa: E402


DEFAULT_SOURCE_DIR = Path(
    "output/patient_archives_template_style_20260909_repaired_20260913_"
    "semantic_no_first_day_patient_info/修复后Word"
)
DEFAULT_OUTPUT_DIR = Path("output/deepseek_five_case_comparison_20260913")
DEFAULT_MODEL = "DeepSeek-V4.1-Flash"
DEFAULT_SEED = 20260913
CASE_LABELS = ("病例 A", "病例 B", "病例 C", "病例 D", "病例 E")
CATEGORY_WITH_PRE = "带入科前记录"
CATEGORY_WITHOUT_PRE = "不带入科前记录"

SENSITIVE_LABEL_RE = re.compile(
    r"(?:patient[_ ]?id|患者(?:姓名|编号|号)|姓名|住院号|病案号|就诊号|"
    r"身份证(?:号)?|证件号|手机(?:号)?|电话|联系方式|联系人|家庭住址|"
    r"现住址|地址|床号|床位)",
    re.IGNORECASE,
)
DATE_RE = re.compile(
    r"(?<!\d)(?P<year>20\d{2})[-/.年](?P<month>0?[1-9]|1[0-2])"
    r"[-/.月](?P<day>0?[1-9]|[12]\d|3[01])日?(?!\d)"
)
COMPACT_DATE_RE = re.compile(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)")
PARTIAL_DATE_RANGE_RE = re.compile(
    r"(?<![\d.:])(?P<month>0[1-9]|1[0-2])[-/]"
    r"(?P<day1>0[1-9]|[12]\d|3[01])/(?P<day2>0[1-9]|[12]\d|3[01])"
    r"(?![\d.:])"
)
PARTIAL_DATE_RE = re.compile(
    # A month-day token must be standalone.  The punctuation guards prevent
    # lab/value ranges such as ``9.05-10.06`` and time ranges such as
    # ``08:05-08:08`` from being mistaken for dates during re-anonymization.
    r"(?<![\d.:])(?P<month>0[1-9]|1[0-2])[-/](?P<day>0[1-9]|[12]\d|3[01])(?![\d.:])"
)
RELATIVE_DAY_LABEL_RE = re.compile(
    r"(?<![A-Za-z0-9])ICU\s*D-?\d+(?!\d)", re.IGNORECASE
)
MEASUREMENT_SUFFIX_RE = re.compile(
    r"\s*(?:mmHg|cmH2O|mmol/L|(?:m|μ|µ|n|p)?g/(?:L|dL|mL|h|min|kg/min)|"
    r"U/L|IU/L|mL|L/min|次/分|次/min|%|‰|℃|°C|"
    r"×|x\s*10|\*\s*10|μ|ug/L|µg/L)",
    re.IGNORECASE,
)
ID_PATTERNS = (
    re.compile(r"(?i)\b(?:ZY|P|MRN)[-_]?\d{5,}[A-Za-z0-9_-]*\b"),
    re.compile(r"(?<!\d)\d{17}[0-9Xx](?!\d)"),
    re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
)
LABELED_VALUE_RE = re.compile(
    r"(?i)(patient[_ ]?id|患者(?:姓名|编号|号)|姓名|住院号|病案号|就诊号|"
    r"身份证(?:号)?|证件号|手机(?:号)?|电话|联系方式|联系人|家庭住址|"
    r"现住址|地址|床号|床位)\s*[：:=]?\s*[^\s，,；;。|]+"
)
CLINICIAN_NAME_RE = re.compile(
    r"[\u4e00-\u9fff]{2,4}\s*(?:科主任|主任医师|副主任医师|主治医师|住院医师|"
    r"医师|医生|护士长|护士)"
)
SPACED_FACILITY_RE = re.compile(
    r"东\s*南\s*大\s*学\s*附\s*属\s*中\s*大\s*医\s*院"
)
NAMED_FACILITY_RE = re.compile(
    r"[\u4e00-\u9fff]{2,16}(?:大学附属)?(?:医院|卫生院|医疗中心)"
)
WARD_RE = re.compile(
    r"科别\s*[^\s，,；;。]{1,16}\s*病区\s*[^\s，,；;。]{1,20}"
)
FACILITY_LOCATION_RE = re.compile(r"江北")


@dataclass(frozen=True)
class Candidate:
    path: Path
    category: str
    patient_id: str
    daily_count: int
    source_chars: int


def _iter_block_items(parent: DocumentType) -> Iterable[Paragraph | Table]:
    """Yield paragraphs and tables in document order."""

    for child in parent.element.body.iterchildren():
        if child.tag == qn("w:p"):
            yield Paragraph(child, parent)
        elif child.tag == qn("w:tbl"):
            yield Table(child, parent)


def _heading_level(paragraph: Paragraph) -> int:
    name = str(getattr(paragraph.style, "name", "") or "").strip()
    match = re.fullmatch(r"(?:Heading|标题)\s*([1-3])", name, re.IGNORECASE)
    return int(match.group(1)) if match else 0


def _table_lines(table: Table) -> list[str]:
    lines: list[str] = []
    for row in table.rows:
        values: list[str] = []
        seen: set[int] = set()
        for cell in row.cells:
            identity = id(cell._tc)
            if identity in seen:
                continue
            seen.add(identity)
            value = re.sub(r"\s+", " ", cell.text or "").strip()
            if value:
                values.append(value)
        if not values:
            continue
        if len(values) == 1:
            lines.append(values[0])
        else:
            lines.append("：".join(values))
    return lines


def _extract_section_two(document: DocumentType) -> str:
    """Extract section 2 only; skip the patient master and fifth chapter."""

    active = False
    lines: list[str] = []
    for block in _iter_block_items(document):
        if isinstance(block, Paragraph):
            text = re.sub(r"\s+", " ", block.text or "").strip()
            level = _heading_level(block)
            if level == 1:
                if re.match(r"^2(?:\.|、|\s)", text):
                    active = True
                    lines.append(text)
                    continue
                if active:
                    break
            if active and text:
                lines.append(text)
        elif active:
            lines.extend(_table_lines(block))
    return "\n".join(lines).strip()


def _known_sensitive_tokens(document: DocumentType, path: Path) -> set[str]:
    """Collect direct identifiers without persisting them."""

    tokens: set[str] = set()
    stem_parts = path.stem.split("_")
    if stem_parts:
        tokens.add(stem_parts[0].strip())
    if len(stem_parts) > 1:
        candidate_name = stem_parts[1].strip()
        if candidate_name and candidate_name not in {
            "重症患者档案",
            "含查房及病程记录",
        }:
            tokens.add(candidate_name)

    for table in document.tables[:3]:
        for row in table.rows:
            cells = []
            seen: set[int] = set()
            for cell in row.cells:
                identity = id(cell._tc)
                if identity in seen:
                    continue
                seen.add(identity)
                cells.append(re.sub(r"\s+", " ", cell.text or "").strip())
            if len(cells) < 2 or not SENSITIVE_LABEL_RE.search(cells[0]):
                continue
            for value in cells[1:]:
                if value and value not in {"未记录", "无", "不详"}:
                    tokens.add(value)
    return {value for value in tokens if len(value) >= 2}


def _relative_day(value: date, anchor: date) -> str:
    delta = (value - anchor).days + 1
    return f"ICU D{delta}" if delta > 0 else f"ICU D{delta}"


def _partial_date_is_measurement(text: str, match: re.Match[str]) -> bool:
    suffix = text[match.end() : match.end() + 32]
    followed_by_clock = bool(re.match(r"\s+\d{1,2}:\d{2}(?!\d)", suffix))
    return bool(MEASUREMENT_SUFFIX_RE.match(suffix)) and not followed_by_clock


def _replace_dates(text: str, anchor: date) -> str:
    def nearest_relative(month: int, day: int) -> str:
        alternatives: list[date] = []
        for candidate_year in (anchor.year - 1, anchor.year, anchor.year + 1):
            try:
                alternatives.append(date(candidate_year, month, day))
            except ValueError:
                pass
        if not alternatives:
            return "[日期已脱敏]"
        nearest = min(
            alternatives,
            key=lambda candidate: abs((candidate - anchor).days),
        )
        return _relative_day(nearest, anchor)

    def replace_match(match: re.Match[str]) -> str:
        try:
            value = date(
                int(match.group("year")),
                int(match.group("month")),
                int(match.group("day")),
            )
        except ValueError:
            return "[日期已脱敏]"
        return _relative_day(value, anchor)

    text = DATE_RE.sub(replace_match, text)

    def replace_compact(match: re.Match[str]) -> str:
        try:
            value = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            return "[日期已脱敏]"
        return _relative_day(value, anchor)

    text = COMPACT_DATE_RE.sub(replace_compact, text)

    def replace_partial_range(match: re.Match[str]) -> str:
        month = int(match.group("month"))
        first = nearest_relative(month, int(match.group("day1")))
        second = nearest_relative(month, int(match.group("day2")))
        return f"{first}/{second}"

    text = PARTIAL_DATE_RANGE_RE.sub(replace_partial_range, text)

    def replace_partial(match: re.Match[str]) -> str:
        # Standalone clinical ranges can be lexically identical to month-day
        # dates (for example ``CVP 12-14mmHg`` or ``WBC 09-10×10^9/L``).
        # A following clock time supports a real date; a following unit or
        # multiplier supports a measured range and must remain untouched.
        if _partial_date_is_measurement(text, match):
            return match.group(0)
        return nearest_relative(
            int(match.group("month")),
            int(match.group("day")),
        )

    return PARTIAL_DATE_RE.sub(replace_partial, text)


def _age_band(match: re.Match[str]) -> str:
    age = int(match.group(1))
    if age < 18:
        return "未成年患者"
    if age < 45:
        return "成年患者"
    if age < 60:
        return "中年患者"
    if age < 80:
        return "老年患者"
    return "高龄患者"


def anonymize_text(text: Any, tokens: Iterable[str], anchor: date) -> str:
    """Remove direct identifiers and generalize quasi-identifiers."""

    value = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    value = _replace_dates(value, anchor)
    for token in sorted(set(tokens), key=len, reverse=True):
        value = value.replace(token, "[已脱敏]")
    value = LABELED_VALUE_RE.sub(lambda m: f"{m.group(1)}：[已脱敏]", value)
    value = WARD_RE.sub("科别：[已脱敏] 病区：[已脱敏]", value)
    value = SPACED_FACILITY_RE.sub("医疗机构", value)
    value = NAMED_FACILITY_RE.sub("医疗机构", value)
    value = FACILITY_LOCATION_RE.sub("[院区已脱敏]", value)
    # Repeat because replacing "姓名 + 职称" in forms can expose a second
    # duplicated title immediately after the replacement token.
    for _ in range(4):
        updated = CLINICIAN_NAME_RE.sub("医务人员", value)
        if updated == value:
            break
        value = updated
    value = re.sub(r"(?:医务人员\s*){2,}", "医务人员", value)
    value = re.sub(r"(?<!\d)(\d{1,3})\s*岁", _age_band, value)
    value = re.sub(
        r"(?:床号|床位|病床)\s*[：:=]?\s*[A-Za-z0-9一-龥_-]+",
        "床位：[已脱敏]",
        value,
    )
    value = re.sub(
        r"(?:家庭住址|现住址|联系地址|地址)\s*[：:=]?\s*[^\n。；;]+",
        "地址：[已脱敏]",
        value,
    )
    for pattern in ID_PATTERNS:
        value = pattern.sub("[标识已删除]", value)
    value = re.sub(r"\[已脱敏\](?:\s*[，,、/]\s*\[已脱敏\])+", "[已脱敏]", value)
    value = re.sub(r"[ \t]+", " ", value)
    value = re.sub(r"\n{3,}", "\n\n", value)
    return value.strip()


def _privacy_findings(text: str, tokens: Iterable[str]) -> list[str]:
    findings: list[str] = []
    # ICU day labels are generated locally after source identifiers have been
    # removed.  A short numeric sensitive token (most commonly a bed number)
    # can coincidentally equal the relative day, e.g. token ``12`` in
    # ``ICU D12``.  That label is not an identifier and must not block an
    # otherwise anonymized case.  The same token still triggers the guard if
    # it appears anywhere outside a generated relative-day label.
    identifier_scan_text = RELATIVE_DAY_LABEL_RE.sub("<RELATIVE_DAY>", text)
    for token in tokens:
        if token and token in identifier_scan_text:
            findings.append("known_identifier")
            break
    has_partial_calendar_date = any(
        not _partial_date_is_measurement(text, match)
        for match in PARTIAL_DATE_RE.finditer(text)
    )
    if DATE_RE.search(text) or COMPACT_DATE_RE.search(text) or has_partial_calendar_date:
        findings.append("calendar_date")
    if any(pattern.search(text) for pattern in ID_PATTERNS):
        findings.append("identifier_pattern")
    if SPACED_FACILITY_RE.search(text):
        findings.append("facility_name")
    if FACILITY_LOCATION_RE.search(text):
        findings.append("facility_location")
    if CLINICIAN_NAME_RE.search(text):
        findings.append("clinician_name")
    if re.search(r"(?i)patient[_ ]?id\s*[：:=]\s*(?!\[)", text):
        findings.append("patient_id_value")
    return sorted(set(findings))


def _daily_anchor(daily_rows: list[dict[str, Any]]) -> date:
    values = [date.fromisoformat(row["archive_date"]) for row in daily_rows]
    return min(values)


def _anonymized_daily_rows(
    daily_rows: list[dict[str, Any]],
    tokens: Iterable[str],
    anchor: date,
) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []
    for row in sorted(daily_rows, key=lambda item: item["archive_date"]):
        row_date = date.fromisoformat(row["archive_date"])
        item = {"icu_day": _relative_day(row_date, anchor)}
        for key in (
            "daily_overview",
            "orders_execution",
            "rounds_record",
            "progress_record",
            "abnormal_labs_summary",
            "monitoring_data",
        ):
            value = anonymize_text(row.get(key, ""), tokens, anchor)
            if value:
                item[key] = value
        result.append(item)
    return result


def _source_char_count(parsed: archive_parser.ParsedArchive) -> int:
    return sum(
        len(str(value or ""))
        for row in parsed.daily_rows
        for key, value in row.items()
        if key != "archive_date"
    )


def collect_candidates(
    source_dir: Path,
    seed: int,
    required_per_category: int = 3,
) -> tuple[list[Candidate], int]:
    """Find a small reproducible rejection sample of eligible archives.

    Paths are shuffled before validation, so stopping once each stratum reaches
    its quota does not favor alphabetically early patients.
    """

    candidates: list[Candidate] = []
    scanned = 0
    rng = random.Random(seed)
    for category in (CATEGORY_WITH_PRE, CATEGORY_WITHOUT_PRE):
        category_dir = source_dir / category
        paths = sorted(category_dir.glob("*.docx"), key=lambda p: p.name.casefold())
        rng.shuffle(paths)
        accepted = 0
        for path in paths:
            scanned += 1
            parsed = archive_parser.parse_patient_archive(path, source_dir)
            if not parsed.is_valid or not parsed.summary_row:
                continue
            daily_count = len(parsed.daily_rows)
            source_chars = _source_char_count(parsed)
            if not (3 <= daily_count <= 35):
                continue
            if not (1200 <= source_chars <= 22000):
                continue
            if not parsed.summary_row.get("post_transfer_condition", "").strip():
                continue
            if not parsed.summary_row.get("transfer_exam_results", "").strip():
                continue
            candidates.append(
                Candidate(
                    path=path,
                    category=category,
                    patient_id=parsed.patient_id,
                    daily_count=daily_count,
                    source_chars=source_chars,
                )
            )
            accepted += 1
            if accepted >= required_per_category:
                break
    return candidates, scanned


def choose_candidates(candidates: list[Candidate], seed: int) -> list[Candidate]:
    rng = random.Random(seed)
    by_category = {
        category: [item for item in candidates if item.category == category]
        for category in (CATEGORY_WITH_PRE, CATEGORY_WITHOUT_PRE)
    }
    for values in by_category.values():
        rng.shuffle(values)
    if min(map(len, by_category.values())) < 2:
        raise RuntimeError("eligible archives are insufficient for stratified sampling")
    # The fifth slot is selected randomly from the two strata after each
    # contributes two cases.
    extra_category = rng.choice((CATEGORY_WITH_PRE, CATEGORY_WITHOUT_PRE))
    selected = by_category[CATEGORY_WITH_PRE][:2]
    selected += by_category[CATEGORY_WITHOUT_PRE][:2]
    selected += by_category[extra_category][2:3]
    rng.shuffle(selected)
    return selected


def build_case(candidate: Candidate, label: str) -> dict[str, Any]:
    parsed = archive_parser.parse_patient_archive(candidate.path, candidate.path.parent.parent)
    if not parsed.is_valid or not parsed.summary_row:
        raise RuntimeError(f"selected archive became invalid: {label}")
    document = Document(str(candidate.path))
    tokens = _known_sensitive_tokens(document, candidate.path)
    anchor = _daily_anchor(parsed.daily_rows)
    source_context = {
        "transfer_or_pre_icu_source": anonymize_text(
            _extract_section_two(document), tokens, anchor
        ),
        "daily_archives": _anonymized_daily_rows(parsed.daily_rows, tokens, anchor),
    }
    original = {
        "post_transfer_condition": anonymize_text(
            parsed.summary_row["post_transfer_condition"], tokens, anchor
        ),
        "transfer_exam_results": anonymize_text(
            parsed.summary_row["transfer_exam_results"], tokens, anchor
        ),
    }
    privacy_text = json.dumps(
        {"source_context": source_context, "original": original},
        ensure_ascii=False,
    )
    findings = _privacy_findings(privacy_text, tokens)
    if findings:
        raise RuntimeError(f"privacy guard failed for {label}: {','.join(findings)}")
    return {
        "case": label,
        "archive_type": candidate.category,
        "daily_count": candidate.daily_count,
        "source_context": source_context,
        "original": original,
    }


SYSTEM_PROMPT = """你是一名资深重症医学科医师。请根据已经脱敏的病例源记录，独立撰写第五章中的两个部分。你看不到也不得猜测原档案答案。

选择原则：
1. 只保留会影响病情判断、治疗方向、风险分层、器官功能趋势或转归判断的事实。
2. 转入后病情应体现主要问题、关键干预、反应或趋势、恶化与转折、最终转归。按 ICU D1、D2 的相对时间书写；没有新变化的日期可以不写。
3. 不要罗列所有异常检验。只有危急值、显著变化、持续异常、与主要问题直接相关或影响处置的检验才值得写。
4. 重要检查结果应优先写转入时问诊和查体、关键影像、心电或超声、病原学、器官功能与能够解释诊断或处置的检验结果。必须区分已经得到的结果与计划检查。
5. 保留原记录中的不确定性，不补写不存在的诊断、因果关系、疗效或结局。不要使用“重点问题：”这种模板句。
6. 语言应为自然、连贯、专业的中文，避免残句、标题碎片和重复句。

只返回一个 JSON 对象，键必须严格为 post_transfer_condition 和 transfer_exam_results，两个值都必须是非空字符串，不要返回 Markdown 或额外解释。"""


def _case_prompt(case: dict[str, Any]) -> str:
    payload = {
        "case": case["case"],
        "archive_type": case["archive_type"],
        "source_context": case["source_context"],
    }
    return "以下为已脱敏的病例源记录：\n" + json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")
    )


def _parse_json_response(text: str) -> Optional[dict[str, str]]:
    cleaned = re.sub(r"^```(?:json)?\s*", "", (text or "").strip())
    cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(cleaned[start : end + 1])
    except (json.JSONDecodeError, ValueError):
        return None
    aliases = {
        "post_transfer_condition": (
            "post_transfer_condition",
            "转入后病情",
        ),
        "transfer_exam_results": (
            "transfer_exam_results",
            "转入科室的问诊、体检及重要检查结果",
            "重要检查结果",
        ),
    }
    result: dict[str, str] = {}
    for target, options in aliases.items():
        for option in options:
            value = data.get(option)
            if isinstance(value, str) and value.strip():
                result[target] = value.strip()
                break
    return result if len(result) == 2 else None


def call_deepseek(
    case: dict[str, Any],
    *,
    base_url: str,
    api_key: str,
    model: str,
    timeout_seconds: float,
    max_retries: int,
) -> dict[str, str]:
    try:
        import httpx
        from openai import OpenAI
    except ImportError as exc:  # pragma: no cover - environment-specific
        raise RuntimeError("openai and httpx are required") from exc

    last_error: Optional[BaseException] = None
    for attempt in range(1, max_retries + 1):
        try:
            with httpx.Client(
                trust_env=False,
                timeout=httpx.Timeout(timeout_seconds),
            ) as http_client:
                client = OpenAI(
                    base_url=base_url,
                    api_key=api_key,
                    http_client=http_client,
                )
                response = client.chat.completions.create(
                    model=model,
                    messages=[
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": _case_prompt(case)},
                    ],
                    temperature=0.1,
                    max_tokens=4096,
                    response_format={"type": "json_object"},
                    reasoning_effort="none",
                )
            choices = getattr(response, "choices", None) or []
            if not choices:
                raise RuntimeError("model returned no choices")
            message = choices[0].message
            content = (getattr(message, "content", "") or "").strip()
            if not content:
                content = (getattr(message, "reasoning_content", "") or "").strip()
            parsed = _parse_json_response(content)
            if not parsed:
                raise RuntimeError("model did not return both required JSON strings")
            return parsed
        except Exception as exc:  # noqa: BLE001 - API errors require bounded retry
            last_error = exc
            if attempt < max_retries:
                time.sleep(min(2 ** attempt, 8))
    raise RuntimeError(f"DeepSeek request failed: {type(last_error).__name__}") from last_error


def _call_one(
    case: dict[str, Any],
    config: dict[str, Any],
    model: str,
    timeout_seconds: float,
    max_retries: int,
) -> dict[str, Any]:
    started = time.perf_counter()
    result = call_deepseek(
        case,
        base_url=config["base_url"],
        api_key=config["api_key"],
        model=model,
        timeout_seconds=timeout_seconds,
        max_retries=max_retries,
    )
    anchor = date(2000, 1, 1)
    sanitized = {
        key: anonymize_text(value, (), anchor)
        for key, value in result.items()
    }
    findings = _privacy_findings(json.dumps(sanitized, ensure_ascii=False), ())
    if findings:
        raise RuntimeError(
            f"privacy guard rejected model output for {case['case']}: {','.join(findings)}"
        )
    return {
        "case": case["case"],
        "deepseek": sanitized,
        "latency_seconds": round(time.perf_counter() - started, 3),
    }


def _md_quote(text: str) -> str:
    return "\n".join(f"> {line}" if line else ">" for line in text.splitlines())


def build_draft_report(bundle: dict[str, Any]) -> str:
    lines = [
        "# 五病例病情摘要盲测对比分析",
        "",
        "## 结论摘要",
        "",
        "本节待 Codex 根据五份脱敏源记录完成逐例事实核对后填写。",
        "",
        "## 方法",
        "",
        (
            f"本次使用固定随机种子 {bundle['sampling']['seed']}，先随机化两类文件顺序，"
            "再以结构校验、每日档案不少于 3 天且第五章两部分完整为纳入条件进行分层抽样。"
            "两类档案均被纳入。"
        ),
        "",
        (
            "发送给 DeepSeek 的材料仅包括脱敏后的第二章源记录和每日档案，未包含"
            "原第五章。姓名、患者号、住院号、身份证号、电话、床号、地址和医务人员"
            "姓名均被删除；真实日期被转换为 ICU D1、D2 等相对时间，精确年龄被分档。"
        ),
        "",
        (
            "评价维度为信息重要性、事实忠实度、趋势完整性、冗余度和临床可读性，"
            "每项 1 至 5 分。分数与结论将在逐句回查脱敏源记录后填写。"
        ),
        "",
    ]
    for case in bundle["cases"]:
        lines.extend(
            [
                f"## {case['case']}",
                "",
                f"档案类型：{case['archive_type']}；每日档案：{case['daily_count']} 天。",
                "",
                "### 转入后病情 原档案版本",
                "",
                _md_quote(case["original"]["post_transfer_condition"]),
                "",
                "### 转入后病情 DeepSeek 独立版本",
                "",
                _md_quote(case["deepseek"]["post_transfer_condition"]),
                "",
                "### 重要检查结果 原档案版本",
                "",
                _md_quote(case["original"]["transfer_exam_results"]),
                "",
                "### 重要检查结果 DeepSeek 独立版本",
                "",
                _md_quote(case["deepseek"]["transfer_exam_results"]),
                "",
                "### 本例评价",
                "",
                "待完成逐句事实核对。",
                "",
            ]
        )
    lines.extend(
        [
            "## 汇总评分",
            "",
            "| 病例 | 版本 | 信息重要性 | 事实忠实度 | 趋势完整性 | 冗余度 | 临床可读性 |",
            "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for case in bundle["cases"]:
        lines.append(f"| {case['case']} | 原档案 | 待评 | 待评 | 待评 | 待评 | 待评 |")
        lines.append(f"| {case['case']} | DeepSeek | 待评 | 待评 | 待评 | 待评 | 待评 |")
    lines.extend(
        [
            "",
            "## 综合建议",
            "",
            "待根据五例盲测结果填写。",
            "",
        ]
    )
    return "\n".join(lines)


def load_config(path: Path) -> dict[str, Any]:
    config = json.loads(path.read_text(encoding="utf-8"))
    if not config.get("base_url") or not config.get("api_key"):
        raise RuntimeError("config.json must contain base_url and api_key")
    return config


def run(args: argparse.Namespace) -> int:
    output_dir = args.output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    prepared_path = output_dir / "prepared_anonymized_cases.json"
    if args.prepared_input:
        prepared = json.loads(args.prepared_input.read_text(encoding="utf-8"))
        cases = prepared["cases"]
        sampling = prepared["sampling"]
        if len(cases) != len(CASE_LABELS):
            raise RuntimeError("prepared input must contain five cases")
    else:
        source_dir = args.source_dir.resolve()
        candidates, scanned_count = collect_candidates(source_dir, args.seed)
        selected = choose_candidates(candidates, args.seed)
        cases = [
            build_case(candidate, label)
            for candidate, label in zip(selected, CASE_LABELS)
        ]
        sampling = {
            "seed": args.seed,
            "eligible_candidates_used_for_sampling": len(candidates),
            "archives_scanned_until_quotas_filled": scanned_count,
            "case_count": len(cases),
            "stratified": True,
        }
        prepared = {
            "sampling": sampling,
            "privacy": {
                "direct_identifiers_removed": True,
                "calendar_dates_converted_to_relative_icu_days": True,
                "exact_ages_generalized": True,
                "original_fifth_chapter_sent_to_model": False,
                "proxy_environment_used": False,
            },
            "cases": cases,
        }
        prepared_serialized = json.dumps(prepared, ensure_ascii=False, indent=2)
        prepared_findings = _privacy_findings(
            json.dumps(cases, ensure_ascii=False), ()
        )
        if prepared_findings:
            raise RuntimeError(
                "prepared bundle failed the global privacy guard: "
                + ",".join(prepared_findings)
            )
        prepared_path.write_text(prepared_serialized + "\n", encoding="utf-8")
        if args.prepare_only:
            print(
                json.dumps(
                    {
                        "status": "prepared",
                        "case_count": len(cases),
                        "archives_scanned_until_quotas_filled": scanned_count,
                        "prepared_path": str(prepared_path),
                    },
                    ensure_ascii=False,
                )
            )
            return 0

    config = load_config(args.config)
    outputs: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = {
            executor.submit(
                _call_one,
                case,
                config,
                args.model,
                args.timeout_seconds,
                args.max_retries,
            ): case["case"]
            for case in cases
        }
        for future in as_completed(futures):
            label = futures[future]
            outputs[label] = future.result()
            print(f"completed {label}", flush=True)

    for case in cases:
        model_output = outputs[case["case"]]
        case["deepseek"] = model_output["deepseek"]
        case["latency_seconds"] = model_output["latency_seconds"]

    bundle = {
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "sampling": sampling,
        "model": args.model,
        "privacy": {
            "direct_identifiers_removed": True,
            "calendar_dates_converted_to_relative_icu_days": True,
            "exact_ages_generalized": True,
            "original_fifth_chapter_sent_to_model": False,
            "proxy_environment_used": False,
        },
        "cases": cases,
    }
    serialized = json.dumps(bundle, ensure_ascii=False, indent=2)
    final_findings = _privacy_findings(
        json.dumps(bundle["cases"], ensure_ascii=False), ()
    )
    if final_findings:
        raise RuntimeError(
            "final bundle failed the global privacy guard: "
            + ",".join(final_findings)
        )
    evidence_path = output_dir / "anonymized_comparison_data.json"
    evidence_path.write_text(serialized + "\n", encoding="utf-8")
    report_path = output_dir / "deepseek_five_case_comparison_report.md"
    report_path.write_text(build_draft_report(bundle), encoding="utf-8")
    digest = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
    print(
        json.dumps(
            {
                "status": "ok",
                "eligible_candidates_used_for_sampling": sampling[
                    "eligible_candidates_used_for_sampling"
                ],
                "archives_scanned_until_quotas_filled": sampling[
                    "archives_scanned_until_quotas_filled"
                ],
                "case_count": len(cases),
                "evidence_sha256": digest,
                "report_path": str(report_path),
            },
            ensure_ascii=False,
        )
    )
    return 0


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", type=Path, default=DEFAULT_SOURCE_DIR)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--config", type=Path, default=Path("config.json"))
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--max-retries", type=int, default=3)
    parser.add_argument("--timeout-seconds", type=float, default=180.0)
    parser.add_argument(
        "--prepare-only",
        action="store_true",
        help="read and anonymize DOCX files without making network requests",
    )
    parser.add_argument(
        "--prepared-input",
        type=Path,
        help="call the model from a previously prepared anonymized JSON bundle",
    )
    return parser.parse_args(argv)


if __name__ == "__main__":
    raise SystemExit(run(parse_args()))

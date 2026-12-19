import argparse
import csv
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from docx import Document
try:
    from openai import OpenAI
except ModuleNotFoundError:  # Deterministic helpers can run without the SDK.
    OpenAI = None

import build_patient_archive as archive

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
P_TAG = f"{{{W_NS}}}p"
SECTPR_TAG = f"{{{W_NS}}}sectPr"
T_TAG = f"{{{W_NS}}}t"
TBL_TAG = f"{{{W_NS}}}tbl"
PPR_TAG = f"{{{W_NS}}}pPr"
PSTYLE_TAG = f"{{{W_NS}}}pStyle"
VAL_ATTR = f"{{{W_NS}}}val"

CONFIG_PATH = Path.cwd() / "config.json"
SECTION5_HEADING = "5. 病情发展摘要"
MAX_INPUT_CHARS = 15000
DEFAULT_MAX_TOKENS = 4096


class ContextLengthError(RuntimeError):
    """Raised when the model cannot fit prompt and requested output."""


def _positive_int(value, default, field):
    if value is None:
        value = default
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise SystemExit(f"config.json 字段 {field} 必须是正整数") from exc
    if parsed < 1:
        raise SystemExit(f"config.json 字段 {field} 必须是正整数")
    return parsed


def load_config():
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        config = json.load(f)
    for key in ("base_url", "api_key", "model"):
        if not config.get(key):
            raise SystemExit(f"config.json 缺少字段：{key}")
    config["max_tokens"] = _positive_int(
        config.get("max_tokens"), DEFAULT_MAX_TOKENS, "max_tokens"
    )
    config["max_input_chars"] = _positive_int(
        config.get("max_input_chars"), MAX_INPUT_CHARS, "max_input_chars"
    )
    return config


MERGED_TRANSFER_PART = "转入前病情及转入原因"
REASON_ONLY_PART = "转入原因"
POST_TRANSFER_PART = "转入后病情"
EXAM_PART = "转入科室的问诊、体检及重要检查结果"
SECTION5_REQUIRED_PARTS = (
    POST_TRANSFER_PART,
    EXAM_PART,
)
SECTION5_PARTS = (
    MERGED_TRANSFER_PART,
    REASON_ONLY_PART,
) + SECTION5_REQUIRED_PARTS
LEGACY_SECTION5_PARTS = (
    "转入前病情",
)
ALL_SECTION5_PARTS = SECTION5_PARTS + LEGACY_SECTION5_PARTS
LEGACY_PRE_TRANSFER_PART = "转入前病情"
LEGACY_REASON_PART = "转入原因"

TREND_LABEL = "病情发展趋势："
CURRENT_STATUS_LABEL = "转出/目前情况："

IMPORTANT_EXAM_RE = re.compile(
    r"(?:CT|CTA|CTP|MRI|MRA|MRV|磁共振|超声|彩超|心电图|脑电图|"
    r"X线|胸片|床旁片|DR|DSA|血管造影)",
    re.IGNORECASE,
)
TRANSFER_EVENT_RE = re.compile(
    r"(?:转入|转出|转科|出科|出院|死亡(?!率)|离院|转院)"
)
EXAM_RESULT_MARKER_RE = re.compile(
    r"(?:示[:：]|提示[:：]?|结果[:：]|报告[:：]|诊断[:：]|检查可见|显示[:：]?)"
)
BOUNDARY_MONITOR_LABELS = (
    "神志状态",
    "体温",
    "心率",
    "脉搏",
    "呼吸频率",
    "收缩压",
    "舒张压",
    "血氧饱和度",
    "呼吸/通气模式",
    "呼吸气道方式",
    "呼吸机类型",
)
NUMERIC_BOUNDARY_LABELS = {
    "体温",
    "心率",
    "脉搏",
    "呼吸频率",
    "收缩压",
    "舒张压",
    "血氧饱和度",
}

SYSTEM_PROMPT = (
    "你是重症医学科主治医师，请根据患者转入前资料及入科以来的资料，"
    "按医院出院记录/转科记录的规范表述，重写第五章病情发展摘要。"
    "固定输出三个小节。若提供可靠入科前记录，首节为【转入前病情及转入原因】；"
    "若未提供入科前记录，首节只写【转入原因】，不得设置或虚构转入前病情。"
    "其后均为【转入后病情】【转入科室的问诊、体检及重要检查结果】。\n\n"
    "总体要求：\n"
    "1. 只能使用所给病历事实；不得补写未记录的诊断、查体、生命体征、检查结果、"
    "用药、操作、疗效或转归。缺失信息写“原始记录未提供”，不得套用“正常/平稳”等模板。\n"
    "2. 时间、药名、操作名、检查结论和转归要尽可能具体；明确区分医嘱/计划与已经实施的治疗，"
    "明确区分申请检查与已有检查报告。\n"
    "3. 同时交代转入ICU与转出ICU/出院/死亡（如记录中确有），不要把诊断简单重复为转科原因。\n"
    "4. 采用正式病历语体，按时间顺序连贯叙述，不评价诊疗，不输出解释或免责声明。"
    "避免把同一事实分别重复在“出院记录、主要治疗、病情发展”等多个格式标签下。\n\n"
    "各段写法：\n"
    "【转入前病情及转入原因】\n"
    "- 以“转入前经过：”开头，按时间顺序写清入院主诉、症状性质和持续时间、既往用药，"
    "曾到哪些医院就诊、做过什么检查、接受什么治疗及效果，本次症状较前发生的变化。\n"
    "- 接着写到我院急诊或门诊就诊后的主要检查、检验及异常结果、考虑诊断、收入我院哪个科室。\n"
    "- 继续写收入院后在其他科室已经实施的治疗；按明确日期写病情变化，"
    "何时请ICU会诊、会诊前后采取了哪些紧急处理，以及何时转入ICU。\n"
    "- 随后分别写“转入ICU原因：”和“转入时呼吸情况：”。严格以转入ICU为资料边界，"
    "不得把转入后的治疗、检查或转归写入本段。缺少转入前资料时要如实说明，不得省略本小节。\n\n"
    "【转入后病情】\n"
    "- 仿照所给病程记录风格，以“病情发展趋势：患者入科D×（或住院D×），截至总结日病情危重/"
    "好转/稳定，目前主要问题：”开头；随后按诊断或器官系统用1、2、3……编号。\n"
    "- 每个问题均按“转入时基线或前期状态—有日期的关键变化—代表性客观数据及升降趋势—已经"
    "实施的治疗—治疗效果或总结日状态”书写。必须覆盖每日档案中从转入ICU至总结日的全部住院日；"
    "连续多日同类状态合并成趋势，不逐日机械罗列，也不得只摘录最后一天。\n"
    "- 重点呈现神志/一般状态、呼吸支持与氧合、循环及血管活性药、感染与体温/白细胞/CRP/PCT、"
    "肾功能与液体平衡、胃肠及营养、凝血/VTE、重要引流和其他主要器官功能。明确写改善、稳定、"
    "波动或恶化。药名、剂量、检查数值和操作只保留足以解释趋势转折的代表性内容。\n"
    "- 抢救或突发事件必须保留明确日期/时间、症状体征、紧急处理及处理结果；会诊意见只保留"
    "真正影响治疗调整的结论。\n"
    "- 气管插管患者必须写明有记录的拔管日期；拔管后使用无创通气、高流量氧疗或其他序贯支持时，"
    "写清先后关系及低氧/氧合变化。最后用“转出/目前情况：”概括总结日状态、转出/出科原因及"
    "转出时呼吸情况；只有资料支持时才能写稳定、好转或可转出。死亡或其他转归必须如实写。\n"
    "- 不要重复书写患者姓名、主诉和完整诊断清单；除非与趋势转折直接相关，不抄录冗长查体或手术全称。\n\n"
    "【转入科室的问诊、体检及重要检查结果】\n"
    "- 先写生命体征，必须分别采用资料中标明的护理单首组和末组数据；不要用范围或自行取平均。\n"
    "- 再以“转出时最近记录：”写最终转出查体或病情状态。必须优先使用转出当天、时间上"
    "最接近转出时点的病程或查房记录；不得用入院查体替代最终转出查体。写神志/一般状态、"
    "呼吸支持及呼吸系统、循环系统、腹部等实际有记录的项目。\n"
    "- 最后写重要检查结果：按日期列出资料中全部CT、超声、心电图、脑电图及其他重要影像/"
    "功能检查的关键结论，并补充影响诊疗的关键检验结果；无报告时不得把检查医嘱写成结果。\n\n"
    "请严格按以下格式输出，不要输出其他任何内容：\n"
    "有入科前记录时：\n【转入前病情及转入原因】\n转入前经过：（连贯病历文字）\n"
    "转入ICU原因：（病历文字）\n转入时呼吸情况：（病历文字）\n\n"
    "无入科前记录时改为：\n【转入原因】\n转入ICU原因：（病历文字）\n"
    "转入时呼吸情况：（病历文字）\n\n"
    "【转入后病情】\n病情发展趋势：患者入科D×，……目前主要问题：\n"
    "1、问题/系统：（时序趋势、治疗及结果）\n2、问题/系统：（时序趋势、治疗及结果）\n"
    "转出/目前情况：（总结日状态、转出原因及转出时呼吸情况）\n\n"
    "【转入科室的问诊、体检及重要检查结果】\n护理单首末组生命体征或缺失说明。\n"
    "转入/转出时问诊、查体及关键检验摘要：转出时最近记录：（病历文字）\n"
    "重要检查结果：（病历文字）\n"
)


def build_messages(
    old_summary,
    daily_text,
    required_context="",
    pre_transfer_context="",
):
    user_parts = []
    if old_summary:
        user_parts.append(
            "以下是上次生成的病情发展摘要，仅用于核对是否遗漏；"
            "如与后附原始资料不一致，以原始资料为准，不得沿用无法核实的表述：\n"
            + old_summary
        )
    if pre_transfer_context:
        user_parts.append(
            "以下是患者转入ICU前的原始资料。必须据此生成【转入前病情及转入原因】，"
            "且不得混入转入后的治疗和转归：\n" + pre_transfer_context
        )
    else:
        user_parts.append(
            "本患者没有可用的入科前记录。首节必须使用【转入原因】，不得输出"
            "【转入前病情】或【转入前病情及转入原因】，不得虚构入科前经过。"
        )
    user_parts.append(
        "患者入科以来按住院日整理的每日记录如下。生成【转入后病情】时必须覆盖其中"
        "每一个日期，并将连续同向变化整合为趋势：\n" + daily_text
    )
    if required_context:
        user_parts.append(
            "以下为必须优先、逐项核对的结构化资料。生命体征必须使用这里给出的首组和末组；"
            "转入/转出事件与重要检查不得无故省略：\n" + required_context
        )
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "\n\n".join(user_parts)},
    ]


def truncate_daily_text(text, max_chars=MAX_INPUT_CHARS):
    if len(text) <= max_chars:
        return text

    date_matches = list(
        re.finditer(r"(?m)^【\d{4}-\d{2}-\d{2}】\s*$", text)
    )
    if len(date_matches) >= 2:
        preamble = text[:date_matches[0].start()].rstrip()
        chunks = []
        for index, match in enumerate(date_matches):
            end = (
                date_matches[index + 1].start()
                if index + 1 < len(date_matches)
                else len(text)
            )
            chunks.append(text[match.start():end].strip())

        separator_chars = max(0, len(chunks) - 1) * 2
        available = max_chars - len(preamble) - separator_chars - (2 if preamble else 0)
        per_day = available // len(chunks)
        if per_day >= 36:
            marker = "\n…（本日中段省略）…\n"
            shortened = []
            for chunk in chunks:
                if len(chunk) <= per_day:
                    shortened.append(chunk)
                    continue
                content_budget = max(1, per_day - len(marker))
                head_chars = max(16, int(content_budget * 0.68))
                tail_chars = max(0, content_budget - head_chars)
                shortened.append(
                    chunk[:head_chars]
                    + marker
                    + (chunk[-tail_chars:] if tail_chars else "")
                )
            result = (preamble + "\n\n" if preamble else "") + "\n\n".join(shortened)
            return result[:max_chars]

    marker = "\n……（中间记录过长，已省略）……\n"
    content_budget = max(1, max_chars - len(marker))
    head_chars = content_budget // 2
    tail_chars = content_budget - head_chars
    return text[:head_chars] + marker + text[-tail_chars:]


def build_pre_transfer_context(pre_rows, max_chars=3500):
    """Build source-grounded context only when effective pre-transfer data exist."""
    merged = archive.merge_pre_rows(pre_rows)
    if not merged or not merged.get("_has_effective_content"):
        return ""

    field_labels = (
        ("pre_summary", "转入前摘要"),
        ("pre_exams", "转入前检查"),
        ("pre_check", "转入前检验"),
        ("pre_surgery_record", "转入前手术记录"),
        ("pre_pathological_record", "转入前病理记录"),
    )
    lines = []
    for field, label in field_labels:
        value = re.sub(r"\s+", " ", merged.get(field, "") or "").strip()
        if value:
            lines.append(f"{label}：{value}")
    context = "\n".join(lines)
    if len(context) <= max_chars:
        return context
    head = context[: max_chars - 401]
    tail = context[-400:]
    return head + "\n……（转入前资料过长，已省略中间部分）……\n" + tail


def _condense_pre_transfer_record(text, max_chars=700):
    normalized = re.sub(r"\s+", " ", text or "").strip()
    normalized = re.sub(r"^病例摘要[:：]\s*", "", normalized)
    if len(normalized) <= 420:
        return normalized

    sentences = [
        sentence.strip()
        for sentence in re.split(r"(?<=[。！？])", normalized)
        if sentence.strip()
    ]
    if not sentences:
        return _compact_source_value(normalized, max_chars)

    # The first sentence is usually the chief complaint; the second commonly
    # carries symptom character, accompanying symptoms and important negatives.
    selected_indexes = set(range(min(2, len(sentences))))
    marker_re = re.compile(
        r"症状加重|就诊|收治入院|收入院|拟.{0,30}收治|"
        r"予.{0,80}治疗|入院诊断|诊断考虑"
    )
    for index, sentence in enumerate(sentences):
        if marker_re.search(sentence):
            selected_indexes.add(index)

    selected = []
    total = 0
    for index in sorted(selected_indexes):
        sentence = sentences[index]
        if (
            len(sentence) > 280
            and index > 1
            and not re.search(r"入院诊断|诊断考虑", sentence)
        ):
            continue
        if len(sentence) > 320:
            sentence = _compact_source_value(sentence, 320)
        if selected and total + len(sentence) > max_chars:
            continue
        selected.append(sentence)
        total += len(sentence)
    result = "".join(selected)
    return result or _compact_source_value(normalized, max_chars)


def build_pre_transfer_summary(pre_rows):
    """Create a deterministic optional summary for local rewrite mode."""
    merged = archive.merge_pre_rows(pre_rows)
    if not merged or not merged.get("_has_effective_content"):
        return ""

    summary = re.sub(r"\s+", " ", merged.get("pre_summary", "") or "").strip()
    if (
        not summary
        or summary[:1] in "：:；;，,"
        or not re.search(r"患者|因|主诉|症状|就诊|入院|转入|收入|既往", summary)
    ):
        summary = "原始转入前资料未单列病情摘要。"

    detail_labels = (
        ("pre_exams", "转入前检查"),
        ("pre_check", "转入前检验"),
        ("pre_surgery_record", "其他科室诊疗、病情变化及转ICU经过"),
        ("pre_pathological_record", "病理"),
    )
    details = []
    for field, label in detail_labels:
        value = re.sub(r"\s+", " ", merged.get(field, "") or "").strip()
        if value:
            compact = _compact_source_value(value, 800).rstrip("。；; ")
            details.append(f"{label}：{compact}")
    detail_text = "；".join(details)
    if not detail_text:
        detail_text = "原始转入前资料未单列检查、检验、其他科室治疗或转ICU经过。"

    return (
        f"转入前记录：{_ensure_period(_condense_pre_transfer_record(summary))}\n"
        f"转入前主要诊疗：{_ensure_period(detail_text)}"
    )


def _monitor_alias(label):
    if "体温" in label and "部位" not in label:
        return "体温"
    if "血氧饱和度" in label:
        return "血氧饱和度"
    if "呼吸频率" in label:
        return "呼吸频率"
    if "收缩压" in label:
        return "收缩压"
    if "舒张压" in label:
        return "舒张压"
    if "心率" in label:
        return "心率"
    if "脉搏" in label:
        return "脉搏"
    for expected in BOUNDARY_MONITOR_LABELS:
        if expected in label:
            return expected
    return ""


def build_boundary_vitals(post_rows):
    """Return each vital/monitor field's first and last nursing observation."""
    values_by_label = {}
    for row in sorted(post_rows, key=lambda item: item.get("date", "")):
        date_label = row.get("date", "")[:10]
        for series in archive.parse_monitor(row.get("monitor", "")):
            alias = _monitor_alias(series.get("label", ""))
            if not alias:
                continue
            for time_label, value in series.get("points", []):
                value = str(value).strip()
                if not value or value.casefold() in {"nan", "none", "null", "-", "--"}:
                    continue
                if alias in NUMERIC_BOUNDARY_LABELS and archive.as_number(value) is None:
                    continue
                stamp = " ".join(part for part in (date_label, time_label) if part)
                values_by_label.setdefault(alias, []).append((stamp, value))

    if not values_by_label:
        return "护理单未提供可解析的首组和末组生命体征。"

    priority = {label: index for index, label in enumerate(BOUNDARY_MONITOR_LABELS)}
    first_items = []
    last_items = []
    for label in sorted(values_by_label, key=lambda item: priority.get(item, 999)):
        observations = sorted(values_by_label[label], key=lambda item: item[0])
        first_stamp, first_value = observations[0]
        last_stamp, last_value = observations[-1]
        first_items.append(f"{label} {first_value}（{first_stamp or '时间未记录'}）")
        last_items.append(f"{label} {last_value}（{last_stamp or '时间未记录'}）")
    return (
        "护理单首组生命体征：" + "；".join(first_items) + "。\n"
        "护理单末组生命体征：" + "；".join(last_items) + "。"
    )


def _compact_source_value(value, max_chars=700):
    text = re.sub(r"\s+", " ", archive.clean_label_text(value)).strip()
    if len(text) <= max_chars:
        return text
    tail_chars = min(180, max_chars // 3)
    return text[: max_chars - tail_chars - 1] + "…" + text[-tail_chars:]


def _exam_result_near(text, match):
    after = text[match.end(): min(len(text), match.end() + 32)]
    return bool(
        re.match(
            r"^[^。；;\n]{0,24}(?:示[:：]?|提示[:：]?|显示[:：]?|报告[:：])",
            after,
        )
    )


def _context_snippets(text, pattern, max_chars, require_result=False):
    snippets = []
    for match in pattern.finditer(text):
        starts = [text.rfind(marker, 0, match.start()) for marker in ("\n", "。")]
        start = max(starts) + 1
        ends = [
            position
            for position in (text.find("\n", match.end()), text.find("。", match.end()))
            if position >= 0
        ]
        end = min(ends) + 1 if ends else len(text)
        date_matches = list(
            re.finditer(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:\s+\d{1,2}:\d{2})?", text[start:match.start()])
        )
        if date_matches:
            start += date_matches[-1].start()
        snippet = text[start:end].strip()
        if require_result and not _exam_result_near(text, match):
            continue
        snippet = _compact_source_value(snippet, max_chars)
        if snippet:
            snippets.append(snippet)
    return snippets


def _matching_source_records(post_rows, pattern, max_chars, require_result=False):
    matches = []
    seen = set()
    for row in sorted(post_rows, key=lambda item: item.get("date", "")):
        raw_text = row.get("operation_record", "")
        records = archive.parse_structured_clinical_records(raw_text)
        if records:
            for record in records:
                combined = f"{record['title']} {record['value']}"
                combined_matches = list(pattern.finditer(combined))
                if not combined_matches:
                    continue
                if require_result and not any(
                    _exam_result_near(combined, match) for match in combined_matches
                ):
                    continue
                value = _compact_source_value(record["value"], max_chars)
                if not value:
                    continue
                line = f"{record['timestamp'][:16]} {record['title']}：{value}"
                key = archive.canonical_clinical_text(line)
                if key and key not in seen:
                    seen.add(key)
                    matches.append(line)

        source_date = row.get("date", "")[:10]
        for line in re.split(r"[\r\n]+", archive.norm(raw_text)):
            line_matches = list(pattern.finditer(line))
            if not line_matches:
                continue
            if require_result and not any(
                _exam_result_near(line, match) for match in line_matches
            ):
                continue
            value = _compact_source_value(line, max_chars)
            key = archive.canonical_clinical_text(value)
            if value and key and key not in seen:
                seen.add(key)
                prefix = "" if re.match(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}", value) else source_date
                matches.append(f"{prefix} {value}".strip())

        inspection_text = archive.norm(row.get("inspection_visit", ""))
        for value in _context_snippets(
            inspection_text,
            pattern,
            max_chars=max_chars,
            require_result=require_result,
        ):
            key = archive.canonical_clinical_text(value)
            if value and key and key not in seen:
                seen.add(key)
                prefix = "" if re.match(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}", value) else source_date
                matches.append(f"{prefix} {value}".strip())
    return matches


TRANSFER_OUT_RECORD_RE = re.compile(r"(?:转出|转科|出科|出院)(?:记录|小结|前查房)?")
TRANSFER_EXAM_MARKERS = (
    "转出当天查体",
    "转出时查体",
    "转出前查房",
    "转出前查体",
    "转科前查房",
    "转科前查体",
    "目前情况",
    "当前情况",
)
TRANSFER_EXAM_FINDING_RE = re.compile(
    r"查体|神志|意识|瞳孔|口唇|伸舌|呼吸|气管|血氧|氧合|"
    r"啰音|心率|心律|血压|循环|腹部|双下肢|水肿|引流"
)


def _normalize_timestamp(value):
    text = (value or "").strip().replace("/", "-")
    match = re.search(r"\d{4}-\d{2}-\d{2}(?:\s+\d{2}:\d{2}(?::\d{2})?)?", text)
    if not match:
        return ""
    timestamp = match.group(0)
    if len(timestamp) == 10:
        timestamp += " 00:00:00"
    elif len(timestamp) == 16:
        timestamp += ":00"
    return timestamp


def _transfer_out_timestamp(post_rows):
    timestamps = []
    for row in post_rows:
        patient_info = archive.norm(row.get("patient_info", ""))
        match = re.search(
            r"出科时间[:：]\s*(\d{4}[-/]\d{2}[-/]\d{2}\s+\d{2}:\d{2}(?::\d{2})?)",
            patient_info,
        )
        if match:
            timestamps.append(_normalize_timestamp(match.group(1)))
        for record in archive.parse_structured_clinical_records(
            row.get("operation_record", "")
        ):
            if TRANSFER_OUT_RECORD_RE.search(record.get("title", "")):
                timestamps.append(_normalize_timestamp(record.get("timestamp", "")))
    if timestamps:
        return max(value for value in timestamps if value)
    row_timestamps = [
        _normalize_timestamp(row.get("date", "")) for row in post_rows
    ]
    return max((value for value in row_timestamps if value), default="")


def _extract_transfer_exam_value(value, max_chars=900):
    text = re.sub(r"\s+", " ", archive.clean_label_text(value)).strip()
    if not text:
        return ""

    marker_positions = [
        (text.rfind(marker), marker) for marker in TRANSFER_EXAM_MARKERS
        if marker in text
    ]
    if marker_positions:
        position, marker = max(marker_positions)
        text = text[position + len(marker):].lstrip("：:，,。；; ")
        boundary = re.search(
            r"(?:诊疗经过|转科目的|注意事项|目前诊断|入院诊断|病例摘要)[:：]",
            text,
        )
        if boundary and boundary.start() > 12:
            text = text[:boundary.start()]
    elif re.search(r"(?:入院查体|入院时查体|体格检查)[:：]", text):
        return ""

    sentences = [
        sentence.strip()
        for sentence in re.split(r"(?<=[。！？；])", text)
        if sentence.strip()
    ]
    selected = [sentence for sentence in sentences if TRANSFER_EXAM_FINDING_RE.search(sentence)]
    if selected:
        text = "".join(selected)
    if not TRANSFER_EXAM_FINDING_RE.search(text):
        return ""
    return _compact_source_value(text, max_chars)


def build_nearest_transfer_out_exam(post_rows):
    """Return the closest transfer-day exam/status without reusing admission exam."""
    transfer_timestamp = _transfer_out_timestamp(post_rows)
    transfer_date = transfer_timestamp[:10]
    candidates = []

    def add_candidate(timestamp, title, value, priority):
        timestamp = _normalize_timestamp(timestamp)
        if not timestamp:
            return
        snippet = _extract_transfer_exam_value(value)
        if not snippet:
            return
        same_day = int(not transfer_date or timestamp[:10] == transfer_date)
        not_after = int(not transfer_timestamp or timestamp <= transfer_timestamp)
        candidates.append(
            ((same_day, not_after, priority, timestamp), timestamp, title, snippet)
        )

    for row in post_rows:
        row_timestamp = _normalize_timestamp(row.get("date", ""))
        raw_text = row.get("operation_record", "")
        records = archive.parse_structured_clinical_records(raw_text)
        for record in records:
            title = record.get("title", "")
            value = record.get("value", "")
            if re.search(r"(?:入院记录|首次病程)", title) and not TRANSFER_OUT_RECORD_RE.search(title):
                continue
            is_transfer = bool(TRANSFER_OUT_RECORD_RE.search(title))
            has_marker = any(marker in value for marker in TRANSFER_EXAM_MARKERS)
            if is_transfer or has_marker or TRANSFER_EXAM_FINDING_RE.search(value):
                priority = 4 if is_transfer else 3 if has_marker else 2
                add_candidate(record.get("timestamp", ""), title or "病程记录", value, priority)

        for line in re.split(r"[\r\n]+", archive.norm(raw_text)):
            if any(marker in line for marker in TRANSFER_EXAM_MARKERS):
                add_candidate(row_timestamp, "转出当日病程记录", line, 3)

        inspection_text = archive.norm(row.get("inspection_visit", ""))
        if inspection_text:
            embedded = re.findall(
                r"\d{4}[-/]\d{2}[-/]\d{2}\s+\d{2}:\d{2}(?::\d{2})?",
                inspection_text,
            )
            inspection_timestamp = embedded[-1] if embedded else row_timestamp
            add_candidate(inspection_timestamp, "转出当日查房记录", inspection_text, 3)

    if not candidates:
        return "原始记录未提供转出当天或最接近转出时点的查体/病情记录。"
    _, timestamp, title, snippet = max(candidates, key=lambda item: item[0])
    return f"{timestamp[:16]} {title}：{snippet}"


def build_required_context(post_rows):
    dates = sorted(
        {row.get("date", "")[:10] for row in post_rows if row.get("date")}
    )
    parts = []
    if dates:
        parts.append(f"病历记录日期范围：{dates[0]}至{dates[-1]}。")
    parts.append(build_boundary_vitals(post_rows))
    parts.append(
        "转出当天最近查体/病情状态（最终转出查体只能使用本项，不得以入院查体替代）：\n- "
        + build_nearest_transfer_out_exam(post_rows)
    )

    transfer_records = _matching_source_records(
        post_rows,
        TRANSFER_EVENT_RE,
        max_chars=1200,
    )
    transfer_text = (
        "\n".join(f"- {item}" for item in transfer_records)
        if transfer_records
        else "- 原始记录未提供明确的转入或转出病程记录。"
    )
    parts.append("转入/转出/出科相关原始记录：\n" + transfer_text)

    exam_records = _matching_source_records(
        post_rows,
        IMPORTANT_EXAM_RE,
        max_chars=700,
        require_result=True,
    )
    exam_text = (
        "\n".join(f"- {item}" for item in exam_records)
        if exam_records
        else "- 原始记录未提供可确认的CT、超声、心电图、脑电图等检查报告。"
    )
    parts.append(
        "重要影像及功能检查记录（逐项核对，申请/计划不得写成结果）：\n"
        + exam_text
    )
    return "\n\n".join(parts)


def _is_context_length_error(exc):
    text = str(exc).casefold()
    markers = (
        "maximum context length",
        "context_length_exceeded",
        "context length exceeded",
        "reduce the length of the input prompt",
        "input_tokens",
    )
    return any(marker in text for marker in markers)


def call_llm(
    client,
    model,
    messages,
    max_retries=3,
    max_tokens=DEFAULT_MAX_TOKENS,
):
    max_tokens = _positive_int(max_tokens, DEFAULT_MAX_TOKENS, "max_tokens")
    last_error = None
    for attempt in range(1, max_retries + 1):
        try:
            response = client.chat.completions.create(
                model=model,
                messages=messages,
                temperature=0.3,
                max_tokens=max_tokens,
            )
            choices = getattr(response, "choices", None) or []
            if not choices:
                raise ValueError("empty choices in response")
            content = choices[0].message.content or ""
            if not content:
                content = getattr(
                    choices[0].message, "reasoning_content", ""
                ) or ""
            return content
        except Exception as exc:
            last_error = exc
            if _is_context_length_error(exc):
                raise ContextLengthError(
                    "模型上下文长度不足；请降低 max_input_chars 或 "
                    "max_tokens 后重试"
                ) from exc
            status_code = getattr(exc, "status_code", None)
            if (
                isinstance(status_code, int)
                and 400 <= status_code < 500
            ):
                raise
            if attempt < max_retries:
                time.sleep(2 ** attempt)
    raise last_error


def _try_parse_json(text):
    t = re.sub(r"^```(?:json)?\s*", "", text.strip())
    t = re.sub(r"\s*```$", "", t)
    start = t.find("{")
    end = t.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        data = json.loads(t[start:end + 1])
    except (json.JSONDecodeError, ValueError):
        return None
    result = {}
    for label in SECTION5_PARTS:
        v = data.get(label)
        if isinstance(v, str) and v.strip():
            result[label] = v.strip()
    if not result:
        return None
    return result


def _parse_delimited(text):
    result = {}
    marker_re = "|".join(re.escape(p) for p in SECTION5_PARTS)
    pattern = re.compile(
        rf"【({marker_re})】\s*(.*?)(?=【(?:{marker_re})】|$)",
        re.DOTALL,
    )
    for m in pattern.finditer(text):
        label = m.group(1)
        content = m.group(2).strip()
        if content:
            result[label] = content
    if not result:
        return None
    return result


def parse_summary_response(text):
    text = (text or "").strip()
    result = _try_parse_json(text)
    if result is None:
        result = _parse_delimited(text)
    if result is None:
        raise ValueError("response has no parseable summary")
    return result


def validate_summary_parts(parts, require_pre_transfer=False):
    first_part = MERGED_TRANSFER_PART if require_pre_transfer else REASON_ONLY_PART
    required_parts = [first_part, *SECTION5_REQUIRED_PARTS]
    missing = [label for label in required_parts if not parts.get(label, "").strip()]
    if missing:
        raise ValueError("response missing summary parts: " + "、".join(missing))
    unexpected_first = (
        REASON_ONLY_PART if require_pre_transfer else MERGED_TRANSFER_PART
    )
    if parts.get(unexpected_first, "").strip():
        raise ValueError(f"response contains unexpected summary part: {unexpected_first}")
    return parts


def _para_text(element):
    return "".join(node.text or "" for node in element.iter(T_TAG))


def _paragraph_style_id(element):
    p_pr = element.find(PPR_TAG)
    if p_pr is None:
        return ""
    p_style = p_pr.find(PSTYLE_TAG)
    if p_style is None:
        return ""
    return p_style.get(VAL_ATTR, "")


def _is_level1_heading(element):
    if element.tag != P_TAG:
        return False
    style_id = _paragraph_style_id(element).casefold().replace(" ", "")
    return style_id in {"heading1", "1"}


def find_section5_heading(doc):
    body = doc.element.body
    for i, child in enumerate(body):
        if child.tag == P_TAG and _para_text(child).startswith(SECTION5_HEADING):
            return i
    return None


def section5_bounds(doc):
    start = find_section5_heading(doc)
    if start is None:
        return None, None
    body = doc.element.body
    children = list(body)
    end = len(children)
    for index in range(start + 1, len(children)):
        child = children[index]
        if child.tag == SECTPR_TAG:
            end = index
            break
        if _is_level1_heading(child) and _para_text(child).strip():
            end = index
            break
    return start, end


def extract_old_summary(doc):
    start, end = section5_bounds(doc)
    if start is None:
        return ""
    body = doc.element.body
    texts = []
    for child in list(body)[start:end]:
        if child.tag == P_TAG:
            texts.append(_para_text(child))
    return "\n".join(texts)


def _remove_section5(doc):
    start, end = section5_bounds(doc)
    if start is None:
        return None
    body = doc.element.body
    for child in list(body)[start:end]:
        body.remove(child)
    return start


def _default_section5_insert_index(doc):
    body = doc.element.body
    for index, child in enumerate(body):
        if child.tag == SECTPR_TAG:
            return index
    return len(body)


def _split_generated_text(text, chunk=900):
    """Split generated chapter text without re-cleaning away source phrases."""
    text = archive.norm(text)
    if not text:
        return []
    if len(text) <= chunk:
        return [text]
    pieces = []
    start = 0
    while start < len(text):
        end = min(start + chunk, len(text))
        if end < len(text):
            cut = max(
                text.rfind(marker, start, end)
                for marker in ("。", "；", ";", "\n")
            )
            if cut > start + 250:
                end = cut + 1
        piece = text[start:end].strip()
        if piece:
            pieces.append(piece)
        start = end
    return pieces


def write_section5(doc, parts, force_default_position=False):
    insert_at = _remove_section5(doc)
    if insert_at is None or force_default_position:
        insert_at = _default_section5_insert_index(doc)

    new_elements = []
    new_elements.append(archive.add_heading(doc, SECTION5_HEADING, 1)._element)
    for label in SECTION5_PARTS:
        content = parts.get(label)
        if not content:
            continue
        new_elements.append(archive.add_heading(doc, label, 2)._element)
        for piece in _split_generated_text(content, 900):
            new_elements.append(
                archive.add_para(doc, piece, size=9.5, after=4)._element
            )

    body = doc.element.body
    for element in new_elements:
        body.remove(element)
    for offset, element in enumerate(new_elements):
        body.insert(insert_at + offset, element)


def extract_section5_parts(doc):
    start, end = section5_bounds(doc)
    if start is None:
        return {}
    parts = {label: [] for label in ALL_SECTION5_PARTS}
    current = None
    for child in list(doc.element.body)[start + 1:end]:
        if child.tag != P_TAG:
            continue
        text = _para_text(child).strip()
        if text in ALL_SECTION5_PARTS:
            current = text
        elif current and text:
            parts[current].append(text)
    return {
        label: "\n".join(paragraphs).strip()
        for label, paragraphs in parts.items()
        if paragraphs
    }


def _clinical_sentences(text):
    normalized = re.sub(r"\s+", " ", text or "").strip()
    normalized = re.sub(
        r"(?:出院记录|主要治疗|病情进展|病情发展|病情发展趋势|"
        r"转出/目前情况)[:：]\s*",
        "",
        normalized,
    )
    for marker in ("入院后", "入科后", "转入后", "住院期间", "治疗上予"):
        position = normalized.find(marker)
        if position > 8 and normalized[position - 1] not in "。！？；":
            normalized = normalized[:position] + "。" + normalized[position:]
            break
    return [
        sentence.strip()
        for sentence in re.split(r"(?<=[。！？])", normalized)
        if sentence.strip()
    ]


def _ensure_period(text):
    text = (text or "").strip()
    if text and text[-1] not in "。！？；":
        text += "。"
    return text


def _is_treatment_sentence(sentence):
    return bool(
        re.search(
            r"(?:入院|入科|转入)(?:后|当日).*?(?:予|行|接受|使用|启动)|"
            r"住院期间予|治疗上予|主要治疗|予以.*?(?:治疗|支持)|"
            r"(?:当日|次日|随后).*?行.{1,40}(?:术|操作)",
            sentence,
        )
    )


def _is_course_sentence(sentence):
    return bool(
        re.search(
            r"入院以来|住院期间|治疗后|经.{0,30}治疗|病情(?:进展|发展)|"
            r"呼吸支持|循环方面|肾功能方面|感染方面|拔管|脱机|无创|高流量|"
            r"低氧|氧合|逐步|反复|好转|改善|恶化|目前",
            sentence,
        )
    )


def reformat_condition_text(text):
    sentences = _clinical_sentences(text)
    if not sentences:
        return "病情发展趋势：原始摘要未提供可整合的入科后病情趋势。"

    selected = []
    seen = set()
    for sentence in sentences:
        key = archive.canonical_clinical_text(sentence)
        if not key or key in seen:
            continue
        seen.add(key)
        selected.append(sentence)
    return f"病情发展趋势：{_ensure_period(''.join(selected))}"


TREND_GROUP_RULES = (
    ("神经系统", re.compile(r"颅|脑|神志|意识|瞳孔|癫痫|肌力|神经")),
    ("呼吸与气道", re.compile(r"呼吸|肺|气道|气管|氧合|氧分压|pO2|血氧|胸腔|痰|脱机|拔管", re.I)),
    ("循环系统", re.compile(r"心|循环|血压|灌注|乳酸|主动脉|瓣膜|冠脉|休克")),
    ("肾功能与液体管理", re.compile(r"肾|尿|肌酐|电解质|钾|钠|液体|平衡|透析|CRRT")),
    ("胃肠与营养", re.compile(r"腹|胃|肠|营养|鼻饲|大便|胰|腹腔|进食")),
    ("血液、凝血及血栓", re.compile(r"贫血|血红蛋白|血小板|凝血|D-二聚体|血栓|VTE|抗凝")),
    ("肝功能与代谢", re.compile(r"肝|胆|转氨酶|胆红素|血氨|甲状腺|代谢")),
    ("感染", re.compile(r"感染|发热|体温|白细胞|中性粒|CRP|PCT|培养|抗菌|抗生素")),
)
TREND_CHANGE_RE = re.compile(
    r"好转|改善|下降|升高|增高|减少|增加|纠正|稳定|波动|反复|加重|恶化|"
    r"拔管|脱机|气管切开|手术|抢救|转出|停用|更换|调整|恢复|新发"
)


def _trend_group(text):
    for label, pattern in TREND_GROUP_RULES:
        if pattern.search(text):
            return label
    return "其他主要问题"


def _split_problem_items(text):
    parts = re.split(r"；(?=[^；：:]{1,48}[：:])", text or "")
    return [part.strip(" ；;") for part in parts if part.strip(" ；;")]


def _select_trend_points(items, max_points=3):
    by_date = {}
    for date_label, value in items:
        value = archive.truncate_clinical_text(value, 150)
        value = re.sub(r"[，,；;]+$", "", value).replace("，。", "。").strip()
        canonical = archive.canonical_clinical_text(value)
        if not value or not canonical:
            continue
        values = by_date.setdefault(date_label, [])
        if all(archive.canonical_clinical_text(item) != canonical for item in values):
            values.append(value)
    dated = [
        (date_label, archive.truncate_clinical_text("；".join(values), 180))
        for date_label, values in sorted(by_date.items())
    ]
    if len(dated) <= max_points:
        return dated

    selected = {0, len(dated) - 1}
    change_indexes = [
        index for index, (_, value) in enumerate(dated)
        if TREND_CHANGE_RE.search(value)
    ]
    for index in change_indexes:
        if len(selected) >= max_points:
            break
        selected.add(index)
    if len(selected) < max_points:
        slots = max_points - len(selected)
        step = (len(dated) - 1) / (slots + 1)
        for slot in range(1, slots + 1):
            selected.add(round(step * slot))
    return [dated[index] for index in sorted(selected)[:max_points]]


def _latest_day_phrase(post_rows, daily_count):
    patterns = (
        (r"患者入科D?(\d+)天", "入科D{}"),
        (r"患者入科第(\d+)天", "入科D{}"),
        (r"患者入院D?(\d+)天", "住院D{}"),
        (r"患者入院第(\d+)天", "住院D{}"),
    )
    for row in reversed(sorted(post_rows, key=lambda item: item.get("date", ""))):
        text = archive.norm(row.get("inspection_visit", ""))
        for pattern, template in patterns:
            match = re.search(pattern, text)
            if match:
                return template.format(match.group(1))
    return f"已建档{daily_count}个住院日"


def _latest_condition_level(post_rows):
    for row in reversed(sorted(post_rows, key=lambda item: item.get("date", ""))):
        text = archive.norm(row.get("inspection_visit", ""))
        matches = list(re.finditer(r"病情(?:总体)?(危重|好转|稳定|平稳|恶化)", text))
        if matches:
            return matches[-1].group(1)
    return "以原始记录为准"


def build_progress_style_condition(post_rows, pre_rows, patient_id, fallback_text=""):
    raw_post_rows = sorted(post_rows, key=lambda item: item.get("date", ""))
    dates = sorted({row.get("date", "")[:10] for row in raw_post_rows if row.get("date")})
    if not dates:
        return "病情发展趋势：原始每日建档未提供可按住院日整合的记录。"

    digest = archive.build_daily_text_summary(patient_id, pre_rows, raw_post_rows)
    date_matches = list(re.finditer(r"(?m)^【(\d{4}-\d{2}-\d{2})】\s*$", digest))
    grouped = {}

    def add(group, date_label, value, source="narrative"):
        value = archive.truncate_clinical_text(value, 280)
        value = (
            value.replace("出院记录：", "出科情况：")
            .replace("主要治疗：", "治疗措施：")
            .replace("病情进展：", "病情变化：")
            .replace("病情发展：", "病情变化：")
        )
        value = re.sub(
            r"^[A-Z](?=头部|神经|循环|呼吸|腹部|肾|营养|感染)",
            "",
            value,
        )
        value = re.sub(r"[，,]+(?=[。；;])", "", value).strip(" ，,；;")
        if value:
            grouped.setdefault(group, {}).setdefault(source, []).append((date_label, value))

    for index, match in enumerate(date_matches):
        date_label = match.group(1)
        end = date_matches[index + 1].start() if index + 1 < len(date_matches) else len(digest)
        chunk = digest[match.end():end]
        has_round = "查房(" in chunk and "：问题：" in chunk
        for line in (line.strip() for line in chunk.splitlines() if line.strip()):
            if line.startswith("查房(") and "：问题：" in line:
                problem_text = line.split("：问题：", 1)[1]
                plan_text = ""
                if "；计划：" in problem_text:
                    problem_text, plan_text = problem_text.split("；计划：", 1)
                for item in _split_problem_items(problem_text):
                    title = re.split(r"[：:]", item, maxsplit=1)[0]
                    group = _trend_group(title)
                    if group == "其他主要问题":
                        group = _trend_group(item)
                    add(group, date_label, item, "narrative")
                if plan_text:
                    add("综合治疗与计划", date_label, plan_text, "narrative")
            elif not has_round and line.startswith("病程："):
                add(
                    _trend_group(line),
                    date_label,
                    line.removeprefix("病程："),
                    "narrative",
                )
            elif line.startswith("检验异常："):
                value = line.removeprefix("检验异常：")
                for item in _split_problem_items(value):
                    add(_trend_group(item), date_label, item, "objective")
            elif not has_round and line.startswith("-"):
                add("综合治疗与计划", date_label, line.lstrip("- "), "narrative")

    if not grouped:
        return reformat_condition_text(fallback_text)

    preferred_order = [label for label, _ in TREND_GROUP_RULES] + [
        "其他主要问题",
        "综合治疗与计划",
    ]
    ordered_groups = [label for label in preferred_order if grouped.get(label)]
    for label in grouped:
        if label not in ordered_groups:
            ordered_groups.append(label)

    opening = (
        f"病情发展趋势：患者{_latest_day_phrase(raw_post_rows, len(dates))}，"
        f"截至{dates[-1]}病情{_latest_condition_level(raw_post_rows)}。"
        f"以下综合{len(dates)}个住院日的每日档案，按主要问题列示阶段性变化节点："
    )
    paragraphs = [opening]
    for index, label in enumerate(ordered_groups[:8], 1):
        sources = grouped[label]
        items = sources.get("narrative") or sources.get("objective", [])
        points = _select_trend_points(items)
        detail = "；".join(f"{date_label}：{value}" for date_label, value in points)
        paragraphs.append(f"{index}、{label}：{_ensure_period(detail)}")
    return "\n".join(paragraphs)


def _admission_reason_from_summary(condition_text):
    for sentence in _clinical_sentences(condition_text):
        if "因" in sentence and re.search(r"入院|收入|入住|转入|ICU|重症", sentence):
            return _ensure_period(sentence)
    return ""


def _incoming_reason_from_post_rows(post_rows):
    """Infer the ICU admission reason from the earliest daily problem list."""
    if not post_rows:
        return ""
    raw_rows = sorted(post_rows, key=lambda row: row.get("date", ""))
    daily_rows = archive.merge_post_rows_by_date(raw_rows)
    if not daily_rows:
        return ""
    first_row = daily_rows[0]
    first_date = first_row.get("date", "")[:10]
    operation_by_date = archive.index_operation_records_by_calendar_date(raw_rows)
    rounds = archive.build_daily_rounds_summary(
        first_row.get("inspection_visit", ""),
        operation_by_date.get(first_date, ""),
        first_date,
    )
    problems = []
    for event in rounds:
        for item in _split_problem_items(event.get("problems", "")):
            value = archive.truncate_clinical_text(item, 90).rstrip("。；; ")
            if value and value not in problems:
                problems.append(value)
            if len(problems) >= 3:
                break
        if len(problems) >= 3:
            break
    if not problems:
        return ""
    return _ensure_period(f"因首日记录所列{'、'.join(problems)}等主要问题收入ICU监护治疗")


def _boundary_respiratory_source(post_rows, outgoing=False):
    if not post_rows:
        return ""
    rows = sorted(post_rows, key=lambda row: row.get("date", ""))
    selected_rows = rows[-2:] if outgoing else rows[:1]
    fields = ("inspection_visit", "operation_record")
    if not outgoing:
        fields = ("chief_complaint", "history_illness") + fields
    return "\n".join(
        str(row.get(field, "") or "")
        for row in selected_rows
        for field in fields
    )


def _looks_outgoing_transfer(value):
    return bool(
        re.search(
            r"转出|出科|出院|转院|死亡|下级医院|康复科|普通病房|"
            r"病情(?:好转|稳定).{0,30}(?:转|出)",
            value or "",
        )
    )


def _respiratory_status(text, outgoing=False):
    sentences = []
    for sentence in _clinical_sentences(text):
        clauses = [
            clause.strip()
            for clause in re.split(r"[；;\n]+", sentence)
            if clause.strip()
        ]
        sentences.extend(clauses or [sentence])
    if outgoing:
        pattern = re.compile(
            r"拔管|脱机|无创|高流量|鼻导管|面罩|氧疗|低氧|氧合|"
            r"血氧|自主呼吸|呼吸(?:平稳|改善|好转)"
        )
    else:
        pattern = re.compile(
            r"气管插管|机械通气|呼吸机|无创|高流量|低氧|氧合|"
            r"血氧|呼吸困难|呼吸衰竭|气道"
        )
    selected = []
    seen = set()
    iterable = reversed(sentences) if outgoing else sentences
    for sentence in iterable:
        if not pattern.search(sentence):
            continue
        sentence = archive.truncate_clinical_text(sentence, 150)
        key = archive.canonical_clinical_text(sentence)
        if not key or key in seen:
            continue
        seen.add(key)
        selected.append(sentence)
        if len(selected) >= 2:
            break
    if outgoing:
        selected.reverse()
    return _ensure_period(_compact_source_value("；".join(selected), 240)) if selected else ""


def reformat_transfer_reason(reason_text, condition_text, master, post_rows=None):
    sentences = _clinical_sentences(reason_text)
    incoming = [
        sentence
        for sentence in sentences
        if re.search(r"转入|收入|入住|ICU|重症监护|密切监护", sentence)
        and not any(label in sentence for label in TRANSFER_REASON_LABELS)
        and not _looks_outgoing_transfer(sentence)
    ]
    outgoing = [
        sentence
        for sentence in sentences
        if re.search(r"转出|出科|出院|转院|死亡|下级医院|病情(?:好转|稳定)", sentence)
        and not any(label in sentence for label in TRANSFER_REASON_LABELS)
    ]

    incoming_text = _ensure_period("".join(incoming))
    if not incoming_text:
        incoming_text = _admission_reason_from_summary(condition_text)
    if not incoming_text:
        incoming_text = _incoming_reason_from_post_rows(post_rows or [])
    if not incoming_text:
        incoming_text = "原始摘要未明确记载转入ICU的具体原因。"

    incoming_respiratory = _respiratory_status(
        _boundary_respiratory_source(post_rows or [], outgoing=False),
        outgoing=False,
    )
    if not incoming_respiratory:
        incoming_respiratory = "原始记录未明确记载转入时的气道、呼吸支持或氧合情况。"

    outgoing_text = _ensure_period("".join(outgoing))
    if not outgoing_text:
        discharge_time = master.get("出科时间", "")
        discharge_type = master.get("出科类型", "")
        if discharge_time or discharge_type:
            detail = "，".join(
                part for part in (
                    f"出科时间为{discharge_time}" if discharge_time else "",
                    f"出科类型为{discharge_type}" if discharge_type else "",
                )
                if part
            )
            outgoing_text = f"出科记录显示{detail}，具体转出原因原始摘要未明确。"
        else:
            outgoing_text = "原始记录未提供明确的转出、出院或其他出科原因。"

    outgoing_respiratory_source = "\n".join(
        part for part in (
            _boundary_respiratory_source(post_rows or [], outgoing=True),
            condition_text or "",
        )
        if part
    )
    outgoing_respiratory = _respiratory_status(outgoing_respiratory_source, outgoing=True)
    if not outgoing_respiratory:
        outgoing_respiratory = "原始记录未明确记载转出时的呼吸支持方式或氧合变化。"

    return (
        f"转入ICU原因：{incoming_text}\n"
        f"转入时呼吸情况：{incoming_respiratory}\n"
        f"转出/出科原因：{outgoing_text}\n"
        f"转出时呼吸情况：{outgoing_respiratory}"
    )


TRANSFER_REASON_LABELS = (
    "转入ICU原因：",
    "转入时呼吸情况：",
    "转出/出科原因：",
    "转出时呼吸情况：",
)


def _parse_labeled_values(text, labels):
    values = {}
    for index, label in enumerate(labels):
        start = text.find(label)
        if start < 0:
            continue
        value_start = start + len(label)
        ends = [
            text.find(other, value_start)
            for other in labels[index + 1:]
            if text.find(other, value_start) >= 0
        ]
        value_end = min(ends) if ends else len(text)
        value = text[value_start:value_end].strip()
        if value:
            values[label] = value
    return values


def _transfer_reason_values(reason_text, condition_text, master, post_rows):
    existing = _parse_labeled_values(reason_text or "", TRANSFER_REASON_LABELS)
    generated_text = reformat_transfer_reason(
        reason_text,
        condition_text,
        master,
        post_rows,
    )
    generated = _parse_labeled_values(generated_text, TRANSFER_REASON_LABELS)
    result = {}
    for label in TRANSFER_REASON_LABELS:
        value = existing.get(label, "").strip()
        if any(other in value for other in TRANSFER_REASON_LABELS):
            value = ""
        if label == "转入ICU原因：" and _looks_outgoing_transfer(value):
            value = ""
        if label == "转入时呼吸情况：" and (
            len(value) > 500
            or _looks_outgoing_transfer(value)
            or re.search(r"住院期间|治疗后|先后出现|病情发展趋势", value)
        ):
            value = ""
        if value:
            value = _compact_source_value(value, 360)
        result[label] = value or generated.get(label, "")
    return result


def build_merged_transfer_text(pre_transfer_text, reason_values):
    pre_transfer_text = (pre_transfer_text or "").strip()
    if pre_transfer_text:
        pre_transfer_text = pre_transfer_text.replace("转入前记录：", "转入前经过：", 1)
        pre_transfer_text = pre_transfer_text.replace("\n转入前主要诊疗：", " ")
    else:
        pre_transfer_text = "转入前经过：原始记录未提供可确认的转入前病情及其他科室诊疗经过。"
    return (
        f"{pre_transfer_text}\n"
        f"转入ICU原因：{reason_values['转入ICU原因：']}\n"
        f"转入时呼吸情况：{reason_values['转入时呼吸情况：']}"
    )


def build_reason_only_text(reason_values):
    return (
        f"转入ICU原因：{reason_values['转入ICU原因：']}\n"
        f"转入时呼吸情况：{reason_values['转入时呼吸情况：']}"
    )


def append_current_status(trend_text, reason_values):
    outgoing_reason = reason_values["转出/出科原因："].rstrip("。；; ")
    outgoing_respiratory = reason_values["转出时呼吸情况："].rstrip("。；; ")
    return (
        f"{trend_text}\n"
        f"转出/目前情况：{outgoing_reason}。呼吸方面，{outgoing_respiratory}。"
    )


def _clean_existing_exam_summary(text):
    sentences = _clinical_sentences(text)
    retained = [
        sentence
        for sentence in sentences
        if not sentence.startswith(("建议核实", "建议补充", "请补充"))
    ]
    return _ensure_period("".join(retained))


def reformat_exam_text(existing_text, post_rows):
    vitals_text = build_boundary_vitals(post_rows)
    nearest_transfer_exam = build_nearest_transfer_out_exam(post_rows)

    exam_records = _matching_source_records(
        post_rows,
        IMPORTANT_EXAM_RE,
        max_chars=700,
        require_result=True,
    )
    if exam_records:
        if len(exam_records) > 12:
            selected_indexes = {0, len(exam_records) - 1}
            step = (len(exam_records) - 1) / 11
            selected_indexes.update(round(step * index) for index in range(1, 11))
            exam_records = [exam_records[index] for index in sorted(selected_indexes)]
        exam_records = [
            archive.truncate_clinical_text(item, 320)
            for item in exam_records
        ]
        exam_text = "；".join(item.rstrip("。；; ") for item in exam_records) + "。"
    else:
        exam_text = "原始记录未提供可确认的CT、超声、心电图、脑电图等检查报告。"

    return (
        f"{vitals_text}\n"
        "转入/转出时问诊、查体及关键检验摘要："
        f"转出时最近记录：{nearest_transfer_exam}\n"
        f"重要检查结果：{exam_text}"
    )


def build_local_reformatted_parts(existing_parts, pre_rows, post_rows, patient_id):
    raw_post_rows = sorted(post_rows, key=lambda row: row.get("date", ""))
    master = archive.extract_patient_master(raw_post_rows, pre_rows, patient_id)
    condition_text = existing_parts.get("转入后病情", "")
    pre_transfer_text = (
        build_pre_transfer_summary(pre_rows)
        or existing_parts.get(LEGACY_PRE_TRANSFER_PART, "")
    )
    reason_text = (
        existing_parts.get(LEGACY_REASON_PART, "")
        or existing_parts.get(MERGED_TRANSFER_PART, "")
    )
    reason_values = _transfer_reason_values(
        reason_text,
        condition_text,
        master,
        raw_post_rows,
    )
    first_label = MERGED_TRANSFER_PART if pre_transfer_text else REASON_ONLY_PART
    first_text = (
        build_merged_transfer_text(pre_transfer_text, reason_values)
        if pre_transfer_text
        else build_reason_only_text(reason_values)
    )
    return {
        first_label: first_text,
        POST_TRANSFER_PART: append_current_status(
            reformat_condition_text(condition_text),
            reason_values,
        ),
        EXAM_PART: reformat_exam_text(
            existing_parts.get("转入科室的问诊、体检及重要检查结果", ""),
            raw_post_rows,
        ),
    }


def build_progress_style_parts(existing_parts, pre_rows, post_rows, patient_id):
    raw_post_rows = sorted(post_rows, key=lambda row: row.get("date", ""))
    master = archive.extract_patient_master(raw_post_rows, pre_rows, patient_id)
    condition_text = existing_parts.get(POST_TRANSFER_PART, "")
    pre_transfer_text = build_pre_transfer_summary(pre_rows)
    reason_text = (
        existing_parts.get(REASON_ONLY_PART, "")
        or existing_parts.get(MERGED_TRANSFER_PART, "")
    )
    reason_values = _transfer_reason_values(
        reason_text,
        condition_text,
        master,
        raw_post_rows,
    )
    first_label = MERGED_TRANSFER_PART if pre_transfer_text else REASON_ONLY_PART
    first_text = (
        build_merged_transfer_text(pre_transfer_text, reason_values)
        if pre_transfer_text
        else build_reason_only_text(reason_values)
    )
    trend_text = build_progress_style_condition(
        raw_post_rows,
        pre_rows,
        patient_id,
        fallback_text=condition_text,
    )
    return {
        first_label: first_text,
        POST_TRANSFER_PART: append_current_status(trend_text, reason_values),
        EXAM_PART: reformat_exam_text(
            existing_parts.get(EXAM_PART, ""),
            raw_post_rows,
        ),
    }


def _is_local_reformatted(existing_parts, pre_rows=None):
    exam_text = existing_parts.get(
        "转入科室的问诊、体检及重要检查结果", ""
    )
    expects_pre_transfer = bool(build_pre_transfer_context(pre_rows or []))
    first_label = MERGED_TRANSFER_PART if expects_pre_transfer else REASON_ONLY_PART
    first_text = existing_parts.get(first_label, "")
    condition_text = existing_parts.get(POST_TRANSFER_PART, "")
    return (
        (not expects_pre_transfer or first_text.startswith("转入前经过："))
        and "转入ICU原因：" in first_text
        and "转入时呼吸情况：" in first_text
        and not existing_parts.get(
            REASON_ONLY_PART if expects_pre_transfer else MERGED_TRANSFER_PART,
            "",
        )
        and condition_text.startswith(TREND_LABEL)
        and CURRENT_STATUS_LABEL in condition_text
        and "出院记录：" not in condition_text
        and "主要治疗：" not in condition_text
        and "病情进展：" not in condition_text
        and exam_text.startswith("护理单")
        and "转入/转出时问诊、查体及关键检验摘要：" in exam_text
        and "转出时最近记录：" in exam_text
        and "重要检查结果：" in exam_text
    )


def _refresh_local_vitals(existing_parts, post_rows):
    exam_label = "转入科室的问诊、体检及重要检查结果"
    exam_text = existing_parts.get(exam_label, "")
    marker = "转入/转出时问诊、查体及关键检验摘要："
    marker_index = exam_text.find(marker)
    if marker_index < 0:
        return existing_parts
    refreshed = dict(existing_parts)
    refreshed[exam_label] = (
        build_boundary_vitals(post_rows)
        + "\n"
        + exam_text[marker_index:]
    )
    return refreshed


def process_patient_local(task):
    patient_id, output_dir, pre_rows, post_rows, refresh_vitals = task
    output_dir = Path(output_dir)
    existing = sorted(output_dir.glob(f"{patient_id}_*.docx"))
    if not existing:
        return patient_id, "no_docx"
    docx_path = existing[0]
    temp_path = docx_path.with_name(f".{docx_path.stem}.summary-rewrite.tmp.docx")
    try:
        doc = Document(str(docx_path))
        existing_parts = extract_section5_parts(doc)
        if _is_local_reformatted(existing_parts, pre_rows):
            if not refresh_vitals:
                return patient_id, "already_reformatted"
            parts = _refresh_local_vitals(existing_parts, post_rows)
            status = "refreshed_vitals"
        else:
            parts = build_local_reformatted_parts(
                existing_parts,
                pre_rows,
                post_rows,
                patient_id,
            )
            status = "reformatted"
        write_section5(doc, parts)
        doc.save(str(temp_path))
        temp_path.replace(docx_path)
        return patient_id, status
    except Exception as exc:
        if temp_path.exists():
            temp_path.unlink()
        return patient_id, f"failed: {exc}"


def process_patient_local_progress(task):
    patient_id, output_dir, pre_rows, post_rows = task
    output_dir = Path(output_dir)
    existing = sorted(output_dir.glob(f"{patient_id}_*.docx"))
    if not existing:
        return patient_id, "no_docx"
    docx_path = existing[0]
    temp_path = docx_path.with_name(f".{docx_path.stem}.progress-style.tmp.docx")
    try:
        doc = Document(str(docx_path))
        existing_parts = extract_section5_parts(doc)
        parts = build_progress_style_parts(
            existing_parts,
            pre_rows,
            post_rows,
            patient_id,
        )
        write_section5(doc, parts)
        doc.save(str(temp_path))
        temp_path.replace(docx_path)
        return patient_id, "summarized"
    except Exception as exc:
        if temp_path.exists():
            temp_path.unlink()
        return patient_id, f"failed: {exc}"


def process_patient(task):
    client, patient_id, output_dir, config, pre_rows, post_rows, overwrite = task
    output_dir = Path(output_dir)
    existing = sorted(output_dir.glob(f"{patient_id}_*.docx"))
    if not existing:
        return patient_id, "no_docx"
    docx_path = str(existing[0])
    try:
        doc = Document(docx_path)
        if not overwrite and find_section5_heading(doc) is not None:
            return patient_id, "skipped_existing"

        daily_text = archive.build_daily_text_summary(patient_id, pre_rows, post_rows)
        daily_text = truncate_daily_text(
            daily_text,
            config.get("max_input_chars", MAX_INPUT_CHARS),
        )
        old_summary = extract_old_summary(doc)

        required_context = build_required_context(post_rows)
        pre_transfer_context = build_pre_transfer_context(pre_rows)
        messages = build_messages(
            old_summary,
            daily_text,
            required_context,
            pre_transfer_context,
        )
        raw = call_llm(
            client,
            config["model"],
            messages,
            max_tokens=config.get("max_tokens", DEFAULT_MAX_TOKENS),
        )
        try:
            parts = validate_summary_parts(
                parse_summary_response(raw),
                require_pre_transfer=bool(pre_transfer_context),
            )
        except ValueError:
            first_title = (
                MERGED_TRANSFER_PART if pre_transfer_context else REASON_ONLY_PART
            )
            required_titles = [first_title, *SECTION5_REQUIRED_PARTS]
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "你上次的输出无法解析或缺少必需部分。请严格按"
                        + "".join(f"【{label}】" for label in required_titles)
                        + f"共{len(required_titles)}段格式重新输出，各段均不可缺少；"
                        "不要用JSON，不要添加多余说明。"
                    ),
                }
            )
            raw = call_llm(
                client,
                config["model"],
                messages,
                max_tokens=config.get("max_tokens", DEFAULT_MAX_TOKENS),
            )
            parts = validate_summary_parts(
                parse_summary_response(raw),
                require_pre_transfer=bool(pre_transfer_context),
            )

        if pre_transfer_context:
            parts.pop(REASON_ONLY_PART, None)
        else:
            parts.pop(MERGED_TRANSFER_PART, None)

        write_section5(doc, parts)
        doc.save(docx_path)
        return patient_id, "summarized"
    except Exception as exc:
        return patient_id, f"failed: {exc}"


def main():
    parser = argparse.ArgumentParser(
        description="Generate disease summary (LLM) for patient archives."
    )
    parser.add_argument("output_dir")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--patient-id", default=None)
    parser.add_argument("--max-tokens", type=int, default=None)
    parser.add_argument("--max-input-chars", type=int, default=None)
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--api-key", default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument(
        "--local-reformat",
        action="store_true",
        help="Reformat existing section 5 locally without calling an LLM.",
    )
    parser.add_argument(
        "--refresh-vitals",
        action="store_true",
        help="Refresh the first/last nursing vital signs in locally formatted summaries.",
    )
    args = parser.parse_args()

    config = None
    if not args.local_reformat:
        config = load_config()
        if args.base_url:
            config["base_url"] = args.base_url
        if args.api_key:
            config["api_key"] = args.api_key
        if args.model:
            config["model"] = args.model
        if args.max_tokens is not None:
            config["max_tokens"] = _positive_int(
                args.max_tokens, DEFAULT_MAX_TOKENS, "max_tokens"
            )
        if args.max_input_chars is not None:
            config["max_input_chars"] = _positive_int(
                args.max_input_chars, MAX_INPUT_CHARS, "max_input_chars"
            )
    output_dir = Path(args.output_dir)

    pre_map = archive.load_all_rows(archive.PRE_FILE)
    post_map = archive.load_all_rows(archive.POST_FILE)

    index_path = output_dir / "patient_archive_index.csv"
    if index_path.exists():
        with index_path.open("r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        patient_ids = [
            r["patient_id"] for r in rows
            if r.get("status") in ("created", "skipped_existing")
        ]
    else:
        patient_ids = sorted(set(post_map) | set(pre_map))

    if args.patient_id:
        patient_ids = [args.patient_id]

    workers = max(1, int(args.workers or 1))
    if args.local_reformat:
        tasks = [
            (
                pid,
                str(output_dir),
                pre_map.get(pid, []),
                post_map.get(pid, []),
                args.refresh_vitals,
            )
            for pid in patient_ids
        ]
        reformatted = 0
        refreshed = 0
        skipped = 0
        failed = 0
        result_rows = []
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {
                executor.submit(process_patient_local, task): task[0]
                for task in tasks
            }
            for future in as_completed(futures):
                pid = futures[future]
                _, status = future.result()
                result_rows.append({"patient_id": pid, "status": status})
                if status == "reformatted":
                    reformatted += 1
                elif status == "refreshed_vitals":
                    refreshed += 1
                elif status == "already_reformatted":
                    skipped += 1
                else:
                    failed += 1
                    print(f"  failed: {pid} {status}")
                total = reformatted + refreshed + skipped + failed
                if total % 50 == 0 or total == len(tasks):
                    print(
                        f"progress {total}/{len(tasks)} reformatted={reformatted} "
                        f"refreshed={refreshed} skipped={skipped} failed={failed}",
                        flush=True,
                    )

        report_path = output_dir / "disease_summary_reformat_report.json"
        report_path.write_text(
            json.dumps(
                {
                    "total": len(tasks),
                    "reformatted": reformatted,
                    "refreshed": refreshed,
                    "skipped": skipped,
                    "failed": failed,
                    "results": sorted(result_rows, key=lambda row: row["patient_id"]),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        print(
            f"\nDone. reformatted={reformatted} refreshed={refreshed} "
            f"skipped={skipped} failed={failed} "
            f"report={report_path}"
        )
        return

    if OpenAI is None:
        raise SystemExit("运行大模型摘要需要安装 openai SDK")
    client = OpenAI(base_url=config["base_url"], api_key=config["api_key"])

    tasks = [
        (
            client,
            pid,
            str(output_dir),
            config,
            pre_map.get(pid, []),
            post_map.get(pid, []),
            args.overwrite,
        )
        for pid in patient_ids
    ]

    summarized = 0
    skipped = 0
    failed = 0

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(process_patient, task): task[1] for task in tasks}
        for future in as_completed(futures):
            pid = futures[future]
            _, status = future.result()
            if status == "summarized":
                summarized += 1
            elif status == "skipped_existing":
                skipped += 1
            else:
                failed += 1
                print(f"  failed: {pid} {status}")
            total = summarized + skipped + failed
            if total % 50 == 0 or total == len(tasks):
                print(
                    f"progress {total}/{len(tasks)} summarized={summarized} "
                    f"skipped={skipped} failed={failed}",
                    flush=True,
                )

    print(f"\nDone. summarized={summarized} skipped={skipped} failed={failed}")


if __name__ == "__main__":
    main()

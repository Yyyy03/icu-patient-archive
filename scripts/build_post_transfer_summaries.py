import argparse
import csv
import json
import os
import re
import shutil
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from pathlib import Path

from docx import Document
try:
    from openai import OpenAI
except ModuleNotFoundError:  # Local deterministic runs do not require the SDK.
    OpenAI = None

import build_patient_archive as archive
import build_disease_summaries as summ
import tidy_patient_archives as tidy

CONFIG_PATH = Path.cwd() / "config.json"

POST_TRANSFER_LABEL = "转入后病情"
TREND_LABEL = "病情发展趋势："
EXAM_LABEL = "重要检查结果："
DEFAULT_MODEL = "DeepSeek-V4.1-Flash"
DEFAULT_MAX_TOKENS = 65536
DEFAULT_MAX_INPUT_CHARS = 40000

DATE_LINE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[：:]")
DATE_OR_RANGE_LINE_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}(?:至\d{4}-\d{2}-\d{2})?[：:]"
)
EXAM_LINE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
NO_EXAM_TEXT = "原始每日建档未提供可确认的重要检查结果。"
DAILY_BLOCK_RE = re.compile(r"(?m)^【(\d{4}-\d{2}-\d{2})】\s*$")
DAILY_HEADING_RE = re.compile(
    r"^3\.\d+\s+(\d{4}-\d{2}-\d{2})\s+每日档案$"
)
KEY_LAB_RE = re.compile(
    r"危急|血气|乳酸|Lac|降钙素原|PCT|C反应蛋白|CRP|肌钙蛋白|"
    r"D-二聚体|脑钠肽|BNP|血培养|痰培养|引流液培养|纤维蛋白原|"
    r"血红蛋白|白细胞|肌酐|钾离子|钠离子",
    re.I,
)
MAJOR_CHANGE_RE = re.compile(
    r"转入|转出|出科|出院|死亡|抢救|恶化|加重|好转|改善|纠正|"
    r"气管插管|气管切开|拔管|脱机|机械通气|高流量|无创通气|"
    r"休克|CRRT|手术|纤支镜|出血|危急",
    re.I,
)
RESPIRATORY_EVENT_RE = re.compile(
    r"气管插管|气管切开|拔管|脱机|机械通气|有创通气|无创通气|"
    r"高流量|氧合下降|低氧|呼吸衰竭|ARDS",
    re.I,
)
STRICT_IMPORTANT_LAB_RE = re.compile(
    r"危急|血气|乳酸|Lac|降钙素原|PCT|C反应蛋白|CRP|肌钙蛋白|"
    r"D-二聚体|脑钠肽|BNP|血培养|痰培养|引流液培养|纤维蛋白原",
    re.I,
)

DAILY_PROMPT = (
    "你是重症医学科病案质控助手。根据患者转入ICU后的每日档案摘要，"
    "为档案「转入后病情」一节生成逐日要点。\n"
    "要求：\n"
    "1. 每个有记录的日期输出一行，格式为“YYYY-MM-DD：要点。”；"
    "每天只写一句完整、通顺的话，句内不同事实用逗号或分号连接，概括当天的"
    "病情状态变化、关键生命体征或检验异常、治疗调整、新发生的事件或操作；"
    "正文以60-180字为宜，最多220字。\n"
    "2. 不得合并日期、不得遗漏日期；即使连续多日病情相似，也要按每个有记录的日期分别输出。\n"
    "3. 只使用所给记录中的事实，不得编造或补写未记录的内容；"
    "若记录中没有“转出/出科/死亡”信息，绝不要虚构转归。\n"
    "4. 最后一天若记录中确有转出/出科/死亡信息（出科时间、转出原因、转出时状态等），"
    "写入当天条目末尾。\n"
    "5. 不要输出“重点问题：”“主要问题：”或诊断清单式前缀；不要写医生姓名、"
    "职称、查房记录标题、记录日期等文书元数据。若某日没有查房记录但有监测、"
    "病程或检验资料，应直接概括现有临床事实，不要写“未见医生查房记录”或"
    "“当日无有效病程记录”。\n"
    "6. 禁止使用省略号或输出半句话；数值、单位、时间范围和箭头变化必须完整。"
    "每行只在末尾使用一个句号，不要出现重复句号。\n"
    "7. 不要前言、不要解释，直接逐行输出上述日期条目。"
)

TREND_PROMPT = (
    "你是重症医学科病案质控助手。根据以下患者「转入后病情」的逐日要点，"
    "写一段「病情发展趋势：」总结。\n"
    "要求：\n"
    "1. 用一段话概括全程病情发展趋势：各主要问题/系统如何演变（好转/稳定/恶化）、"
    "关键转折点与代表性数据。\n"
    "2. 若要点中有出科/死亡等转归信息，必须如实交代；若没有，绝不虚构。\n"
    "3. 只用所给要点中的事实，不得新增内容；约200-450字。不要逐字复制或"
    "截断每日条目，不要罗列“重点问题”，应把连续变化和关键转折组织成通顺叙述。\n"
    "4. 删除医生姓名、职称、查房记录标题等文书元数据；禁止省略号、半句话和"
    "重复标点。\n"
    "5. 整段以“病情发展趋势：”开头，直接输出该段，不要其他任何内容。"
)

REPAIR_PROMPT = (
    "你是重症医学科病案质控助手。请根据患者转入ICU后的逐日原始摘要，重写"
    "档案第五章的“转入后病情”。\n"
    "输出规范：\n"
    "1. 每个输入日期必须且只能输出一行，严格使用“YYYY-MM-DD：内容。”；"
    "不得遗漏、重复、合并或新增日期。\n"
    "2. 每日只写一句完整、自然的临床总结，内部用逗号或分号连接。优先保留"
    "当日病情变化、意识/呼吸/循环状态、关键操作或治疗调整、引流量、抢救事件、"
    "明确转归及最有意义的1-2项关键客观数据。不要堆砌常规化验；每行正文以"
    "60-180字为宜，最多220字，只选最能反映当天病情的2-4项事实。\n"
    "3. 不得输出“重点问题：”“主要问题：”“目前主要问题”等诊断清单式前缀；"
    "不得写医生姓名、医生职称、查房记录标题、记录日期、住院日标题等文书元数据。"
    "诊断只有在理解当天变化确有必要时才自然融入句子。\n"
    "4. 如果某日没有医生查房记录但有其他资料，直接总结其他临床事实，不要写"
    "“未见医生查房记录”或“当日无有效病程记录”；确无可归纳的临床事实时写"
    "“当日记录未提供可归纳的病情变化”。不要复述普通诊疗计划，除非输入明确"
    "记录当天已经实施了重大治疗或操作。\n"
    "5. 只使用输入中明确存在的事实，不得推测疗效、诊断、转归或因果；明确区分"
    "计划与已实施。死亡风险、可能死亡、告知死亡风险绝不等于已经死亡；只有死亡记录、"
    "死亡时间、宣布或确认临床死亡等明确证据才能写死亡。保留关键数值时必须完整保留"
    "时间、数值和单位，不得截断箭头变化。\n"
    "6. 禁止使用省略号、括号未闭合、半句话、重复句号或“；。”等错误标点；"
    "每个每日条目只在末尾保留一个句号。\n"
    "7. 所有每日条目之后，最后一行写“病情发展趋势：……”。趋势应综合连续变化、"
    "关键转折和末次状态，不能机械拼接或截断每日句；不得新增输入外事实。\n"
    "8. 不要标题、前言、编号、解释或Markdown，只输出逐日条目和最后一行趋势。"
)

SUMMARY_METADATA_RE = re.compile(
    r"重点问题[：:]|(?:目前)?主要问题(?:及处理)?[：:]|具体如下[：:]|"
    r"(?:主治|副主任|主任|住院|值班)医师查房记录|"
    r"[\u4e00-\u9fff]{2,4}(?:主治|副主任|主任|住院|值班)医师|"
    r"查房记录\s*日期|住院第?\s*[DＤ]?\d+天|术后第?\s*[DＤ]?\d+天|"
    r"未见医生查房记录|当日无有效病程记录|(?:时间未记录\s*)?查房记录",
    re.I,
)
BROKEN_SUMMARY_RE = re.compile(
    r"…|\.\.|。。|；。|，。|：\s*：|\d{1,2}:\d{2}\s*→\s*\d{1,2}(?:[。；;，,]|$)|"
    r"(?:mmol/L|μmol/L|umol/L|ng/mL|pg/mL|mg/L|g/L|U/L|IU/L|mmHg|"
    r"10\^\d+/L|×10\^\d+/L)\s*→\s*[+-]?\d+(?:\.\d+)?\s*(?:[。；;，,]|$)|"
    r"[（(][^）)]*$"
)

EXAM_PROMPT = (
    "你是重症医学科病案质控助手。根据患者转入ICU后的每日档案摘要，"
    "为档案「转入科室的问诊、体检及重要检查结果」一节的「重要检查结果」"
    "部分列出真正的检查/检验结果。\n"
    "要求：\n"
    "1. 按日期列出资料中出现的全部影像/功能检查（CT、彩超、超声、心电图、"
    "脑电图、纤支镜等）的关键结论。\n"
    "2. 补充对病情判断和治疗有显著影响的关键检验结果（如血气分析、乳酸、"
    "降钙素原、超敏CRP、肌钙蛋白、D-二聚体、脑钠肽、血培养/引流液培养等），"
    "并注明日期。\n"
    "3. 日常电解质（钠、钾、氯）、尿素、肌酐、葡萄糖、血红蛋白等常规化验，"
    "除非达到危急值或对诊疗有显著影响，不要逐一罗列。\n"
    "4. 每项一行，格式为“YYYY-MM-DD 检查名称：关键结论”；同一日期多项可分别列出。\n"
    "5. 只写检查/检验结果本身；不要写治疗、处理、查房意见，不要包含转出记录、"
    "出院/死亡记录或会诊记录等文档内容。\n"
    "6. 只使用所给记录中的事实，不得编造检查名称或结论；无相关记录时不要虚构。\n"
    "7. 不要前言、不要解释，直接逐行输出上述检查/检验条目。"
)


def load_config():
    config = {}
    if CONFIG_PATH.exists():
        with CONFIG_PATH.open("r", encoding="utf-8") as f:
            config = json.load(f)
    env_values = dict(os.environ)
    env_path = Path.cwd() / ".env"
    if env_path.exists():
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            env_values.setdefault(key.strip(), value.strip().strip('"\''))
    config.setdefault("base_url", env_values.get("PATIENT_ARCHIVE_LLM_BASE_URL", ""))
    config.setdefault("api_key", env_values.get("PATIENT_ARCHIVE_LLM_API_KEY", ""))
    config.setdefault("model", env_values.get("PATIENT_ARCHIVE_LLM_MODEL", DEFAULT_MODEL))
    for key in ("base_url", "api_key"):
        if not config.get(key):
            raise SystemExit(f"config.json/.env 缺少字段：{key}")
    config.setdefault("max_tokens", DEFAULT_MAX_TOKENS)
    config.setdefault("max_input_chars", DEFAULT_MAX_INPUT_CHARS)
    return config


def _para_text(element):
    texts = []
    for node in element.iter():
        if node.tag == summ.T_TAG:
            texts.append(node.text or "")
    return "".join(texts)


def _paragraph_style_id(element):
    p_pr = element.find(summ.PPR_TAG)
    if p_pr is None:
        return ""
    p_style = p_pr.find(summ.PSTYLE_TAG)
    if p_style is None:
        return ""
    return p_style.get(summ.VAL_ATTR, "")


def _resolved_style_name(doc, element):
    style_id = _paragraph_style_id(element)
    if not style_id or doc is None:
        return ""
    for style in doc.styles:
        if style.style_id == style_id:
            return (style.name or "").casefold().replace(" ", "")
    return ""


def _is_heading2(element, doc=None):
    if element.tag != summ.P_TAG:
        return False
    style_id = _paragraph_style_id(element).casefold().replace(" ", "")
    return style_id in {"heading2", "2"} or _resolved_style_name(doc, element) == "heading2"


def _is_heading1(element, doc=None):
    if element.tag != summ.P_TAG:
        return False
    style_id = _paragraph_style_id(element).casefold().replace(" ", "")
    return style_id in {"heading1", "1"} or _resolved_style_name(doc, element) == "heading1"


def find_post_transfer_heading(doc):
    body = doc.element.body
    for i, child in enumerate(body):
        if (
            child.tag == summ.P_TAG
            and _para_text(child).strip() == POST_TRANSFER_LABEL
        ):
            return i
    return None


def replace_post_transfer_section(doc, content_lines):
    body = doc.element.body
    start = find_post_transfer_heading(doc)
    if start is None:
        return False
    children = list(body)
    end = len(children)
    for child in children[start + 1:]:
        if _is_heading2(child, doc):
            end = children.index(child)
            break
    for child in children[start + 1:end]:
        body.remove(child)
    new_elements = []
    for line in content_lines:
        text = (line or "").strip()
        if not text:
            continue
        new_elements.append(archive.add_para(doc, text, size=9.5, after=4)._element)
    body = doc.element.body
    for element in new_elements:
        body.remove(element)
    insert_at = body.index(children[start]) + 1
    for offset, element in enumerate(new_elements):
        body.insert(insert_at + offset, element)
    return True


def strip_medication_sections(text):
    out = []
    skipping = False
    for line in text.split("\n"):
        if line.strip().startswith("医嘱/执行"):
            skipping = True
            continue
        if skipping:
            if line.strip().startswith("- "):
                continue
            skipping = False
            out.append(line)
        else:
            out.append(line)
    return "\n".join(out)


def normalize_daily_lines(text):
    entries = []
    for raw in (text or "").split("\n"):
        line = raw.strip()
        if not line:
            continue
        if DATE_OR_RANGE_LINE_RE.match(line):
            entries.append(line)
        elif entries:
            entries[-1] += line
    return entries


def normalize_repaired_section(text):
    """Parse a model response into dated daily lines and one final trend."""
    daily_lines = []
    trend_parts = []
    current = None
    in_trend = False
    for raw in (text or "").splitlines():
        line = raw.strip().strip("`#* ")
        if not line:
            continue
        line = re.sub(r"^[-•]\s*", "", line)
        if line.startswith(TREND_LABEL):
            in_trend = True
            trend_parts.append(line[len(TREND_LABEL):].strip())
            current = None
            continue
        if DATE_LINE_RE.match(line) and not in_trend:
            match = re.match(r"^(\d{4}-\d{2}-\d{2})[：:](.*)$", line, re.S)
            line = f"{match.group(1)}：{match.group(2)}"
            daily_lines.append(line)
            current = len(daily_lines) - 1
            continue
        if in_trend:
            trend_parts.append(line)
        elif current is not None:
            daily_lines[current] += line
    trend_body = "".join(trend_parts).strip()
    trend = TREND_LABEL + trend_body if trend_body else ""
    return daily_lines, trend


def _normalize_terminal_punctuation(value):
    text = re.sub(r"\s+", " ", value or "").strip()
    text = re.sub(r"[。；;，,\s]+$", "", text)
    text = text.replace("。。", "。").replace("；。", "。").replace("，。", "。")
    return text + "。" if text else ""


def normalize_daily_sentence(line):
    """Normalize punctuation without changing any clinical fact."""
    match = re.match(r"^(\d{4}-\d{2}-\d{2})[：:](.*)$", line or "", re.S)
    if not match:
        return (line or "").strip()
    date_label, body = match.groups()
    body = re.sub(r"\s+", " ", body).strip()
    body = body.replace("。。", "。").replace("；。", "。").replace("，。", "。")
    body = re.sub(r"[。；;，,\s]+$", "", body)
    return f"{date_label}：{body}。"


def validate_repaired_daily_lines(daily_lines, expected_dates):
    """Validate exact date coverage and one clean clinical sentence per day."""
    validate_daily_date_coverage(
        daily_lines,
        [{"date": date_label} for date_label in expected_dates],
    )
    issues = []
    for line in daily_lines:
        normalized = normalize_daily_sentence(line)
        body = normalized[11:]
        if not body.strip("。 "):
            issues.append(f"空白条目：{normalized[:10]}")
        if SUMMARY_METADATA_RE.search(body):
            issues.append(f"含文书元数据：{normalized[:10]}")
        if BROKEN_SUMMARY_RE.search(body):
            issues.append(f"疑似截断或错误标点：{normalized[:10]}")
        if re.search(r"20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}", body):
            issues.append(f"正文含其他日期或检验元数据：{normalized[:10]}")
        if re.search(r"(?:\[?组套\]?|(?:血浆|静脉血|全血)[：:])", body):
            issues.append(f"正文含检验组套或标本元数据：{normalized[:10]}")
        if re.match(r"\s*\d+[.、）)]\s*", body):
            issues.append(f"正文以诊断清单编号开头：{normalized[:10]}")
        if re.search(r"可能出现|可能发生|知情同意|(?:相关)?风险", body):
            issues.append(f"正文含风险告知或未发生事件：{normalized[:10]}")
        if re.match(
            r"\s*[+-]?\d+(?:\.\d+)?\s*(?:mmol/L|μmol/L|umol/L|ng/mL|"
            r"pg/mL|mg/L|g/L|U/L|IU/L)(?:[；;，,。]|$)",
            body,
            re.I,
        ):
            issues.append(f"正文含缺少项目名的孤立数值：{normalized[:10]}")
        if body.count("。") != 1 or not body.endswith("。"):
            issues.append(f"不是单句：{normalized[:10]}")
        if len(body) > 221:
            issues.append(f"条目超过220字：{normalized[:10]}")
    if issues:
        raise ValueError("；".join(dict.fromkeys(issues)))
    return [normalize_daily_sentence(line) for line in daily_lines]


def validate_repaired_section(daily_lines, trend_text, expected_dates):
    """Reject lossy, metadata-contaminated or structurally invalid rewrites."""
    normalized_daily = validate_repaired_daily_lines(daily_lines, expected_dates)
    issues = []
    trend = _normalize_terminal_punctuation(
        re.sub(rf"^{re.escape(TREND_LABEL)}", "", trend_text or "").strip()
    )
    if not trend:
        issues.append("缺少病情发展趋势")
    if SUMMARY_METADATA_RE.search(trend) or BROKEN_SUMMARY_RE.search(trend):
        issues.append("病情发展趋势含元数据、截断或错误标点")
    death_indexes = [
        index
        for index, line in enumerate(normalized_daily)
        if _has_confirmed_death(line[11:])
    ]
    if len(death_indexes) > 1:
        issues.append("多个日期被写为死亡出科")
    if death_indexes and death_indexes[-1] != len(normalized_daily) - 1:
        issues.append("死亡出科后仍存在后续每日记录")
    trend_death = _has_confirmed_death(trend)
    if trend_death != bool(death_indexes):
        issues.append("病情发展趋势与逐日死亡转归不一致")
    if issues:
        raise ValueError("；".join(dict.fromkeys(issues)))
    return normalized_daily, TREND_LABEL + trend


def build_repair_messages(digest):
    return [
        {"role": "system", "content": REPAIR_PROMPT},
        {
            "role": "user",
            "content": "以下是逐日原始摘要，请严格按要求重写：\n\n" + digest,
        },
    ]


def validate_daily_date_coverage(daily_lines, post_rows):
    expected = sorted(
        {row.get("date", "")[:10] for row in post_rows if row.get("date", "")[:10]}
    )
    returned = [line[:10] for line in daily_lines if DATE_LINE_RE.match(line)]
    missing = [date for date in expected if date not in returned]
    duplicates = sorted({date for date in returned if returned.count(date) > 1})
    extra = [date for date in returned if date not in expected]
    if missing or duplicates or extra:
        details = []
        if missing:
            details.append(f"缺少{len(missing)}个日期：{','.join(missing[:8])}")
        if duplicates:
            details.append(f"重复日期：{','.join(duplicates[:8])}")
        if extra:
            details.append(f"源记录外日期：{','.join(extra[:8])}")
        raise ValueError("逐日要点日期校验失败（" + "；".join(details) + "）")
    return expected


def normalize_exam_lines(text):
    entries = []
    for raw in (text or "").split("\n"):
        line = raw.strip()
        if not line:
            continue
        if EXAM_LINE_RE.match(line):
            entries.append(line)
        elif entries:
            entries[-1] += line
    return entries


def daily_digest_blocks(digest):
    matches = list(DAILY_BLOCK_RE.finditer(digest or ""))
    blocks = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(digest)
        lines = [line.strip() for line in digest[match.end():end].splitlines() if line.strip()]
        blocks.append((match.group(1), lines))
    return blocks


def build_digest_from_document(doc):
    days = []
    current = None
    section = ""
    for paragraph in doc.paragraphs:
        text = paragraph.text.strip()
        style_name = (paragraph.style.name or "").casefold()
        if style_name == "heading 2":
            match = DAILY_HEADING_RE.match(text)
            if match:
                current = {"date": match.group(1), "lines": []}
                days.append(current)
            else:
                current = None
            section = ""
            continue
        if current is None:
            continue
        if style_name == "heading 3":
            section = text
            continue
        if not text:
            continue
        if section == "查房记录":
            if re.fullmatch(
                r"\d{1,2}[：:]\d{2}(?::\d{2})?\s+.*查房记录[。.]?",
                text,
            ):
                continue
            current["lines"].append(f"查房(记录)：问题：{text}；计划：")
        elif section == "病程记录":
            current["lines"].append(f"病程：{text}")
        elif section == "检验异常摘要" and text.startswith("结构化重点"):
            value = text.split("：", 1)[-1]
            current["lines"].append(f"检验异常：{value}")
        elif section == "监测数据" and text.startswith("重点变化"):
            value = text.split("：", 1)[-1]
            current["lines"].append(f"监测变化：{value}")
    return "\n".join(
        f"【{day['date']}】\n" + "\n".join(day["lines"])
        for day in days
    )


def _paragraph_section_text(doc, heading_text):
    paragraphs = doc.paragraphs
    start = next(
        (index for index, paragraph in enumerate(paragraphs)
         if paragraph.text.strip() == heading_text),
        None,
    )
    if start is None:
        return ""
    values = []
    for paragraph in paragraphs[start + 1:]:
        if (paragraph.style.name or "").casefold().startswith("heading"):
            break
        if paragraph.text.strip():
            values.append(paragraph.text.strip())
    return "\n".join(values)


def extract_existing_nearest_transfer_exam(doc):
    text = _paragraph_section_text(
        doc, "转入科室的问诊、体检及重要检查结果"
    )
    if not text:
        return ""
    marker = "转出时最近记录："
    if marker not in text:
        return ""
    value = text.split(marker, 1)[1]
    if EXAM_LABEL in value:
        value = value.split(EXAM_LABEL, 1)[0]
    return re.sub(r"\s+", " ", value).strip(" ；;，,")


def extract_existing_vitals(doc):
    text = _paragraph_section_text(
        doc, "转入科室的问诊、体检及重要检查结果"
    )
    if not text:
        return []
    if "护理单未提供可解析的首组和末组生命体征。" in text:
        return ["护理单未提供可解析的首组和末组生命体征。"]
    results = []
    first = re.search(
        r"(护理单首组生命体征：.*?)(?=护理单末组生命体征：|转入/转出时问诊)",
        text,
        re.S,
    )
    last = re.search(
        r"(护理单末组生命体征：.*?)(?=转入/转出时问诊)",
        text,
        re.S,
    )
    for match in (first, last):
        if match:
            results.append(re.sub(r"\s+", " ", match.group(1)).strip())
    return results


def extract_existing_exam_lines(doc):
    text = _paragraph_section_text(
        doc, "转入科室的问诊、体检及重要检查结果"
    )
    if EXAM_LABEL not in text:
        return []
    value = text.split(EXAM_LABEL, 1)[1]
    value = re.sub(r"(?<!^)(?=20\d{2}-\d{2}-\d{2})", "\n", value)
    return normalize_exam_lines(value)


def build_nearest_from_digest(digest):
    for date_label, lines in reversed(daily_digest_blocks(digest)):
        for line in lines:
            if line.startswith("查房("):
                value = line.split("：问题：", 1)[-1].split("；计划：", 1)[0]
                return f"{date_label} 转出当日查房记录：{_safe_excerpt(value, 1200)}"
        for line in lines:
            if line.startswith("病程："):
                return f"{date_label} 最近病程记录：{_safe_excerpt(line[3:], 1200)}"
    return "原始记录未提供转出当天或最接近转出时点的查体/病情记录。"


def _clean_daily_value(value, max_chars=150):
    text = re.sub(r"\s+", " ", value or "").strip(" ；;，,")
    text = re.sub(r"^(?:问题|病程|监测变化|检验异常)[：:]\s*", "", text)
    text = text.replace("，。", "。").replace("；。", "。")
    return archive.truncate_clinical_text(text, max_chars).rstrip("；;，, ")


def _safe_excerpt(value, max_chars=120):
    text = re.sub(r"\s+", " ", value or "").strip(" ；;，,")
    text = text.replace("…（本日中段省略）…", "")
    if len(text) <= max_chars:
        return text.rstrip("；;，, ")
    cut = max(
        text.rfind("。", 0, max_chars + 1),
        text.rfind("；", 0, max_chars + 1),
        text.rfind("，", 0, max_chars + 1),
    )
    if cut >= max(28, max_chars // 2):
        return text[:cut].rstrip("；;，, ")
    # Never cut a clinical value, time range, parenthetical status or sentence
    # in half merely to satisfy a cosmetic character limit.  Prefer the next
    # natural boundary; if none exists, retain the complete source clause.
    following = [
        pos for pos in (
            text.find("。", max_chars),
            text.find("；", max_chars),
            text.find("，", max_chars),
        )
        if pos >= 0 and pos <= max_chars + 100
    ]
    if following:
        return text[: min(following)].rstrip("；;，, ")
    return text.rstrip("；;，, ")


def _key_lab_items(line, max_items=3, strict=False):
    content = re.sub(r"^检验异常[：:]", "", line).strip()
    items = [
        item.strip(" ；;")
        for item in re.split(r"[；;]", content)
        if item.strip(" ；;")
        and not re.search(r"20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}", item)
    ]
    pattern = STRICT_IMPORTANT_LAB_RE if strict else KEY_LAB_RE
    selected = [item for item in items if pattern.search(item)]
    if not selected:
        selected = [] if strict else items[:1]

    def priority(item):
        ranks = (
            (r"危急|乳酸|Lac", 0),
            (r"氧分压|氧合|血气|pH|pCO2", 1),
            (r"肌钙蛋白|脑钠肽|BNP", 2),
            (r"降钙素原|PCT|C反应蛋白|CRP|培养", 3),
            (r"D-二聚体|纤维蛋白原", 4),
        )
        for pattern_text, rank in ranks:
            if re.search(pattern_text, item, re.I):
                return rank
        return 5

    selected.sort(key=lambda item: (priority(item), items.index(item)))
    return selected[:max_items]


def _key_lab_summary(line, max_items=3):
    return _safe_excerpt("；".join(_key_lab_items(line, max_items=max_items)), 135)


def _respiratory_change_summary(lines):
    changes = {}
    for line in lines:
        if not line.startswith("监测变化："):
            continue
        for label in ("呼吸/通气模式", "呼吸机类型", "呼吸气道方式"):
            match = re.search(
                rf"{re.escape(label)}：重要状态变化（\d{{1,2}}:\d{{2}}\s+(.+?)"
                rf"→\d{{1,2}}:\d{{2}}\s+(.+?)）",
                line,
            )
            if match:
                changes[label] = (match.group(1).strip(), match.group(2).strip())
    airway = changes.get("呼吸气道方式")
    machine = changes.get("呼吸机类型")
    mode = changes.get("呼吸/通气模式")
    if airway and "气管插管" in airway[0] and "鼻导管" in airway[1]:
        suffix = "，序贯高流量氧疗" if machine and "高流量" in machine[1] else ""
        return "撤除气管插管" + suffix
    if airway and "鼻导管" in airway[0] and "气管插管" in airway[1]:
        return "气管插管并改有创机械通气"
    if machine:
        before, after = machine
        if "有创" in before and "高流量" in after:
            return "由有创通气改为高流量氧疗"
        if "高流量" in before and "有创" in after:
            return "由高流量氧疗升级为有创通气"
        if "高流量" in before and "无创" in after:
            return "由高流量氧疗改为无创通气"
        if before != after:
            return f"呼吸支持由{before}调整为{after}"
    if mode and mode[0] != mode[1]:
        if mode[0] == "HFNC" and mode[1] == "吸氧":
            return "由高流量氧疗改为鼻导管吸氧"
        return f"呼吸机模式由{mode[0]}调整为{mode[1]}"
    return ""


def _critical_monitor_summary(lines):
    monitor = next((line for line in lines if line.startswith("监测变化：")), "")
    if not monitor:
        return ""
    monitor_body = re.sub(r"^监测变化[：:]", "", monitor)

    def extrema(label):
        # First isolate one monitoring field.  The previous expression could
        # cross a semicolon when a field contained only one observation (and
        # therefore no literal "最低"), incorrectly borrowing the next
        # field's value -- e.g. turning 86/47 into 47/47.
        match = re.search(rf"(?:^|；)\s*{label}[^；。]*", monitor_body)
        if not match:
            return None, None, None, None
        segment = match.group(0)
        minimum = re.search(
            r"最低\s+(\d{1,2}:\d{2})\s+(-?\d+(?:\.\d+)?)",
            segment,
        )
        maximum = re.search(
            r"最高\s+(\d{1,2}:\d{2})\s+(-?\d+(?:\.\d+)?)",
            segment,
        )
        if minimum:
            min_time, min_value = minimum.group(1), float(minimum.group(2))
        else:
            single = re.search(
                r"（\s*(\d{1,2}:\d{2})\s+(-?\d+(?:\.\d+)?)\s*）",
                segment,
            )
            min_time = single.group(1) if single else None
            min_value = float(single.group(2)) if single else None
        max_time = maximum.group(1) if maximum else None
        max_value = float(maximum.group(2)) if maximum else None
        return min_value, min_time, max_value, max_time

    systolic, systolic_time, _, _ = extrema("(?:有创|无创)?收缩压")
    diastolic, diastolic_time, _, _ = extrema("(?:有创|无创)?舒张压")
    if systolic is not None and systolic < 90:
        value = f"{systolic:g}"
        if diastolic is not None and systolic_time == diastolic_time:
            value += f"/{diastolic:g}"
            return f"血压最低{value}mmHg"
        return f"收缩压最低{value}mmHg"
    heart_min, _, heart_max, _ = extrema("(?:心率|脉搏)")
    if heart_max is not None and heart_max >= 130:
        return f"心率最高{heart_max:g}次/分"
    if heart_min is not None and heart_min < 50:
        return f"心率最低{heart_min:g}次/分"
    _, _, resp_max, _ = extrema("呼吸频率")
    if resp_max is not None and resp_max >= 30:
        return f"呼吸频率最高{resp_max:g}次/分"
    return ""


def _rescue_summary(value):
    text = re.sub(r"\s+", " ", value or "")
    events = []
    if re.search(r"(?:氧合|血氧|SpO2)[^。；]{0,30}(?:下降|低至)|低氧", text, re.I):
        events.append("氧合下降")
    if re.search(r"血压下降|低血压|休克", text):
        events.append("血压下降")
    if re.search(r"呼吸急促|呼吸困难", text):
        events.append("呼吸急促")
    if re.search(r"心率[^。；]{0,24}(?:升高|增快|最快)|快速房颤", text):
        events.append("心率增快")
    if re.search(r"出血|便血|黑便|呕血", text):
        events.append("出血")
    events = list(dict.fromkeys(events))[:2]

    treatments = []
    for pattern, label in (
        (r"吸痰", "吸痰"),
        (r"肺复张", "肺复张"),
        (r"气管插管", "气管插管及有创通气"),
        (r"无创呼吸|无创通气", "无创通气"),
        (r"补液", "补液"),
        (r"去甲肾上腺素|间羟胺|血管活性", "血管活性药物"),
        (r"输血|红细胞|血浆", "输血"),
    ):
        if re.search(pattern, text) and label not in treatments:
            treatments.append(label)
    treatments = treatments[:3]
    if "抢救成功" in text:
        outcome = "抢救成功"
    elif re.search(r"氧合|血氧|SpO2", text, re.I) and re.search(r"升至|回升|改善|好转", text):
        outcome = "氧合改善"
    elif re.search(r"生命体征[^。；]{0,20}(?:平稳|改善)", text):
        outcome = "生命体征较前平稳"
    else:
        outcome = ""
    if events:
        result = "出现" + "并伴".join(events)
        if treatments:
            result += "，经" + "、".join(treatments) + "处理"
        if outcome:
            result += "后" + outcome
        return result
    return ""


def _has_confirmed_death(value, title=""):
    """Return True only for an explicitly documented death event.

    A bare occurrence of "死亡" is intentionally insufficient because ICU
    risk disclosures commonly say "甚至死亡风险" or "可能死亡".
    """
    normalized_title = re.sub(r"\s+", "", title or "")
    if (
        "死亡记录" in normalized_title
        and "死亡风险" not in normalized_title
        and "死亡告知" not in normalized_title
    ):
        return True
    text = re.sub(r"\s+", " ", value or "")
    return bool(
        re.search(
            r"死亡出科|死亡(?:出科)?时间\s*[：:]|"
            r"(?:宣布|确认)(?:为)?(?:临床)?死亡|"
            r"临床死亡|抢救无效[^。；]{0,40}死亡",
            text,
        )
    )


def _death_time(value):
    text = value or ""
    direct = re.findall(
        r"(?:死亡时间|死亡出科时间)[^。；]{0,28}?(\d{1,2}:\d{2})|"
        r"(?:于)\s*[：:]?\s*(\d{1,2}:\d{2})(?::\d{2})?"
        r"[^，。；]{0,16}(?:死亡|宣布(?:临床)?死亡)",
        text,
    )
    if direct:
        return next(value for pair in direct for value in pair if value)
    nearby = re.findall(
        r"(\d{1,2}:\d{2})(?::\d{2})?[^，。；]{0,16}(?:死亡(?!记录)|宣布(?:临床)?死亡)",
        text,
    )
    return nearby[-1] if nearby else ""


def _transfer_department(value, label):
    match = re.search(
        rf"{label}\s*[：:]?\s*(.*?)"
        rf"(?=\s*(?:转出科室|转入科室|入院情况|转科情况|出院情况|当前情况|$))",
        value or "",
    )
    if not match:
        return ""
    department = re.sub(r"\s+", "", match.group(1)).strip("：:；;，,。")
    return department[:30]


def _is_icu_department(value):
    return bool(re.search(r"重症|ICU|监护病房", value or "", re.I))


def _transfer_event_summary(title, body):
    source = _transfer_department(body, "转出科室")
    destination = _transfer_department(body, "转入科室")
    if destination and _is_icu_department(destination) and not _is_icu_department(source):
        return f"由{source}转入ICU" if source else "转入ICU"
    if source and _is_icu_department(source) and not _is_icu_department(destination):
        return f"由ICU转入{destination}" if destination else "转出ICU"
    if source and destination:
        return f"由{source}转入{destination}"
    if "转入记录" in title:
        return "转入ICU"
    if "转出记录" in title and re.search(r"转出ICU|转出重症", body, re.I):
        return "转出ICU"
    # A generic hospital "转出记录" can describe another department sending
    # the patient into ICU, so never infer ICU direction from its title alone.
    return ""


def _progress_event_summary(line):
    value = re.sub(r"^病程[：:]", "", line or "").strip()
    value = value.replace("…（本日中段省略）…", "")
    title_match = re.match(r"(?:\d{1,2}:\d{2}\s*)?([^：:]{2,24}记录)[：:]", value)
    title = title_match.group(1) if title_match else ""
    body = value[title_match.end():] if title_match else value
    if _has_confirmed_death(body, title):
        time_label = _death_time(body)
        return (f"病情急剧恶化，于{time_label}死亡出科" if time_label else "病情急剧恶化，死亡出科")
    if re.search(r"转入记录|转出记录|转科记录|出科记录", title):
        transfer = _transfer_event_summary(title, body)
        if transfer:
            return transfer
    if (
        re.search(r"放弃(?:继续)?(?:抢救|治疗)|拒绝(?:继续)?治疗", body)
        and re.search(r"要求(?:办理)?出院|签字出院|自动出院|今日出院", body)
    ):
        prefix = "病情危重，" if "病情危重" in body else ""
        return prefix + "家属放弃继续治疗并要求出院"
    if "出院记录" in title:
        return "出院"
    if "抢救记录" in title or "抢救成功" in body:
        rescue = _rescue_summary(body)
        if rescue:
            return rescue
    if re.search(r"持续(?:解)?血性大便|持续便血|持续消化道出血", body):
        result = "持续消化道出血"
        if re.search(r"血色素持续偏低|重度贫血", body):
            result += "并伴重度贫血"
        if "病情危重" in body:
            result += "，病情危重"
        return result
    for pattern in (
        r"(?:成功)?脱机拔管[^。；]{0,60}",
        r"拔除气管插管[^。；]{0,60}",
        r"气管插管[^。；]{0,70}(?:机械通气|有创通气|呼吸机辅助通气)",
        r"(?:行|接受)[^。；]{0,30}(?:手术|CRRT|纤支镜)[^。；]{0,60}",
        r"(?:病情|症状)[^。；]{0,30}(?:加重|恶化|好转|改善)[^。；]{0,45}",
    ):
        match = re.search(pattern, body, re.I)
        if match:
            summary = _safe_excerpt(match.group(0), 125)
            if re.fullmatch(
                r"(?:病情|症状)(?:变化或)?(?:加重|恶化|好转|改善)",
                summary.strip("。；;，, "),
            ):
                return ""
            return summary
    return ""


def _round_summary(line):
    value = line.split("：问题：", 1)[-1]
    value = value.split("；计划：", 1)[0]
    value = value.replace("…（本日中段省略）…", "")
    value = re.sub(r"\s+", " ", value).strip()
    value = re.sub(
        r"^(?:[^。；]{0,30})?(?:主治|副主任|主任|住院|值班)医师查房记录"
        r"(?:\s*日期\s*20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}(?:\s+\d{1,2}:\d{2})?)?",
        "",
        value,
        flags=re.I,
    ).strip(" ：:；;")
    value = re.sub(
        r"^(?:日期\s*)?20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}(?:\s+\d{1,2}:\d{2})?",
        "",
        value,
    ).strip(" ：:；;")
    value = re.sub(
        r"^(?:住院|入科|术后)第?\s*[DＤ]?\d+天(?:，|、|\s)*",
        "",
        value,
        flags=re.I,
    )
    if re.match(r"^(?:诊疗|治疗|处理|后续)?计划\s*[：:]", value):
        return ""
    overall = re.search(r"病情(?:仍)?(?:危重|好转|稳定|平稳|加重|恶化|反复)", value)
    marker = re.search(r"(?:重点问题|(?:目前)?主要问题(?:及处理)?|具体如下)[：:]", value)
    problem_value = value[marker.end():] if marker else value

    # ICU round notes commonly use ``diagnosis: observation; diagnosis:
    # observation``.  The older fallback first stripped the leading diagnosis
    # and then searched the remainder for another label, which could skip the
    # first useful observation and land on a dated lab payload instead.  That
    # dated payload was subsequently removed by metadata cleanup, leaving a
    # misleading "only treatment orders" sentence despite a substantive
    # round record.  Extract observable state from each labelled problem
    # independently before the legacy single-problem fallback.
    observations = []
    observation_pattern = re.compile(
        r"神志|意识|GCS|瞳孔|体温|发热|Tmax|血压|心率|循环|休克|"
        r"乳酸|Lac|呼吸|氧合|气管|机械通气|高流量|FiO2|腹痛|腹胀|"
        r"引流|出血|便血|黑便|尿量|无尿|感染|切口|CRRT|手术|"
        r"拔管|脱机|好转|改善|加重|恶化|稳定|危重|四肢|花斑",
        re.I,
    )
    for raw_segment in re.split(r"[；;。]", problem_value):
        segment = raw_segment.strip(" ：:；;，,")
        if not segment or SUMMARY_METADATA_RE.search(segment):
            continue
        labelled = re.match(r"([^：:]{2,90})[：:](.+)$", segment)
        candidate = labelled.group(2).strip() if labelled else segment
        # Source dates and lab-package payloads are metadata in this section.
        # Retain any complete clinical observation that precedes them.
        candidate = re.split(
            r"20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}|\[组套\]|组套[：:]",
            candidate,
            maxsplit=1,
        )[0].strip(" ：:；;，,")
        if not candidate or not observation_pattern.search(candidate):
            continue
        clauses = [
            clause.strip(" ：:；;，,")
            for clause in re.split(r"[，,]", candidate)
            if clause.strip(" ：:；;，,")
        ]
        clinical_clauses = [
            clause for clause in clauses
            if observation_pattern.search(clause)
            and not re.search(r"(?:继续)?观察|动态监测|关注|警惕|计划|拟行", clause)
            and not re.fullmatch(
                r"(?:(?:热峰及)?(?:感染|炎症)指标(?:大致同前)?[，,]?)+",
                clause,
            )
            and not re.search(
                r"Lac\s*[：:]?\s*\d+(?:\.\d+)?\s*(?:s|秒)(?:\b|$)|"
                r"Lac\s*[：:]?\s*\d+(?:\.\d+)?(?=最长RR)",
                clause,
                re.I,
            )
            and not re.search(r"培养[^：:；;。]{0,20}[：:]\s*[A-Z]{2,5}\b", clause)
        ]
        summary = "，".join(clinical_clauses[:3])
        summary = _safe_excerpt(summary, 105)
        if summary and archive.canonical_clinical_text(summary) not in {
            archive.canonical_clinical_text(item) for item in observations
        }:
            observations.append(summary)
        if len(observations) >= 2:
            break
    if observations:
        result = "；".join(observations)
        if overall and overall.group(0) not in result:
            result = overall.group(0) + "，" + result
        return _safe_excerpt(result, 150)

    # A leading diagnosis/problem label is commonly followed by a second colon.
    # It is metadata for this summary, not the daily clinical sentence itself.
    leading_problem = re.match(r"[^：:；;。]{2,90}[：:]([^：:].*)$", problem_value)
    if leading_problem:
        problem_value = leading_problem.group(1).strip()
    problem = re.search(
        r"(?:^|[；;。])\s*(?:\d{1,2}[.、]\s*)?([^：:；;。]{2,55})[：:]([^；;。]{1,180})",
        problem_value,
    )
    if problem:
        title = re.sub(r"^.*?(?:主要问题|具体如下)[：:]?\s*", "", problem.group(1)).strip()
        title = _safe_excerpt(title, 38)
        if title in {"查体", "体格检查", "今日查房", "患者"}:
            return overall.group(0) if overall else ""
        detail = problem.group(2).strip()
        clues = []
        for clause in [item.strip() for item in re.split(r"[，,]", detail) if item.strip()]:
            if re.search(
                r"神志|腹胀|腹痛|黑便|便血|引流|腹内压|发热|Tmax|"
                r"呼吸|氧合|气管|高流量|血压|休克|去甲肾上腺素|间羟胺|"
                r"尿量|无尿|CRRT|感染|切口|疼痛",
                clause,
                re.I,
            ):
                clues.append(_safe_excerpt(clause, 46))
            if len(clues) >= 2:
                break
        if not clues:
            clues = [_safe_excerpt(detail, 82)]
        result = "，".join(clues)
        if overall and overall.group(0) not in result:
            result = overall.group(0) + "，" + result
        return _safe_excerpt(result, 125)
    if overall:
        return overall.group(0)
    clauses = [
        clause.strip(" ：:；;，,")
        for clause in re.split(r"[。；;]", problem_value)
        if clause.strip(" ：:；;，,")
    ]
    clinical = [
        clause for clause in clauses
        if re.search(
            r"神志|意识|GCS|瞳孔|体温|发热|血压|心率|循环|休克|乳酸|"
            r"呼吸|氧合|气管|机械通气|高流量|腹痛|腹胀|引流|出血|尿量|"
            r"感染|切口|CRRT|手术|拔管|脱机|好转|改善|加重|恶化|稳定|危重",
            clause,
            re.I,
        )
        and not SUMMARY_METADATA_RE.search(clause)
    ]
    # A diagnosis/problem-list fragment is not a daily clinical development.
    # If the round record contains no observable state or change, allow the
    # monitor/laboratory extractors to supply the day's summary instead.
    selected = clinical[:2]
    return _safe_excerpt("，".join(selected), 150)


def _source_event_map(post_rows):
    events = {}
    expected_dates = {
        row.get("date", "")[:10] for row in post_rows if row.get("date", "")[:10]
    }
    for row in post_rows:
        row_date = row.get("date", "")[:10]
        raw_record = archive.norm(row.get("operation_record", ""))
        records = archive.parse_structured_clinical_records(raw_record)
        current_records = [
            record for record in records
            if summ._normalize_timestamp(record.get("timestamp", ""))[:10] == row_date
        ]
        transfer_records = [
            record for record in current_records
            if re.search(
                r"转入记录|转出记录|转科记录|出科记录",
                record.get("title", ""),
            )
        ]
        for record in transfer_records:
            transfer_summary = _transfer_event_summary(
                record.get("title", ""),
                record.get("value", ""),
            )
            if transfer_summary:
                events.setdefault(row_date, []).append(transfer_summary)

        for record in records:
            title = record.get("title", "")
            if not re.search(r"抢救记录|死亡记录|出院记录", title):
                continue
            timestamp = summ._normalize_timestamp(record.get("timestamp", ""))
            date_label = timestamp[:10] if timestamp[:10] in expected_dates else row_date
            if not date_label:
                continue
            if "死亡" in title:
                category = "死亡记录"
            elif "抢救" in title:
                category = "抢救记录"
            else:
                category = "出院记录"
            time_label = timestamp[11:16] if timestamp else ""
            summary = _progress_event_summary(
                f"病程：{time_label} {category}：{record.get('value', '')}"
            )
            if summary:
                events.setdefault(date_label, []).append(summary)
        if _has_confirmed_death(raw_record):
            patient_info = archive.norm(row.get("patient_info", ""))
            out_match = re.search(
                r"出科时间[：:]\s*20\d{2}[-/]\d{2}[-/]\d{2}\s+(\d{1,2}:\d{2})",
                patient_info,
            )
            time_label = out_match.group(1) if out_match else _death_time(raw_record)
            summary = (
                f"病情急剧恶化，于{time_label}死亡出科"
                if time_label else "病情急剧恶化，死亡出科"
            )
            events.setdefault(row_date, []).append(summary)
    return events


def _clean_summary_item(value):
    text = re.sub(r"\s+", " ", value or "").strip(" ；;，,")
    text = text.replace("。。", "。").replace("；。", "。").replace("，。", "。")
    text = re.sub(r"\.{2,}", ".", text).replace("：：", "：")
    text = re.sub(r"未见医生查房记录[。.]?", "", text).strip(" ；;，,。")
    text = re.sub(r"(?:时间未记录\s*)?查房记录[。.]?", "", text).strip(" ；;，,。")
    text = re.sub(
        r"^(?:重点问题|(?:目前)?主要问题(?:及处理)?)[：:]\s*",
        "",
        text,
    )
    text = re.sub(r"[（(](?:X线)?组套[）)]", "", text, flags=re.I)
    text = text.replace("（组套）", "").replace("(组套)", "")
    text = text.replace("[组套]", "").replace("组套]", "")
    text = re.sub(
        r"心梗定量测定(?:[（(][^）)]*组套[）)])?\s*[：:]\s*",
        "",
        text,
        flags=re.I,
    )
    text = re.sub(
        r"血气分析(?:\+血浆乳酸)?(?:[（(]ICU组套[）)])?\s*[：:]\s*",
        "血气分析示",
        text,
        flags=re.I,
    )
    text = re.sub(
        r"血气分析组套(?:\(ICU\))?\s*[：:]\s*",
        "血气分析示",
        text,
        flags=re.I,
    )
    text = re.sub(
        r"(?:血常规\+超敏CRP|心肌损伤)(?:组套)?(?:\(ICU\))?\s*[：:]\s*\*?",
        "",
        text,
        flags=re.I,
    )
    text = text.replace("凝血因子组套", "凝血因子检查")
    text = re.sub(r"[（(]江北[）)]", "", text)
    text = re.sub(r"\[([^\[\]]{2,100})\]\s*[：:]\s*", r"\1：", text)
    text = re.sub(
        r"(^|[；;])\s*\d{1,2}\s+(?=(?:\[|[\u4e00-\u9fff]))",
        r"\1",
        text,
    )
    text = re.sub(
        r"(Lac|pH|pCO2|TnI|MYO|CKMB)\s*[：:]\s*",
        r"\1 ",
        text,
        flags=re.I,
    )
    text = text.replace("*", "")
    if re.fullmatch(
        r"[+-]?\d+(?:\.\d+)?\s*(?:mmol/L|μmol/L|umol/L|ng/mL|"
        r"pg/mL|mg/L|g/L|U/L|IU/L|mmHg)",
        text,
        re.I,
    ):
        return ""
    labelled = re.match(r"([^：:；;。]{2,90})[：:]([^：:].*)$", text)
    label_prefix = labelled.group(1) if labelled else ""
    if labelled and not re.search(
        r"\d|Tmax|神志|意识|瞳孔|血压|心率|呼吸|氧合|引流|出血|"
        r"尿量|培养|感染指标|Lac",
        label_prefix,
        re.I,
    ) and re.search(
        r"神志|意识|GCS|体温|血压|心率|呼吸|氧合|引流|出血|尿量|"
        r"感染|休克|手术|CRRT|拔管|脱机|好转|改善|加重|恶化|稳定|危重",
        labelled.group(2),
        re.I,
    ):
        text = labelled.group(2).strip()
    clauses = [part.strip(" ；;，,") for part in re.split(r"[；;]", text)]
    clean_clauses = []
    for part in clauses:
        part = re.sub(
            r"^[+-]?\d+(?:\.\d+)?\s*(?:mmol/L|μmol/L|umol/L|ng/mL|"
            r"pg/mL|mg/L|g/L|U/L|IU/L|mmHg)\s*[,，]\s*",
            "",
            part,
            flags=re.I,
        ).strip()
        part = re.sub(
            r"[，,]?(?:(?:热峰及)?(?:感染|炎症)指标(?:大致同前)?[，,]?)+$",
            "",
            part,
        ).strip(" ；;，,")
        part = re.sub(r"考虑不排除(.+?)可能", r"考虑\1可能", part)
        if (
            not part
            or "…" in part
            or re.search(r"\[组套\]|参加人员|入院时情况|入院诊断", part)
            or re.search(r"20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}", part)
            or re.search(r"可能出现|可能发生|知情同意|(?:相关)?风险", part)
            or re.match(r"^\d+[.、）)]\s*", part)
            or re.match(r"^(?:动态监测|关注患者|继续卧床治疗)(?!.*(?:升高|降低|改善|恶化|加重))", part)
            or re.fullmatch(
                r"[+-]?\d+(?:\.\d+)?\s*(?:mmol/L|μmol/L|umol/L|ng/mL|"
                r"pg/mL|mg/L|g/L|U/L|IU/L|mmHg)",
                part,
                re.I,
            )
            or part.count("（") != part.count("）")
            or part.count("(") != part.count(")")
            or part.count("[") != part.count("]")
        ):
            continue
        clean_clauses.append(part)
    if clean_clauses:
        text = "；".join(clean_clauses)
    elif any(
        re.search(r"20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}|可能出现|可能发生|知情同意|(?:相关)?风险", part)
        or re.match(r"^\d+[.、）)]\s*", part)
        for part in clauses
    ):
        return ""
    elif "…" in text or re.search(r"\[组套\]|参加人员|入院时情况|入院诊断", text):
        return ""
    text = SUMMARY_METADATA_RE.sub("", text).strip(" ；;，,。:")
    text = re.sub(
        r"(?:，)?(?:目前)?主要问题(?:及处理|如下)?[：:].*?(?=；|$)",
        "",
        text,
    ).strip(" ；;，,。:")
    if text.count("（") > text.count("）"):
        text += "）" * (text.count("（") - text.count("）"))
    if text.count("(") > text.count(")"):
        text += ")" * (text.count("(") - text.count(")"))
    text = re.sub(r"[；;]{2,}", "；", text).strip(" ；;")
    return text


def build_local_daily_lines(digest, post_rows=None):
    source_events = _source_event_map(post_rows or [])
    results = []
    blocks = daily_digest_blocks(digest)
    last_date = blocks[-1][0] if blocks else ""
    for date_label, lines in blocks:
        progress = list(source_events.get(date_label, []))
        rounds = []
        monitors = []
        labs = []
        for line in lines:
            if line.startswith("病程："):
                event = _progress_event_summary(line)
                if event:
                    progress.append(event)
            elif line.startswith("查房("):
                event = _clean_summary_item(_round_summary(line))
                if event:
                    rounds.append(event)
            elif line.startswith("检验异常："):
                labs.append(_key_lab_summary(line))

        # Death is a terminal event.  Some source rows repeat or misdate a
        # death note even though later daily records exist; do not let that
        # contradiction enter the repaired summary.  The day's other clinical
        # facts remain available through monitors, rounds and laboratory data.
        if date_label != last_date:
            progress = [item for item in progress if not _has_confirmed_death(item)]

        respiratory = _respiratory_change_summary(lines)
        monitor = respiratory or _critical_monitor_summary(lines)
        if monitor:
            monitors.append(monitor)
        progress.sort(
            key=lambda item: (
                "死亡" not in item,
                "再次转入ICU" not in item,
                "转入ICU" not in item,
                "转出ICU" not in item,
                "抢救成功" not in item,
            )
        )

        chosen = []
        for pool in (progress, monitors, rounds, labs):
            for item in pool:
                canonical = archive.canonical_clinical_text(item)
                if not item or not canonical:
                    continue
                if any(archive.canonical_clinical_text(old) == canonical for old in chosen):
                    continue
                item = _clean_summary_item(item)
                if not item:
                    continue
                chosen.append(item)
                break
            if len(chosen) >= 3:
                break
        if not chosen:
            chosen = ["当日记录主要为治疗医嘱，未提供可提炼的病情变化"]
        body = _clean_summary_item(_safe_excerpt("；".join(chosen), 210))
        if not body:
            body = "当日记录未提供可归纳的病情变化"
        results.append(normalize_daily_sentence(f"{date_label}：{body}"))
    return results


def _select_significant_daily_lines(daily_lines, max_points=8):
    def spread(values, count=2):
        if len(values) <= count:
            return values
        return [values[0], values[-1]]

    transfers = [
        line for line in daily_lines
        if re.search(r"转入ICU|转出ICU|再次转入ICU|死亡", line[11:])
    ]
    upgrades = [
        line for line in daily_lines
        if re.search(r"气管插管并|升级为有创|调整为有创", line[11:])
    ]
    weans = [
        line for line in daily_lines
        if re.search(r"撤除气管插管|脱机拔管|有创通气改为高流量", line[11:])
    ]
    deterioration = [
        line for line in daily_lines
        if re.search(r"乳酸[^；。]{0,30}危急|血压最低|出血|病情恶化", line[11:])
    ]
    selected = []
    for group in (transfers, spread(upgrades), spread(weans)):
        for line in group:
            if line not in selected:
                selected.append(line)
    for boundary in (daily_lines[0], daily_lines[-1]):
        if boundary not in selected:
            selected.append(boundary)
    for line in spread(deterioration):
        if len(selected) >= max_points:
            break
        if line not in selected:
            selected.append(line)
    return sorted(selected[:max_points], key=lambda line: line[:10])


def build_local_trend(daily_lines, post_rows):
    if not daily_lines:
        return TREND_LABEL + "原始每日建档未提供可整合的病情变化。"
    dates = [line[:10] for line in daily_lines]
    points = []
    selected_lines = (
        daily_lines
        if len(daily_lines) <= 8
        else _select_significant_daily_lines(daily_lines, max_points=8)
    )
    seen_clauses = set()
    for line in selected_lines:
        date_label, value = line.split("：", 1)
        value = _clean_summary_item(value.rstrip("。；; "))
        clauses = []
        clause_limit = 3 if date_label == dates[-1] else 2
        for raw_clause in re.split(r"[；;]", value):
            clause = raw_clause.strip(" ；;，,")
            if not clause or re.search(
                r"未提供可(?:提炼|归纳|整合)的病情变化", clause
            ):
                continue
            canonical = archive.canonical_clinical_text(clause)
            if not canonical or canonical in seen_clauses:
                continue
            clauses.append(clause)
            seen_clauses.add(canonical)
            if len(clauses) >= clause_limit:
                break
        value = _safe_excerpt("；".join(clauses), 135) if clauses else ""
        if value:
            points.append(f"{date_label} {value}")
    latest_level = summ._latest_condition_level(post_rows)
    opening = f"患者自{dates[0]}起接受ICU监护治疗。"
    trajectory = (
        "住院期间，" + "；".join(points) + "。"
        if points else "住院期间的病情变化见上述逐日记录。"
    )
    all_text = "".join(daily_lines)
    if re.search(r"(?:升级为|改为)有创|气管插管", all_text) and re.search(
        r"撤除气管插管|脱机拔管|改为高流量", all_text
    ):
        trajectory += "住院期间呼吸支持曾随病情多次升级或下调。"
    final_line = daily_lines[-1]
    if _has_confirmed_death(final_line):
        ending = f"最终记录显示患者于{dates[-1]}死亡出科。"
    elif re.search(r"放弃(?:继续)?治疗并要求出院", final_line):
        ending = f"末次记录显示患者家属于{dates[-1]}放弃继续治疗并要求出院。"
    elif re.search(r"转出ICU|出科|出院", final_line):
        ending = f"末次记录显示患者于{dates[-1]}转出或出科。"
    elif latest_level != "以原始记录为准":
        ending = f"截至{dates[-1]}，原始查房记录评价病情{latest_level}。"
    else:
        ending = f"截至{dates[-1]}，继续依据原始记录接受监测和治疗。"
    return TREND_LABEL + opening + trajectory + ending


def _exam_snippets_from_source(source, fallback_date):
    text = re.sub(r"\s+", " ", source or "").strip()
    if not text:
        return []
    results = []
    for match in summ.IMPORTANT_EXAM_RE.finditer(text):
        if not summ._exam_result_near(text, match):
            continue
        date_matches = list(
            re.finditer(r"20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}", text[:match.start()])
        )
        if not date_matches or match.start() - date_matches[-1].end() > 48:
            continue
        date_label = date_matches[-1].group(0).replace("/", "-").replace(".", "-")
        end_positions = [
            pos for pos in (text.find("。", match.end()), text.find("\n", match.end()))
            if pos >= 0
        ]
        end = min(end_positions) + 1 if end_positions else min(len(text), match.end() + 300)
        snippet = _safe_excerpt(text[match.start():end], 300)
        boundary = re.search(r"；(?:昨|今日|今晨|目前|患者|监测|继续|予|已行|密切)", snippet)
        if boundary and boundary.start() >= 24:
            snippet = snippet[:boundary.start()].rstrip("；;，, ")
        if snippet and date_label:
            results.append(f"{date_label} {snippet}")
    return results


def _exam_dedupe_key(line):
    date_label = line[:10]
    rest = line[10:]
    exam_match = summ.IMPORTANT_EXAM_RE.search(rest)
    family = exam_match.group(0).upper() if exam_match else "检查"
    markers = list(re.finditer(r"(?:示|提示|显示|报告|结果|诊断)[：:]?", rest))
    if markers:
        conclusion = rest[markers[-1].end():]
    else:
        conclusion = rest.split("：", 1)[-1]
    return date_label + family + archive.canonical_clinical_text(conclusion)[:90]


def build_local_exam_lines(post_rows, digest):
    records = []
    record_seen = set()
    structured_families = set()
    for row in sorted(post_rows, key=lambda item: item.get("date", "")):
        row_date = row.get("date", "")[:10]
        raw_text = archive.norm(row.get("operation_record", ""))
        sources = []
        for record in archive.parse_structured_clinical_records(raw_text):
            title = record.get("title", "")
            value = record.get("value", "")
            title_match = summ.IMPORTANT_EXAM_RE.search(title)
            if title_match and value:
                timestamp = summ._normalize_timestamp(record.get("timestamp", ""))
                date_label = timestamp[:10] or row_date
                clean_title = title.strip().strip("[]【】 ").replace("[", "").replace("]", "")
                line = f"{date_label} {clean_title}：{_safe_excerpt(value, 300)}"
                key = _exam_dedupe_key(line)
                if key and key not in record_seen:
                    record_seen.add(key)
                    records.append(line)
                    structured_families.add((date_label, title_match.group(0).upper()))
        if raw_text:
            sources.append(raw_text)
        inspection = archive.norm(row.get("inspection_visit", ""))
        if inspection:
            sources.append(inspection)
        for source in sources:
            for line in _exam_snippets_from_source(source, row_date):
                exam_match = summ.IMPORTANT_EXAM_RE.search(line[10:])
                family_key = (
                    (line[:10], exam_match.group(0).upper()) if exam_match else None
                )
                if family_key and family_key in structured_families:
                    continue
                key = _exam_dedupe_key(line)
                if key and key not in record_seen:
                    record_seen.add(key)
                    records.append(line)
    lab_lines = []
    for date_label, lines in daily_digest_blocks(digest):
        for line in lines:
            if not line.startswith("检验异常："):
                continue
            for item in _key_lab_items(line, max_items=3, strict=True):
                lab_lines.append(f"{date_label} {archive.truncate_clinical_text(item, 240)}")

    combined = []
    seen = set()
    per_date = {}
    per_date_family = {}
    for value in list(records) + lab_lines:
        text = re.sub(r"\s+", " ", value or "").strip(" ；;")
        match = EXAM_LINE_RE.match(text)
        if not match:
            continue
        date_label = match.group(0)
        if per_date.get(date_label, 0) >= 7:
            continue
        exam_match = summ.IMPORTANT_EXAM_RE.search(text[10:])
        family_key = None
        if exam_match:
            family_key = (date_label, exam_match.group(0).upper())
            if per_date_family.get(family_key, 0) >= 2:
                continue
        text = re.sub(r"请结合临床(?:随诊)?(?:复查)?[。；;，, ]*", "", text)
        text = archive.truncate_clinical_text(text, 360)
        key = archive.canonical_clinical_text(text)
        if not key or key in seen:
            continue
        seen.add(key)
        per_date[date_label] = per_date.get(date_label, 0) + 1
        if family_key:
            per_date_family[family_key] = per_date_family.get(family_key, 0) + 1
        combined.append(text.rstrip("；; "))
    combined.sort(key=lambda item: item[:16])
    return combined or [NO_EXAM_TEXT]


def split_transfer_exam_record(text):
    value = re.sub(r"\s+", " ", text or "").strip()
    if not value:
        return []
    problem_re = re.compile(
        r"(?:^|(?<=[：:。；;]))\s*(\d{1,2})[.、]\s*"
        r"([\u4e00-\u9fffA-Za-z][^：:；;。\n]{1,79})[：:]"
    )
    matches = list(problem_re.finditer(value))
    if not matches:
        return [archive.truncate_clinical_text(value, 1000)]
    lines = []
    prefix = value[:matches[0].start()].strip(" ；;")
    if prefix:
        lines.append(archive.truncate_clinical_text(prefix, 1000))
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(value)
        lines.append(f"{match.group(1)}. {match.group(2).strip()}：")
        detail = value[match.end():end].strip(" ；;")
        if detail:
            lines.extend(summ._split_generated_text(detail, 1000))
    return lines


def build_transfer_exam_section_lines(post_rows, exam_lines, nearest=None, vitals=None):
    vitals = vitals or [
        line for line in summ.build_boundary_vitals(post_rows).splitlines() if line.strip()
    ]
    nearest = nearest or summ.build_nearest_transfer_out_exam(post_rows)
    return (
        vitals
        + [
            "转入/转出时问诊、查体及关键检验摘要：",
            "转出时最近记录：",
        ]
        + split_transfer_exam_record(nearest)
        + [EXAM_LABEL]
        + list(exam_lines or [NO_EXAM_TEXT])
    )


def _section_lines_after_heading(doc, heading_text):
    body = doc.element.body
    children = list(body)
    start = None
    for index, child in enumerate(children):
        if child.tag == summ.P_TAG and _para_text(child).strip() == heading_text:
            start = index
            break
    if start is None:
        return []
    lines = []
    for child in children[start + 1:]:
        if _is_heading2(child, doc) or _is_heading1(child, doc):
            break
        if child.tag == summ.P_TAG:
            text = _para_text(child).strip()
            if text:
                lines.append(text)
    return lines


def has_order_list_numbering(doc):
    in_orders = False
    for paragraph in doc.paragraphs:
        text = paragraph.text.strip()
        style_name = (paragraph.style.name or "").casefold()
        if text == "医嘱/执行记录":
            in_orders = True
            continue
        if in_orders and style_name.startswith("heading"):
            in_orders = False
        if not in_orders:
            continue
        p_pr = paragraph._p.pPr
        style_id = paragraph.style.style_id if paragraph.style is not None else ""
        if style_id == "ListNumber" or (p_pr is not None and p_pr.numPr is not None):
            return True
    return False


def is_completed_document(path):
    if not path.exists():
        return False
    try:
        doc = Document(str(path))
        post_lines = _section_lines_after_heading(doc, POST_TRANSFER_LABEL)
        if not any(line.startswith(TREND_LABEL) for line in post_lines):
            return False
        exam_index = next(
            (index for index, paragraph in enumerate(doc.paragraphs)
             if paragraph.text.strip() == EXAM_LABEL),
            None,
        )
        if exam_index is None:
            return False
        exam_lines = []
        for paragraph in doc.paragraphs[exam_index + 1:]:
            if (paragraph.style.name or "").casefold().startswith("heading"):
                break
            if paragraph.text.strip():
                exam_lines.append(paragraph.text.strip())
        if not exam_lines:
            return False
        if not (
            any(EXAM_LINE_RE.match(line) for line in exam_lines)
            or NO_EXAM_TEXT in exam_lines
        ):
            return False
        return not has_order_list_numbering(doc)
    except Exception:
        return False


def find_exam_results_label(doc):
    body = doc.element.body
    for i, child in enumerate(body):
        if (
            child.tag == summ.P_TAG
            and _para_text(child).strip().startswith(EXAM_LABEL)
        ):
            return i
    return None


def find_transfer_section_heading(doc):
    body = doc.element.body
    for i, child in enumerate(body):
        if (
            child.tag == summ.P_TAG
            and _para_text(child).strip()
            == "转入科室的问诊、体检及重要检查结果"
        ):
            return i
    return None


def replace_exam_results(doc, content_lines):
    body = doc.element.body
    start = find_exam_results_label(doc)
    if start is None:
        section = find_transfer_section_heading(doc)
        if section is None:
            return False
        children = list(body)
        end = len(children)
        for child in children[section + 1:]:
            if _is_heading2(child, doc) or _is_heading1(child, doc):
                end = children.index(child)
                break
        insert_at = end
        include_label = True
    else:
        children = list(body)
        end = len(children)
        for child in children[start + 1:]:
            if _is_heading2(child, doc) or _is_heading1(child, doc):
                end = children.index(child)
                break
        for child in children[start + 1:end]:
            body.remove(child)
        insert_at = body.index(children[start]) + 1
        include_label = False
    new_elements = []
    if include_label:
        new_elements.append(archive.add_para(doc, EXAM_LABEL, size=9.5, after=4)._element)
    for line in content_lines:
        text = (line or "").strip()
        if not text:
            continue
        new_elements.append(archive.add_para(doc, text, size=9.5, after=4)._element)
    body = doc.element.body
    for element in new_elements:
        body.remove(element)
    for offset, element in enumerate(new_elements):
        body.insert(insert_at + offset, element)
    return True


def replace_transfer_exam_section(doc, content_lines):
    body = doc.element.body
    start = find_transfer_section_heading(doc)
    if start is None:
        return False
    children = list(body)
    end = len(children)
    for index in range(start + 1, len(children)):
        child = children[index]
        if _is_heading2(child, doc) or _is_heading1(child, doc):
            end = index
            break
    for child in children[start + 1:end]:
        body.remove(child)
    new_elements = [
        archive.add_para(doc, line.strip(), size=9.5, after=4)._element
        for line in content_lines
        if (line or "").strip()
    ]
    for element in new_elements:
        body.remove(element)
    insert_at = body.index(children[start]) + 1
    for offset, element in enumerate(new_elements):
        body.insert(insert_at + offset, element)
    return True


def assemble_section(daily_lines, trend_text):
    lines = [ln.strip() for ln in daily_lines if ln.strip()]
    trend = (trend_text or "").strip()
    if trend:
        if not trend.startswith(TREND_LABEL):
            trend = TREND_LABEL + trend
        lines.append(trend)
    return "\n".join(lines)


def call_llm_robust(client, config, messages, retries=4):
    max_tokens = config.get("max_tokens", DEFAULT_MAX_TOKENS)
    last_error = None
    for attempt in range(1, retries + 1):
        try:
            response = client.chat.completions.create(
                model=config["model"],
                messages=messages,
                temperature=0.3,
                max_tokens=max_tokens,
            )
            choices = getattr(response, "choices", None) or []
            if not choices:
                raise ValueError("empty choices in response")
            raw = (choices[0].message.content or "").strip()
            if raw:
                return raw
            last_error = ValueError("empty content after generation")
        except Exception as exc:
            last_error = exc
            if summ._is_context_length_error(exc):
                raise summ.ContextLengthError(
                    "模型上下文长度不足；请降低 max_input_chars 或 max_tokens 后重试"
                ) from exc
            status_code = getattr(exc, "status_code", None)
            if (
                isinstance(status_code, int)
                and 400 <= status_code < 500
                and status_code != 429
            ):
                raise
        time.sleep(2 ** attempt)
    raise last_error


def build_daily_messages(digest):
    return [
        {"role": "system", "content": DAILY_PROMPT},
        {
            "role": "user",
            "content": (
                "以下是患者转入ICU以来按住院日整理的每日档案"
                "（医嘱/执行明细已略去）。请据此生成「转入后病情」逐日要点：\n\n"
                + digest
            ),
        },
    ]


def build_trend_messages(daily_lines):
    return [
        {"role": "system", "content": TREND_PROMPT},
        {
            "role": "user",
            "content": (
                "以下是「转入后病情」逐日要点，请据此写“病情发展趋势：”段落：\n\n"
                + "\n".join(daily_lines)
            ),
        },
    ]


def build_exam_messages(digest):
    return [
        {"role": "system", "content": EXAM_PROMPT},
        {
            "role": "user",
            "content": (
                "以下是患者转入ICU以来按住院日整理的每日档案"
                "（医嘱/执行明细已略去）。请据此列出「重要检查结果」的"
                "检查/检验条目：\n\n"
                + digest
            ),
        },
    ]


def process_one(
    client,
    config,
    docx_path,
    out_path,
    pre_rows,
    post_rows,
    overwrite,
    use_local=False,
):
    if not overwrite and is_completed_document(out_path):
        return "skipped_existing"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    shutil.copy2(str(docx_path), str(tmp_path))
    try:
        doc = Document(str(tmp_path))
        if find_post_transfer_heading(doc) is None:
            tmp_path.unlink()
            return "no_post_transfer_section"
        pid = docx_path.name.split("_")[0]
        if not post_rows and not use_local:
            tmp_path.unlink()
            return "no_post_rows"
        if use_local:
            digest = build_digest_from_document(doc)
            existing_vitals = extract_existing_vitals(doc)
            existing_exam_lines = extract_existing_exam_lines(doc)
            nearest_exam = (
                extract_existing_nearest_transfer_exam(doc)
                or build_nearest_from_digest(digest)
            )
            daily_lines = build_local_daily_lines(digest, post_rows)
        else:
            daily_text = archive.build_daily_text_summary(pid, pre_rows, post_rows)
            condensed = strip_medication_sections(daily_text)
            digest = summ.truncate_daily_text(
                condensed, config.get("max_input_chars", DEFAULT_MAX_INPUT_CHARS)
            )
            nearest_exam = None
            daily_raw = call_llm_robust(client, config, build_daily_messages(digest))
            daily_lines = normalize_daily_lines(daily_raw)
        digest_dates = [date_label for date_label, _ in daily_digest_blocks(digest)]
        if not daily_lines and not (use_local and not digest_dates):
            raise ValueError("未生成任何逐日条目")
        if daily_lines:
            coverage_rows = post_rows or [
                {"date": date_label} for date_label in digest_dates
            ]
            validate_daily_date_coverage(daily_lines, coverage_rows)
        trend_raw = (
            build_local_trend(daily_lines, post_rows)
            if use_local
            else call_llm_robust(client, config, build_trend_messages(daily_lines))
        )
        section = assemble_section(daily_lines, trend_raw)
        content_lines = [ln for ln in section.split("\n") if ln.strip()]
        if not replace_post_transfer_section(doc, content_lines):
            raise ValueError("未找到「转入后病情」标题")
        if use_local:
            exam_lines = build_local_exam_lines(post_rows, digest)
            if not post_rows:
                merged_exam_lines = []
                seen_exam_lines = set()
                for line in existing_exam_lines + exam_lines:
                    if line == NO_EXAM_TEXT:
                        continue
                    key = archive.canonical_clinical_text(line)
                    if key and key not in seen_exam_lines:
                        seen_exam_lines.add(key)
                        merged_exam_lines.append(line)
                exam_lines = merged_exam_lines or [NO_EXAM_TEXT]
        else:
            exam_raw = call_llm_robust(client, config, build_exam_messages(digest))
            exam_lines = normalize_exam_lines(exam_raw)
        if not exam_lines:
            exam_lines = [NO_EXAM_TEXT]
        transfer_exam_lines = build_transfer_exam_section_lines(
            post_rows,
            exam_lines,
            nearest=nearest_exam,
            vitals=(existing_vitals if use_local and not post_rows else None),
        )
        if not replace_transfer_exam_section(doc, transfer_exam_lines):
            raise ValueError("未找到「转入科室的问诊、体检及重要检查结果」")
        tidy.strip_order_list_numbering(doc)
        doc.save(str(tmp_path))
        os.replace(str(tmp_path), str(out_path))
        return "updated"
    except Exception as exc:
        if tmp_path.exists():
            tmp_path.unlink()
        return f"failed: {exc}"


def discover_patients(source_root):
    source_root = Path(source_root)
    tasks = []
    for sub in ("带入科前记录", "不带入科前记录"):
        subdir = source_root / sub
        if not subdir.is_dir():
            continue
        for docx in sorted(subdir.glob("*.docx")):
            tasks.append((sub, docx))
    return tasks


def main():
    parser = argparse.ArgumentParser(
        description="Regenerate the 转入后病情 section (per-day key points + trend)."
    )
    parser.add_argument("source_root")
    parser.add_argument("--output-root", default=None)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--patient-id", action="append", default=None)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--max-tokens", type=int, default=None)
    parser.add_argument("--max-input-chars", type=int, default=None)
    parser.add_argument(
        "--local",
        action="store_true",
        help="Use deterministic local summarization without calling the configured API.",
    )
    args = parser.parse_args()

    config = (
        {
            "model": "local-deterministic",
            "max_tokens": DEFAULT_MAX_TOKENS,
            "max_input_chars": DEFAULT_MAX_INPUT_CHARS,
        }
        if args.local
        else load_config()
    )
    if args.model:
        config["model"] = args.model
    if args.max_tokens is not None:
        config["max_tokens"] = summ._positive_int(
            args.max_tokens, DEFAULT_MAX_TOKENS, "max_tokens"
        )
    if args.max_input_chars is not None:
        config["max_input_chars"] = summ._positive_int(
            args.max_input_chars, DEFAULT_MAX_INPUT_CHARS, "max_input_chars"
        )

    source_root = Path(args.source_root)
    output_root = Path(args.output_root) if args.output_root else source_root
    tasks = discover_patients(source_root)
    if args.patient_id:
        wanted = set(args.patient_id)
        tasks = [t for t in tasks if any(pid in t[1].name for pid in wanted)]
    if args.limit:
        tasks = tasks[: args.limit]

    print(
        f"source={source_root} tasks={len(tasks)} output={output_root} "
        f"workers={args.workers} model={config['model']} "
        f"max_tokens={config['max_tokens']} "
        f"max_input_chars={config['max_input_chars']} overwrite={args.overwrite}"
    )

    pre_map = {} if args.local else archive.load_all_rows(archive.PRE_FILE)
    post_map = archive.load_all_rows(archive.POST_FILE)

    if not args.local and OpenAI is None:
        raise SystemExit("非本地模式需要安装 openai SDK")
    client = (
        None
        if args.local
        else OpenAI(base_url=config["base_url"], api_key=config["api_key"])
    )

    statuses = []
    counter = {"updated": 0, "skipped": 0, "failed": 0}
    executor_class = ProcessPoolExecutor if args.local else ThreadPoolExecutor
    with executor_class(max_workers=max(1, int(args.workers or 1))) as executor:
        futures = {}
        for sub, docx in tasks:
            pid = docx.name.split("_")[0]
            out_path = output_root / sub / docx.name
            futures[
                executor.submit(
                    process_one,
                    client,
                    config,
                    docx,
                    out_path,
                    pre_map.get(pid, []),
                    post_map.get(pid, []),
                    args.overwrite,
                    args.local,
                )
            ] = (sub, docx)
        for future in as_completed(futures):
            sub, docx = futures[future]
            status = future.result()
            pid = docx.name.split("_")[0]
            statuses.append((pid, docx.name, status))
            if status == "updated":
                counter["updated"] += 1
            elif status == "skipped_existing":
                counter["skipped"] += 1
            else:
                counter["failed"] += 1
                print(f"  failed: {pid} {status}")
            total = sum(counter.values())
            if total % 20 == 0 or total == len(tasks):
                print(
                    f"progress {total}/{len(tasks)} updated={counter['updated']} "
                    f"skipped={counter['skipped']} failed={counter['failed']}",
                    flush=True,
                )

    output_root.mkdir(parents=True, exist_ok=True)
    report_path = output_root / "post_transfer_report.csv"
    with report_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["patient_id", "file", "status"])
        writer.writerows(statuses)

    print(
        f"\nDone. updated={counter['updated']} skipped={counter['skipped']} "
        f"failed={counter['failed']} report={report_path}"
    )


if __name__ == "__main__":
    main()

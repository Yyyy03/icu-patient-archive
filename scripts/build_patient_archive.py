import argparse
import datetime as dt
import csv
import math
import re
from concurrent.futures import ProcessPoolExecutor, as_completed
from functools import lru_cache
from pathlib import Path

import openpyxl
from docx import Document
from docx.enum.section import WD_ORIENT
from docx.enum.table import WD_TABLE_ALIGNMENT, WD_CELL_VERTICAL_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Mm, Pt, RGBColor


WORKSPACE = Path.cwd()
PRE_FILE = WORKSPACE / "pre_patient_info (2).xlsx"
POST_FILE = WORKSPACE / "patient_info.xlsx"
OUTPUT_DIR = WORKSPACE / "output" / "patient_archives"

BODY_FONT = "SimSun"
HEAD_FONT = "Microsoft YaHei"
TITLE_COLOR = RGBColor(31, 78, 121)
MUTED = RGBColor(96, 108, 126)
LIGHT_BLUE = "E8EEF5"
LIGHT_GRAY = "F4F6F9"
BORDER = "CCD6E0"


def norm(value):
    if value is None:
        return ""
    if isinstance(value, dt.datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, dt.date):
        return value.strftime("%Y-%m-%d")
    text = str(value).replace("\x00", "").strip()
    if text.lower() in {"null", "none"}:
        return ""
    return text


def clean_label_text(text, label=None):
    text = norm(text)
    if not text:
        return ""
    text = re.sub(r"^\s*null\s+", "", text, flags=re.IGNORECASE)
    text = re.sub(r"^\s*#+\s*", "", text)
    if label:
        text = re.sub(rf"^{re.escape(label)}\s*[:：]?", "", text).strip()
    text = re.sub(r"^记录时间[：:]\s*\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\s*", "", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[^\n。！？；;]*知情同意书[^\n。！？；;]*[。！？；;]?", "", text)
    text = re.sub(r"null", "", text, flags=re.IGNORECASE)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def load_rows(path, patient_id):
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb.active
    headers = [norm(c) for c in next(ws.iter_rows(min_row=1, max_row=1, values_only=True))]
    pid_index = headers.index("patient_id")
    rows = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        if norm(row[pid_index]) == patient_id:
            rows.append({headers[i]: norm(row[i]) if i < len(row) else "" for i in range(len(headers))})
    wb.close()
    return rows


def load_all_rows(path):
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb.active
    headers = [norm(c) for c in next(ws.iter_rows(min_row=1, max_row=1, values_only=True))]
    pid_index = headers.index("patient_id")
    grouped = {}
    for row in ws.iter_rows(min_row=2, values_only=True):
        patient_id = norm(row[pid_index])
        if not patient_id:
            continue
        grouped.setdefault(patient_id, []).append(
            {headers[i]: norm(row[i]) if i < len(row) else "" for i in range(len(headers))}
        )
    wb.close()
    return grouped


DAY_MERGE_LONG_FIELDS = (
    "doctor_advice",
    "operation_record",
    "inspection_visit",
    "checkout",
    "monitor",
    "llm_day_summary",
    "instrument_test",
    "examine",
    "surgery_record",
)

PRE_CONTENT_FIELDS = (
    "pre_summary",
    "pre_exams",
    "pre_check",
    "pre_surgery_record",
    "pre_pathological_record",
)
PRE_FIELD_LABELS = {
    "pre_exams": ("检查", "入科前检查"),
    "pre_check": ("检验", "入科前检验"),
    "pre_surgery_record": ("手术记录", "入科前手术记录"),
    "pre_pathological_record": ("病理记录", "入科前病理记录"),
}
PRE_EMPTY_SUMMARY_RE = re.compile(
    r"^(?:无|未见)(?:相关|有效)?检验[、，,/]检查[、，,/]手术(?:及|和|、)病理记录[。.]?$"
)


def _merge_text_values(values, separator="\n"):
    """Deduplicate exact and contained long-text copies while preserving content."""
    kept = []
    normalized = []
    for value in values:
        text = norm(value)
        if not text:
            continue
        key = re.sub(r"\s+", "", text).lower()
        if not key:
            continue
        if any(key == existing or key in existing for existing in normalized):
            continue
        contained = [idx for idx, existing in enumerate(normalized) if existing in key]
        for idx in reversed(contained):
            del kept[idx]
            del normalized[idx]
        kept.append(text)
        normalized.append(key)
    return separator.join(kept)


def clean_pre_content(value, field):
    text = clean_label_text(value)
    for label in PRE_FIELD_LABELS.get(field, ()):
        text = re.sub(rf"^(?:#+\s*)?{re.escape(label)}\s*[:：]?\s*", "", text).strip()
    if text in {"", "-", "无", "未记录", "未见记录"}:
        return ""
    return text


def is_empty_pre_summary(value):
    text = re.sub(r"\s+", "", clean_label_text(value))
    return not text or bool(PRE_EMPTY_SUMMARY_RE.fullmatch(text))


def clean_pre_summary_for_display(value, max_chars=900):
    text = clean_label_text(value)
    text = text.replace("**", "")
    text = re.sub(r"#+\s*", "", text)
    text = re.sub(r"^\s*关键信息总结\s*", "", text)
    text = re.sub(r"(?m)^\s*-\s*", "；", text)
    text = re.sub(r"([：:；。])\s*-\s*", r"\1", text)
    text = re.sub(r"\s+-\s+", "；", text)
    text = re.sub(r"；{2,}", "；", text)
    text = re.sub(r"\s+", " ", text).strip(" ；")
    return truncate_clinical_text(text, max_chars)


def merge_pre_rows(pre_rows):
    """Collapse duplicate pre-admission source rows into one display group."""
    if not pre_rows:
        return None
    merged = {
        "patient_id": next(
            (row.get("patient_id", "") for row in pre_rows if row.get("patient_id")),
            "",
        ),
        "_source_row_count": len(pre_rows),
        "_source_info_ids": [
            value
            for value in dict.fromkeys(row.get("pre_info_id", "") for row in pre_rows)
            if value
        ],
    }
    for field in PRE_CONTENT_FIELDS:
        values = [clean_pre_content(row.get(field, ""), field) for row in pre_rows]
        if field == "pre_summary":
            effective_summaries = [value for value in values if not is_empty_pre_summary(value)]
            if effective_summaries:
                # Source summaries are often several near-identical LLM drafts.
                # Keep the most complete one; detailed source fields below retain
                # any distinct clinical facts.
                merged[field] = clean_pre_summary_for_display(
                    max(effective_summaries, key=lambda value: (len(value), value))
                )
            else:
                merged[field] = _merge_text_values(values)
        else:
            merged[field] = _merge_text_values(values)
    merged["_has_effective_content"] = any(
        merged.get(field)
        for field in PRE_CONTENT_FIELDS
        if field != "pre_summary"
    ) or not is_empty_pre_summary(merged.get("pre_summary", ""))
    return merged


def merge_post_rows_by_date(post_rows):
    """Merge multiple source rows for the same patient/calendar day."""
    groups = {}
    order = []
    for row_index, row in enumerate(sorted(post_rows, key=lambda r: r.get("date", ""))):
        calendar_date = row.get("date", "")[:10]
        group_key = calendar_date or f"__undated_{row_index}"
        if group_key not in groups:
            groups[group_key] = []
            order.append(group_key)
        groups[group_key].append(row)

    merged_rows = []
    for group_key in order:
        rows = groups[group_key]
        all_keys = set().union(*(row.keys() for row in rows))
        merged = {}
        for key in all_keys:
            values = [row.get(key, "") for row in rows]
            if key in DAY_MERGE_LONG_FIELDS:
                merged[key] = _merge_text_values(values)
            elif key == "info_id":
                merged[key] = "、".join(dict.fromkeys(value for value in values if value))
            elif key == "date":
                merged[key] = next((value for value in values if value), "")
            else:
                nonempty = [value for value in values if value]
                merged[key] = max(nonempty, key=len) if nonempty else ""
        merged["_source_row_count"] = len(rows)
        merged["_source_info_ids"] = [
            value for value in dict.fromkeys(row.get("info_id", "") for row in rows) if value
        ]
        merged_rows.append(merged)
    return merged_rows


def extract_patient_master(post_rows, pre_rows, patient_id):
    text = ""
    for row in sorted(post_rows, key=lambda r: r.get("date", "")):
        if row.get("patient_info"):
            text = row["patient_info"]
    fields = {"patient_id": patient_id, "住院号": patient_id}
    patterns = {
        "姓名": r"姓名[:：]\s*([^，,\s]+)",
        "性别": r"性别[:：]\s*([^，,\s]+)",
        "年龄": r"年龄[:：]\s*([^，,\s]+)",
        "身高": r"身高[:：]\s*([^，,\s]+)",
        "体重": r"体重[:：]\s*([^，,\s]+)",
        "理想体重": r"理想体重[:：]\s*([^，,\s]+)",
        "床位号": r"床位号[:：]\s*([^，,\s]+)",
        "病区": r"病区[:：]\s*([^，,\s]+)",
        "住院号": r"住院号[:：]\s*([A-Za-z0-9]+)",
        "出科时间": r"出科时间[:：]\s*([0-9]{4}-[0-9]{2}-[0-9]{2}\s+[0-9]{2}:[0-9]{2}:[0-9]{2})",
        "出科类型": r"出科类型[:：]\s*([^，,\s]+)",
    }
    for key, pat in patterns.items():
        match = re.search(pat, text)
        if match:
            fields[key] = match.group(1).strip()
    dates = [r.get("date", "")[:10] for r in post_rows if r.get("date")]
    if dates:
        fields["建档日期范围"] = f"{min(dates)} 至 {max(dates)}"
    fields["入科前记录数"] = str(len(pre_rows))
    fields["入科前合并组数"] = str(1 if pre_rows else 0)
    fields["入科后原始记录数"] = str(len(post_rows))
    fields["入科后每日记录数"] = str(len(set(dates)))
    return fields


def split_records(text):
    text = clean_label_text(text)
    if not text:
        return []
    text = re.sub(r"^医嘱\s*[:：]?", "", text)
    parts = [p.strip(" ;；\n\t") for p in re.split(r"[;；]\s*", text) if p.strip(" ;；\n\t")]
    return parts


def filter_records_by_mmdd(records, date_label):
    if not date_label or len(date_label) < 10:
        return records
    mmdd = date_label[5:10]
    dated = [record for record in records if re.search(r"\d{2}-\d{2}\s+\d{2}:\d{2}", record)]
    if not dated:
        return records
    filtered = [record for record in records if mmdd in record]
    return filtered or records


ORDER_LAB_OR_EXAM_KEYWORDS = (
    "测定",
    "检验",
    "血常规",
    "血气分析",
    "心肌酶",
    "D-二聚体",
    "培养",
    "涂片",
    "纤溶功能",
    "肝功能",
    "肾功能",
    "电解质",
    "病毒八项",
    "凝血",
    "尿常规",
    "便常规",
    "尿液分析",
    "尿沉渣",
    "生化全套",
    "CT",
    "MRI",
    "磁共振",
    "彩超",
    "心电图",
    "超声",
    "X线",
    "胸片",
)

ORDER_SUPPLY_OR_CHARGE_KEYWORDS = (
    "加收",
    "一次性",
    "注射器",
    "采血管",
    "采血针",
    "采集针",
    "采血器",
    "穿刺包",
    "导管包",
    "监测套装",
    "呼吸回路",
    "冲洗管路",
    "加压袋",
    "输液器",
    "连接管",
    "吸痰管",
    "及附件",
    "全硅胶胃管",
)

ORDER_ROUTE_KEYWORDS = (
    "泵入",
    "静推",
    "静滴",
    "局部注射",
    "局部麻醉",
    "肌注",
    "皮下注射",
    "静脉注射",
    "口服",
    "胃管内注入",
    "肠管内注入",
    "肛入",
    "外用",
    "雾化",
)

ORDER_NURSING_KEYWORDS = (
    "气管切开护理",
    "气管切开术后护理",
    "气管切开处局部换药",
    "持续声门下吸引",
    "气道持续加温加湿",
    "吸痰护理",
    "更换气管切开管",
)


STRUCTURED_CLINICAL_RECORD_RE = re.compile(
    r"^(?P<category>.+?)-(?P<timestamp>\d{4}[/-]\d{2}[/-]\d{2}\s+\d{2}:\d{2}:\d{2})"
    r"(?P<title>[^:：\n]*?)[:：](?P<value>.*)$"
)

NULL_RECORD_RE = re.compile(r"^(?:null|none|nan|未记录|无|[-—_/\\]+)[。；;，,\s]*$", re.IGNORECASE)
DATE_ONLY_RE = re.compile(
    r"^(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{4}年\d{1,2}月\d{1,2}日)"
    r"(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?[。；;，,\s]*$"
)
ENCODED_BINARY_PREFIXES = (
    "JVBER",  # Base64-encoded PDF
    "%PDF-",
    "UEsDB",  # Base64-encoded ZIP/Office package
    "iVBOR",  # Base64-encoded PNG
    "/9j/",  # Base64-encoded JPEG
    "R0lGOD",  # Base64-encoded GIF
    "data:application/pdf;base64",
)
METADATA_ONLY_RE = re.compile(
    r"^(?:男|女|ICU|CCU|EICU|\d+(?:\.\d+)?岁|\d+(?:\.\d+)?|[A-Za-z]?\d{8,}[A-Za-z0-9]?)"
    r"[。；;，,\s]*$",
    re.IGNORECASE,
)

CLINICAL_KEYWORDS = (
    "患者",
    "诊断",
    "病情",
    "病危",
    "危重",
    "神志",
    "意识",
    "昏迷",
    "瞳孔",
    "生命体征",
    "血压",
    "心率",
    "血氧",
    "氧合",
    "呼吸",
    "气道",
    "气管",
    "感染",
    "肺炎",
    "休克",
    "出血",
    "脑疝",
    "水肿",
    "发热",
    "疼痛",
    "引流",
    "抢救",
    "手术",
    "术后",
    "治疗",
    "给予",
    "泵入",
    "静滴",
    "复查",
    "检查",
    "CT",
    "MRI",
    "转入",
    "转出",
    "拔管",
    "插管",
    "死亡",
    "好转",
    "恶化",
    "风险",
)

CATEGORY_PRIORITY = {
    "病程记录": 400,
    "手术相关记录": 190,
    "会诊记录": 160,
    "讨论相关": 140,
    "入院记录": 80,
}

TITLE_PRIORITY_KEYWORDS = {
    "抢救": 150,
    "死亡": 150,
    "转入": 130,
    "转出": 130,
    "手术": 120,
    "术后": 110,
    "首次病程": 110,
    "危急值": 100,
    "有创诊疗": 100,
    "阶段小结": 90,
    "查房": 80,
    "日常病程": 70,
}


@lru_cache(maxsize=96)
def parse_structured_clinical_records(raw_text):
    """Parse the line-oriented records embedded in ``operation_record``."""
    text = norm(raw_text).replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"^\s*#+\s*", "", text).strip()
    if not text:
        return []
    records = []
    current = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = STRUCTURED_CLINICAL_RECORD_RE.match(line)
        if match:
            current = {
                "category": match.group("category").strip(),
                "timestamp": match.group("timestamp").replace("/", "-"),
                "title": match.group("title").strip(),
                "value": match.group("value").strip(),
            }
            records.append(current)
        elif current is not None:
            current["value"] = f"{current['value']}\n{line}".strip()
    return records


def index_operation_records_by_calendar_date(post_rows):
    """Index structured clinical records once by their actual calendar date.

    Most records use their own record timestamp. Surgery records are assigned
    by the embedded operation start time so an after-midnight charting time
    does not move the surgery away from the day on which it began.
    """
    grouped = {}
    fallback_by_date = {}
    for row in post_rows:
        raw_text = row.get("operation_record", "")
        records = parse_structured_clinical_records(raw_text)
        if not records:
            source_date = row.get("date", "")[:10]
            if source_date and norm(raw_text).strip():
                fallback_by_date.setdefault(source_date, []).append(norm(raw_text).strip())
            continue
        for record in records:
            if record["category"] == "知情同意书":
                continue
            key = (record["category"], record["timestamp"], record["title"])
            group = grouped.setdefault(
                key,
                {
                    "category": record["category"],
                    "timestamp": record["timestamp"],
                    "title": record["title"],
                    "values": [],
                    "seen": set(),
                },
            )
            value = clean_label_text(record["value"])
            value_key = canonical_clinical_text(value)
            if value_key in group["seen"]:
                continue
            group["seen"].add(value_key)
            group["values"].append(value)

    lines_by_date = {}
    for group in grouped.values():
        target_date = group["timestamp"][:10]
        if "手术记录" in group["title"]:
            embedded_times = sorted(
                {
                    match.replace("/", "-")
                    for value in group["values"]
                    for match in re.findall(
                        r"\d{4}[-/]\d{2}[-/]\d{2}\s+\d{2}:\d{2}",
                        value,
                    )
                }
            )
            if len(embedded_times) >= 2:
                target_date = embedded_times[0][:10]
        for value in group["values"]:
            single_line_value = re.sub(r"\s+", " ", value).strip()
            lines_by_date.setdefault(target_date, []).append(
                (
                    group["timestamp"],
                    f"{group['category']}-{group['timestamp']}"
                    f"{group['title']}:{single_line_value}",
                )
            )

    indexed = {}
    all_dates = set(lines_by_date) | set(fallback_by_date)
    for date_label in all_dates:
        structured_lines = [
            line
            for _, line in sorted(
                lines_by_date.get(date_label, []),
                key=lambda item: (item[0], item[1]),
            )
        ]
        indexed[date_label] = "\n".join(
            structured_lines + fallback_by_date.get(date_label, [])
        )
    return indexed


def clean_order_item(item):
    """Remove procurement/vendor labels while retaining the clinical order."""
    item = clean_label_text(item)
    item = re.sub(r"^[*#]+\s*", "", item).strip()
    item = re.sub(r"^请\s*", "", item)
    while re.match(r"^[（(][^()（）]{1,20}[）)]\s*", item):
        item = re.sub(r"^[（(][^()（）]{1,20}[）)]\s*", "", item, count=1).strip()
    item = re.sub(
        r"[（(][^()（）]*(?:含配件|洁瑞|益心达|Becton|Portex|石家庄|石四药|华兰)[^()（）]*[）)]",
        "",
        item,
        flags=re.IGNORECASE,
    )
    item = re.sub(r"[（(][^()（）]*[A-Za-z]\d+[^()（）]*[）)]", "", item)
    item = item.replace("科科会诊", "科会诊")
    item = re.sub(r"(支气管肺泡灌洗|支气管镜检查)费", r"\1", item)
    item = re.sub(
        r"((?:注射液|口服溶液))\d+(?:\.\d+)?ml\s+(\d+(?:\.\d+)?(?:ml|mg|g|u|iu))",
        r"\1 \2",
        item,
        flags=re.IGNORECASE,
    )
    item = re.sub(
        r"(?i)(\d+(?:\.\d+)?\s*(?:mg|g|ml|μg|ug|iu|u))\s+\1\b",
        r"\1",
        item,
    )
    item = re.sub(r"\s+1(?:\.0+)?$", "", item)
    item = re.sub(r"\s+", " ", item).strip(" ；;。")
    return item


def is_order_noise(item):
    """Return True for charges, consumables, sampling and duplicated test orders."""
    if not item:
        return True
    if any(keyword in item for keyword in ORDER_LAB_OR_EXAM_KEYWORDS):
        return True
    if any(keyword in item for keyword in ORDER_SUPPLY_OR_CHARGE_KEYWORDS):
        return True
    if re.fullmatch(
        r"(?:静脉注射|静脉采血|动脉采血|动脉加压注射(?:[（(]?动脉采血[）)]?)?|"
        r"鼻饲管置管注药|保留肠管|静脉输液)\s*[\d.]*",
        item,
    ):
        return True
    if re.match(r"灭菌注射用水", item):
        return True
    common_fluid = re.match(
        r"(?:0\.9%氯化钠|5%葡萄糖)注射液\s+(\d+(?:\.\d+)?)ml\s+(?:静滴|泵入|冲洗)$",
        item,
    )
    if common_fluid and ("冲洗" in item or float(common_fluid.group(1)) <= 100):
        return True
    if re.fullmatch(r"灌肠\s*\d+(?:\.\d+)?", item):
        return True
    return False


def order_identity(item):
    """Build a clinical identity used to collapse duplicate orders."""
    identity = item.lower()
    identity = re.sub(r"[（(][^()（）]*[）)]", "", identity)
    identity = re.sub(r"\d+(?:\.\d+)?\s*(?:mg|g|ml|μg|ug|iu|u|%)", "", identity, flags=re.IGNORECASE)
    identity = re.sub(
        r"(?:中/长链脂肪乳注射液|注射用|注射液|口服溶液|浓溶液|中/长链脂肪乳)",
        "",
        identity,
    )
    identity = re.sub(
        r"(?:持续)?(?:静脉)?(?:泵入|静推|静滴|局部注射|局部麻醉|肌注|皮下注射|口服|肠管内注入|胃管内注入|肛入|外用|雾化)",
        "",
        identity,
    )
    identity = re.sub(r"^(?:重酒石酸|盐酸|硫酸)", "", identity)
    identity = re.sub(r"[\s，,。；;：:*#%％/+-]+", "", identity)
    return identity or canonical_clinical_text(item)


def order_detail_score(item):
    has_dose = bool(re.search(r"\d+(?:\.\d+)?\s*(?:mg|g|ml|μg|ug|iu|u|%)", item, flags=re.IGNORECASE))
    has_route = any(keyword in item for keyword in ORDER_ROUTE_KEYWORDS)
    return int(has_dose) * 30 + int(has_route) * 20 + min(len(item), 80)


def deduplicate_clinical_orders(raw_text, date_label):
    records = filter_records_by_mmdd(split_records(raw_text), date_label)
    deduplicated = {}
    order = []
    for raw_item in records:
        item = clean_order_item(raw_item)
        if is_order_noise(item):
            continue
        identity = order_identity(item)
        if identity not in deduplicated:
            deduplicated[identity] = item
            order.append(identity)
        elif order_detail_score(item) > order_detail_score(deduplicated[identity]):
            deduplicated[identity] = item
    return [deduplicated[identity] for identity in order]


def _extract_drug_name(term):
    term = re.sub(r"\d+(?:\.\d+)?\s*[%％]?", "", term)
    term = re.sub(r"(?:注射用|注射液|口服溶液|浓溶液)", "", term)
    return term.strip(" +、，,；;。")


def _record_in_order_window(timestamp, date_label):
    """Return whether a timestamp belongs to the requested calendar day."""
    try:
        stamp = dt.datetime.fromisoformat(timestamp)
        start = dt.datetime.fromisoformat(date_label[:10])
    except (TypeError, ValueError):
        return not date_label or timestamp[:10] == date_label[:10]
    return stamp.date() == start.date()


def _format_timeline_timestamp(timestamp, date_label):
    if timestamp[:10] == date_label[:10]:
        return timestamp[11:16]
    return timestamp[5:10] + " " + timestamp[11:16]


def extract_timed_treatment_events(raw_text, date_label):
    """Extract only execution times supported by an operative/procedure record."""
    groups = {}
    for record in parse_structured_clinical_records(raw_text):
        if record["category"] == "知情同意书":
            continue
        if not any(keyword in record["title"] for keyword in ("有创诊疗", "手术记录", "操作记录")):
            continue
        # A surgery may be entered after midnight even though it started on the
        # previous calendar day. Defer date assignment until its embedded
        # start/end times have been inspected.
        if "手术记录" not in record["title"] and not _record_in_order_window(record["timestamp"], date_label):
            continue
        key = (record["timestamp"], record["title"])
        groups.setdefault(key, []).append(clean_label_text(record["value"]))

    events = []
    for (timestamp, title), values in groups.items():
        raw_values = list(values)
        values = [
            value
            for value in values
            if value and not NULL_RECORD_RE.fullmatch(value) and not DATE_ONLY_RE.fullmatch(value) and not METADATA_ONLY_RE.fullmatch(value)
        ]
        procedure_candidates = [
            value.rstrip("。；; ")
            for value in values
            if "术" in value
            and 3 <= len(value) <= 60
            and not any(noise in value for noise in ("术中", "术后", "手术风险", "手术日期"))
        ]
        if not procedure_candidates:
            continue
        procedure = min(procedure_candidates, key=len)
        narrative = max(values, key=len, default="")
        details = []
        drug_terms = []

        sedation = re.search(r"(?:静脉)?镇痛镇静\s*[（(]([^）)]+)[）)]", narrative)
        if sedation:
            drugs = [_extract_drug_name(term) for term in re.split(r"[+、，,]", sedation.group(1))]
            drugs = [drug for drug in drugs if drug]
            if drugs:
                details.append(f"术中镇痛镇静：{'、'.join(drugs)}")
                drug_terms.extend(drugs)

        local_anesthesia = re.search(
            r"(\d+(?:\.\d+)?\s*[%％])\s*([\u4e00-\u9fff]{2,16}?)(?:注射液)?\s*局麻",
            narrative,
        )
        if local_anesthesia:
            local_drug = f"{local_anesthesia.group(1).replace('％', '%')}{local_anesthesia.group(2)}"
            details.append(f"局部麻醉：{local_drug}")
            drug_terms.append(_extract_drug_name(local_anesthesia.group(2)))

        embedded_times = sorted(
            {
                match.replace("/", "-")
                for value in raw_values
                for match in re.findall(r"\d{4}[-/]\d{2}[-/]\d{2}\s+\d{2}:\d{2}", value)
            }
        )
        time_label = None
        sort_timestamp = timestamp
        if "手术记录" in title and len(embedded_times) >= 2:
            first_time = embedded_times[0]
            last_time = embedded_times[-1]
            if not _record_in_order_window(first_time + ":00", date_label):
                continue
            time_label = f"{first_time[5:10]} {first_time[11:16]}-{last_time[5:10]} {last_time[11:16]}"
            sort_timestamp = first_time + ":00"
        elif not _record_in_order_window(timestamp, date_label):
            continue

        text = procedure
        if details:
            text += "；" + "；".join(details)
        text += f"（操作记录时间：{title}）"
        events.append(
            {
                "timestamp": timestamp,
                "sort_timestamp": sort_timestamp,
                "time_label": time_label,
                "text": text,
                "procedure": procedure,
                "drug_terms": drug_terms,
            }
        )
    deduplicated = {}
    for event in events:
        event_key = (
            event.get("time_label") or event["timestamp"][:16],
            "手术" if "手术记录" in event["text"] else event["procedure"],
        )
        existing = deduplicated.get(event_key)
        if existing is None or len(event["text"]) > len(existing["text"]):
            deduplicated[event_key] = event
    return sorted(
        deduplicated.values(),
        key=lambda event: event.get("sort_timestamp", event["timestamp"]),
    )


def extract_timed_medication_events(raw_text, date_label, orders, max_events=3):
    """Extract concise medication actions from timed transfer/rescue notes.

    These timestamps are explicitly labelled as clinical-note times rather than
    nursing administration times.
    """
    aliases = []
    for item in orders:
        if not (
            any(route in item for route in ORDER_ROUTE_KEYWORDS)
            or any(form in item for form in ("注射液", "注射用", "片", "胶囊", "栓", "口服溶液"))
        ):
            continue
        alias = order_identity(item)
        if len(alias) >= 2 and alias not in aliases:
            aliases.append(alias)
    if not aliases:
        return []

    groups = {}
    for record in parse_structured_clinical_records(raw_text):
        if record["category"] == "知情同意书":
            continue
        if not _record_in_order_window(record["timestamp"], date_label):
            continue
        if not any(keyword in record["title"] for keyword in ("抢救", "转入", "术后首次病程", "危急值")):
            continue
        key = (record["timestamp"], record["title"])
        groups.setdefault(key, []).append(clean_label_text(record["value"]))

    events = []
    seen_contents = set()
    action_keywords = ("给予", "予以", "泵入", "增至", "静推", "静滴", "注射", "镇痛镇静", "抗感染", "抗癫痫")
    for (timestamp, title), values in sorted(groups.items()):
        usable_values = [
            value
            for value in values
            if value and not NULL_RECORD_RE.fullmatch(value) and not DATE_ONLY_RE.fullmatch(value)
        ]
        narrative = "\n".join(usable_values)
        if not narrative:
            continue
        selected_sentences = []
        matched_aliases = []
        for sentence in re.split(r"[\n。；;]+", narrative):
            sentence = re.sub(r"^\s*\d+[.、．]\s*", "", sentence).strip(" ；;，,")
            if not sentence or not any(keyword in sentence for keyword in action_keywords):
                continue
            compact_sentence = canonical_clinical_text(sentence)
            sentence_aliases = [alias for alias in aliases if alias in compact_sentence]
            if not sentence_aliases:
                continue
            selected_sentences.append(truncate_clinical_text(sentence, 150))
            for alias in sentence_aliases:
                if alias not in matched_aliases:
                    matched_aliases.append(alias)
            if len(selected_sentences) >= 2:
                break
        if not selected_sentences:
            continue
        content = truncate_clinical_text("；".join(selected_sentences), 250)
        signature = canonical_clinical_text(content)
        if signature in seen_contents:
            continue
        seen_contents.add(signature)
        embedded_times = sorted(
            {
                match.replace("/", "-")
                for value in values
                for match in re.findall(r"\d{4}[-/]\d{2}[-/]\d{2}\s+\d{2}:\d{2}", value)
                if _record_in_order_window(match.replace("/", "-") + ":00", date_label)
            }
        )
        time_label = None
        sort_timestamp = timestamp
        if "抢救" in title:
            record_minute = timestamp[:16]
            event_times = [value for value in embedded_times if value != record_minute]
            if len(event_times) >= 2:
                first_time = event_times[0]
                last_time = event_times[-1]
                if first_time[:10] == last_time[:10]:
                    date_prefix = "" if first_time[:10] == date_label[:10] else first_time[5:10] + " "
                    time_label = f"{date_prefix}{first_time[11:16]}-{last_time[11:16]}"
                    sort_timestamp = first_time + ":00"
        events.append(
            {
                "timestamp": timestamp,
                "sort_timestamp": sort_timestamp,
                "time_label": time_label,
                "text": f"{title}：{content}（病程记录时间）",
                "procedure": "",
                "drug_terms": matched_aliases,
            }
        )
        if len(events) >= max_events:
            break
    return events


def order_matches_timed_event(item, event):
    item_identity = order_identity(item)
    if any(
        term
        and (
            term in item
            or term == item_identity
            or term in item_identity
            or item_identity in term
        )
        for term in event["drug_terms"]
    ):
        return True
    procedure = event["procedure"]
    if "抢救" in event["text"] and "抢救" in item:
        return True
    if not procedure:
        return False
    if "气管" in procedure and "气管" in item and any(keyword in item for keyword in ("切开", "插管", "导管")):
        return True
    if "肺泡灌洗" in procedure and "肺泡灌洗" in item:
        return True
    if "支气管镜" in procedure and "支气管镜" in item:
        return True
    if "置管" in procedure and "置管" in item:
        return True
    compact_procedure = re.sub(r"[\s。；;，,：:（）()]+", "", procedure).rstrip("术")
    compact_item = re.sub(r"[\s。；;，,：:（）()]+", "", item).rstrip("术")
    return len(compact_procedure) >= 5 and (
        compact_procedure in compact_item or compact_item in compact_procedure
    )


def chunk_order_items(items, max_chars=320):
    chunks = []
    current = []
    current_length = 0
    for item in items:
        added = len(item) + (1 if current else 0)
        if current and current_length + added > max_chars:
            chunks.append("；".join(current))
            current = []
            current_length = 0
        current.append(item)
        current_length += len(item) + (1 if len(current) > 1 else 0)
    if current:
        chunks.append("；".join(current))
    return chunks


def _compact_group_label(label, items, detail_rules):
    details = []
    for detail, keywords in detail_rules:
        if any(any(keyword in item for keyword in keywords) for item in items):
            details.append(detail)
    return f"{label}（{'、'.join(details)}）" if details else label


def compact_other_treatment_orders(items, has_timed_rescue=False):
    """Collapse dozens of routine ICU orders into a few auditable categories."""
    groups = {
        "airway": [],
        "monitoring": [],
        "tubes": [],
        "nursing": [],
        "rehab": [],
    }
    remaining = []
    for item in items:
        if "抢救" in item and has_timed_rescue:
            continue
        if any(keyword in item for keyword in ("支气管", "肺复张", "呼吸机", "氧气吸入", "吸痰", "气管", "声门下", "气道")):
            groups["airway"].append(item)
        elif any(keyword in item for keyword in ("中心静脉压", "动脉内压力", "血流动力学", "BIS", "心电监测", "指脉氧", "神志瞳孔", "呼吸功能检测")):
            groups["monitoring"].append(item)
        elif any(keyword in item for keyword in ("置管", "导管", "引流管", "尿管", "胃管", "胃肠减压")):
            groups["tubes"].append(item)
        elif any(keyword in item for keyword in ("ICU护理", "重症监护", "病危", "压力性损伤", "洗必泰", "保护性约束", "出入量", "每小时尿量", "营养", "禁食")):
            groups["nursing"].append(item)
        elif any(keyword in item for keyword in ("康复", "踝泵", "训练", "被动运动")):
            groups["rehab"].append(item)
        else:
            remaining.append(item)

    compacted = []
    if groups["airway"]:
        compacted.append(
            _compact_group_label(
                "呼吸支持与气道治疗",
                groups["airway"],
                (
                    ("机械通气/吸氧", ("呼吸机", "氧气吸入")),
                    ("支气管镜及肺泡灌洗", ("支气管镜", "肺泡灌洗")),
                    ("肺复张", ("肺复张",)),
                    ("吸痰与气道护理", ("吸痰", "气管", "声门下", "气道")),
                ),
            )
        )
    if groups["monitoring"]:
        compacted.append(
            _compact_group_label(
                "循环及神经监测",
                groups["monitoring"],
                (
                    ("CVP/动脉压", ("中心静脉压", "动脉内压力", "血流动力学")),
                    ("BIS", ("BIS",)),
                    ("心电/血氧", ("心电监测", "指脉氧")),
                    ("神志瞳孔", ("神志瞳孔",)),
                ),
            )
        )
    if groups["tubes"]:
        compacted.append(
            _compact_group_label(
                "导管与引流护理",
                groups["tubes"],
                (
                    ("动静脉置管", ("桡动脉", "颈内静脉", "深静脉", "动脉")),
                    ("引流管护理", ("引流管",)),
                    ("胃管/胃肠减压", ("胃管", "胃肠减压")),
                    ("尿管", ("尿管",)),
                ),
            )
        )
    if groups["nursing"]:
        compacted.append(
            _compact_group_label(
                "ICU综合护理",
                groups["nursing"],
                (
                    ("出入量/尿量记录", ("出入量", "每小时尿量")),
                    ("营养管理", ("营养", "禁食")),
                    ("压力性损伤预防", ("压力性损伤",)),
                    ("清洁与安全护理", ("洗必泰", "保护性约束")),
                ),
            )
        )
    if groups["rehab"]:
        compacted.append(
            _compact_group_label(
                "康复与活动",
                groups["rehab"],
                (("床旁康复/肢体训练", ("康复", "踝泵", "训练", "被动运动")),),
            )
        )
    compacted.extend(remaining)
    return compacted


def build_daily_order_timeline(
    doctor_advice,
    operation_record,
    date_label,
    timed_order_source=None,
    suppress_timed_events=None,
):
    """Return concise, chronologically labelled treatment/execution groups."""
    orders = deduplicate_clinical_orders(doctor_advice, date_label)
    if isinstance(timed_order_source, (list, tuple)):
        timed_alias_orders = list(timed_order_source)
    else:
        timed_alias_orders = deduplicate_clinical_orders(
            timed_order_source if timed_order_source is not None else doctor_advice,
            date_label,
        )
    timed_events = extract_timed_treatment_events(operation_record, date_label)
    timed_events.extend(
        extract_timed_medication_events(
            operation_record,
            date_label,
            timed_alias_orders,
        )
    )
    timed_events.sort(key=lambda event: event.get("sort_timestamp", event["timestamp"]))
    matching_events = timed_events + list(suppress_timed_events or [])
    orders = [
        item
        for item in orders
        if not any(order_matches_timed_event(item, event) for event in matching_events)
    ]

    pump_orders = []
    single_dose_orders = []
    other_orders = []
    airway_nursing = []
    for item in orders:
        if any(keyword in item for keyword in ORDER_NURSING_KEYWORDS):
            airway_nursing.append(item)
        elif "泵入" in item or "持续静脉" in item:
            pump_orders.append(item)
        elif any(keyword in item for keyword in ("置管", "会诊", "监测", "护理", "治疗", "手术")):
            other_orders.append(item)
        elif any(keyword in item for keyword in ORDER_ROUTE_KEYWORDS):
            single_dose_orders.append(item)
        else:
            other_orders.append(item)

    if airway_nursing:
        other_orders.append("气管切开及气道护理（吸痰、局部换药、声门下吸引、加温加湿）")
    other_orders = compact_other_treatment_orders(
        other_orders,
        has_timed_rescue=any("抢救" in event["text"] for event in timed_events),
    )

    timeline = [
        f"{event.get('time_label') or _format_timeline_timestamp(event['timestamp'], date_label)}｜{event['text']}"
        for event in timed_events
    ]
    for label, items in (
        ("当日持续/泵入（具体时间未记录）", pump_orders),
        ("当日单次给药（具体时间未记录）", single_dose_orders),
        ("当日其他治疗（具体时间未记录）", other_orders),
    ):
        for index, chunk in enumerate(chunk_order_items(items), 1):
            continued = "（续）" if index > 1 else ""
            timeline.append(f"{label}{continued}｜{chunk}")
    return timeline


def summarize_order_timeline(timeline):
    timed_count = sum("｜" in item and not item.startswith("当日") for item in timeline)
    untimed_count = len(timeline) - timed_count
    if not timeline:
        return "未见记录"
    timed_text = f"带时间记录 {timed_count} 个" if timed_count else "无带时间记录"
    return f"{timed_text}；归并后当日医嘱 {untimed_count} 组"


def is_noise_clinical_value(value, title=""):
    value = clean_label_text(value)
    if not value or NULL_RECORD_RE.fullmatch(value) or is_encoded_binary_payload(value):
        return True
    if DATE_ONLY_RE.fullmatch(value) or METADATA_ONLY_RE.fullmatch(value):
        return True
    compact_value = re.sub(r"\s+", "", value).strip("。；;，,：:")
    compact_title = re.sub(r"\s+", "", title).strip("。；;，,：:")
    if compact_value and compact_value == compact_title:
        return True
    if len(compact_value) < 8 and not any(keyword in value for keyword in CLINICAL_KEYWORDS):
        return True
    return False


def is_encoded_binary_payload(value):
    text = norm(value).strip()
    compact = re.sub(r"\s+", "", text)
    if not compact:
        return False
    lowered = compact.lower()
    if any(
        lowered.startswith(prefix.lower()) or prefix.lower() in lowered[:80]
        for prefix in ENCODED_BINARY_PREFIXES
    ):
        return True
    long_base64 = re.search(r"[A-Za-z0-9+/=]{160,}", compact)
    return bool(long_base64 and len(long_base64.group(0)) >= len(compact) * 0.7)


def canonical_clinical_text(value):
    value = clean_label_text(value)
    return re.sub(r"[\s。；;，,：:]+", "", value).lower()


def clinical_value_score(value):
    keyword_hits = sum(1 for keyword in CLINICAL_KEYWORDS if keyword in value)
    return min(len(value), 220) + min(keyword_hits, 8) * 22


def truncate_clinical_text(text, limit):
    text = clean_label_text(text).replace("\n", " ")
    text = re.sub(r"([。！？；])\1+", r"\1", text)
    if len(text) <= limit:
        return text
    minimum = max(60, int(limit * 0.55))
    cut = max(text.rfind(mark, minimum, limit) for mark in ("。", "；", ";", "，", ","))
    if cut >= minimum:
        return text[: cut + 1].strip()
    return text[: max(1, limit - 1)].rstrip("，,；;。 ") + "…"


def _split_numbered_round_sections(text):
    text = norm(text).replace("\r\n", "\n").replace("\r", "\n")
    matches = list(re.finditer(r"(?m)^\s*\d+\s*[.、．]\s*", text))
    if not matches:
        return [text.strip()] if text.strip() else []
    sections = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        section = text[match.end() : end].strip()
        if section:
            sections.append(section)
    return sections


def _round_section_summary(section, limit=95):
    section = re.sub(r"\s+", " ", section).strip(" ；;。")
    if not section:
        return ""
    if "：" in section:
        title, content = section.split("：", 1)
    elif ":" in section:
        title, content = section.split(":", 1)
    else:
        title, content = "", section
    raw_title = title.strip()
    if any(keyword in raw_title for keyword in ("硬膜下出血", "脑疝", "脑水肿", "颅内血肿", "外伤性脑损伤")):
        title = "颅脑损伤术后"
    elif "心律失常" in raw_title or "室性期前收缩" in raw_title:
        title = "心律失常"
    elif "神经源性休克" in raw_title:
        title = "神经源性休克"
    elif "肺炎" in raw_title or "肺部感染" in raw_title or "呼吸衰竭" in raw_title:
        title = "吸入性肺炎/呼吸衰竭"
    elif "VTE" in raw_title.upper() or "血栓" in raw_title:
        title = "下肢静脉血栓"
    elif "其他" in raw_title:
        title = "营养及其他"
    else:
        title = truncate_clinical_text(raw_title, 28) if raw_title else ""
    content = content.strip()
    facts = []

    def add_fact(value):
        value = clean_label_text(value).strip("，,；;。 ")
        if value and value not in facts:
            facts.append(value)

    if title == "颅脑损伤术后":
        state = re.search(r"(?:患者)?神志\s*([^，；。]{1,12})", content)
        gcs = re.search(r"GCS评分\s*([^，；。]{1,15})", content, flags=re.IGNORECASE)
        left_pupil = re.search(r"左侧瞳孔\s*([0-9.]+\s*mm)", content, flags=re.IGNORECASE)
        right_pupil = re.search(r"右侧瞳孔\s*([0-9.]+\s*mm)", content, flags=re.IGNORECASE)
        if state:
            add_fact(f"神志{state.group(1)}")
        if gcs:
            add_fact(f"GCS {gcs.group(1).strip()}")
        if left_pupil and right_pupil:
            add_fact(f"双瞳{left_pupil.group(1).replace(' ', '')}")
        if "对光反射迟钝" in content:
            add_fact("对光反射迟钝")
        if "镇痛镇静" in content:
            add_fact("继续镇痛镇静")
        if "丙戊酸钠" in content:
            add_fact("丙戊酸钠抗癫痫")
        if "甘油果糖" in content:
            add_fact("甘油果糖脱水降颅压")
    elif title == "心律失常":
        if "室性早搏" in content or "室性期前收缩" in content:
            add_fact("频发室性早搏")
        if "低钾" in content or "低镁" in content:
            add_fact("伴低钾/低镁")
        if "恢复正常" in content or "窦性心律" in content:
            add_fact("补钾镁后恢复窦律")
    elif title == "神经源性休克":
        norepinephrine = re.search(r"去甲肾上腺素\s*([0-9.\-–—]+\s*[μu]g/min)", content, flags=re.IGNORECASE)
        map_value = re.search(r"MAP\s*([0-9.\-–—]+\s*mmHg)", content, flags=re.IGNORECASE)
        if norepinephrine:
            add_fact(f"去甲肾上腺素{norepinephrine.group(1).replace(' ', '')}泵入")
        if map_value:
            add_fact(f"MAP {map_value.group(1).replace(' ', '')}")
        if "四肢暖" in content:
            add_fact("外周灌注尚可")
    elif title == "吸入性肺炎/呼吸衰竭":
        if "呼吸机" in content:
            add_fact("机械通气")
        fio2 = re.search(r"FiO2\s*([0-9.]+%)", content, flags=re.IGNORECASE)
        oxygenation = re.search(r"氧合指数\s*[:：]?\s*([0-9.]+\s*mmHg)", content, flags=re.IGNORECASE)
        culture = re.search(r"(?:培养回报|痰培养提示)([^，；。]{2,24})", content)
        if fio2:
            add_fact(f"FiO2 {fio2.group(1)}")
        if oxygenation:
            add_fact(f"氧合指数{oxygenation.group(1).replace(' ', '')}")
        if culture:
            add_fact(f"培养提示{culture.group(1).strip()}")
        if "哌拉西林他唑巴坦" in content:
            # Keep the source's treatment status, including stopped/withheld drugs.
            treatment = re.search(r"[^，；。\n]*哌拉西林他唑巴坦[^，；。\n]*", content)
            if treatment:
                add_fact(treatment.group(0).strip())
        if "气管切开术" in content:
            add_fact("拟行气管切开术")
    elif title == "下肢静脉血栓":
        if "右下肢肌间静脉血栓" in content and "左下肢肌间静脉血栓" in content:
            add_fact("双下肢肌间静脉血栓")
        elif "肌间静脉血栓" in content:
            add_fact("肌间静脉血栓")
        if "暂时未予抗凝" in content or "暂未予抗凝" in content:
            add_fact("脑出血术后暂未抗凝")
    elif title == "营养及其他":
        if "肠内营养" in content or "鼻饲" in content:
            add_fact("已行肠内营养")
        albumin = re.search(r"白蛋白\s*[:：]?\s*([0-9.]+\s*g/L)", content, flags=re.IGNORECASE)
        if albumin:
            add_fact(f"白蛋白{albumin.group(1).replace(' ', '')}")
        if "补充白蛋白" in content:
            add_fact("予补充白蛋白")

    summary = "，".join(facts)
    if not summary:
        summary = truncate_clinical_text(content, max(40, limit - len(title) - 1))
    summary = truncate_clinical_text(summary, max(40, limit - len(title) - 1))
    return f"{title}：{summary}" if title else summary


def _round_plan_summary(plan_text, limit=175):
    plan_text = clean_label_text(plan_text)
    plan_text = re.sub(r"^主要问题如下\s*[:：]?", "", plan_text).strip()
    if not plan_text:
        return ""
    # Extract source clauses rather than inventing a treatment from a keyword.
    # E.g. postoperative sedation does not imply intracranial-pressure therapy,
    # and mentioning withheld nutrition/anticoagulation must preserve negation.
    sections = re.split(r"(?<=[：。])\s*\d+\s*[.、．]\s*", plan_text)
    action_keywords = ("继续", "维持", "监测", "复查", "加强", "暂未", "评估", "关注", "调整", "更换", "联系", "予以", "予")
    selected = []
    seen = set()
    for section in sections:
        section = section.strip()
        if not section:
            continue
        content = re.split(r"[:：]", section, maxsplit=1)[-1]
        clauses = [clause.strip() for clause in re.split(r"[。；;]+", content) if clause.strip()]
        direct_actions = [
            clause
            for clause in clauses
            if re.sub(r"^患者", "", clause).startswith(
                ("继续", "维持", "监测", "复查", "加强", "暂未", "评估", "关注", "调整", "更换", "联系", "已联系", "动态")
            )
        ]
        actions = [clause for clause in clauses if any(keyword in clause for keyword in action_keywords)]
        candidate = "；".join((direct_actions or actions or clauses)[:2])
        candidate = re.sub(r"^患者", "", candidate)
        candidate = truncate_clinical_text(candidate, 58)
        canonical = canonical_clinical_text(candidate)
        if not candidate or canonical in seen:
            continue
        seen.add(canonical)
        selected.append(candidate)
        if len(selected) >= 4:
            break
    return truncate_clinical_text("；".join(selected), limit)


@lru_cache(maxsize=128)
def _summarize_round_narrative(narrative, max_chars=560):
    narrative = clean_label_text(narrative)
    narrative = re.sub(r"^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}[。；;\s]*", "", narrative)
    narrative = re.sub(r"^患者入院D?\d+天[，,]\s*入科D?\d+天[，,]\s*目前存在问题\s*[:：]?", "", narrative)
    split = re.split(r"[^。\n]{0,24}(?:主任|主治)医师查房(?:后)?示\s*[:：]?", narrative, maxsplit=1)
    problem_text = split[0].strip()
    plan_text = split[1].strip() if len(split) > 1 else ""

    sections = _split_numbered_round_sections(problem_text)
    section_summaries = []
    seen_titles = set()
    for section in sections:
        summary = _round_section_summary(section)
        if not summary:
            continue
        title = re.split(r"[:：]", summary, maxsplit=1)[0]
        title_key = canonical_clinical_text(title)
        if title_key and title_key in seen_titles:
            continue
        if title_key:
            seen_titles.add(title_key)
        section_summaries.append(summary)
        if len(section_summaries) >= 5:
            break
    problems = truncate_clinical_text("；".join(section_summaries), max_chars - 185)
    plan = _round_plan_summary(plan_text, min(175, max_chars - len(problems) - 10))
    return problems, plan


def build_daily_rounds_summary(inspection_text, operation_record, date_label, max_events=2):
    """Return distinct, concise rounds events for a day.

    Structured progress-note groups are preferred because they carry a reliable
    record timestamp. The raw rounds field is used only as a fallback.
    """
    target_date = date_label[:10].replace("/", "-") if date_label else ""
    groups = {}
    for record in parse_structured_clinical_records(operation_record):
        if "查房" not in record["title"]:
            continue
        if target_date and record["timestamp"][:10] != target_date:
            continue
        key = (record["timestamp"], record["title"])
        groups.setdefault(key, []).append(clean_label_text(record["value"]))

    events = []
    seen_record_times = set()
    seen_contents = set()
    event_by_problem = {}
    for (timestamp, title), values in sorted(groups.items()):
        embedded_times = []
        for value in values:
            embedded_times.extend(
                re.findall(r"\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}", value)
            )
        record_time = embedded_times[0] if embedded_times else timestamp[:16]
        time_key = (title, record_time)
        if time_key in seen_record_times:
            continue
        narrative_values = [
            value
            for value in values
            if value
            and not DATE_ONLY_RE.fullmatch(value)
            and not NULL_RECORD_RE.fullmatch(value)
            and not is_encoded_binary_payload(value)
        ]
        narrative = max(narrative_values, key=len, default="")
        if not narrative:
            continue
        problems, plan = _summarize_round_narrative(narrative)
        signature = canonical_clinical_text(problems + plan)
        problem_signature = canonical_clinical_text(problems)
        if not problems:
            continue
        candidate = {
            "time": record_time[11:16],
            "title": title,
            "problems": problems,
            "plan": plan,
        }
        if problem_signature in event_by_problem:
            event_index = event_by_problem[problem_signature]
            existing = events[event_index]
            if (len(plan), candidate["time"]) > (
                len(existing.get("plan", "")),
                existing["time"],
            ):
                events[event_index] = candidate
            seen_record_times.add(time_key)
            continue
        if signature in seen_contents:
            continue
        seen_record_times.add(time_key)
        seen_contents.add(signature)
        event_by_problem[problem_signature] = len(events)
        events.append(candidate)

    if events:
        events.sort(key=lambda event: event["time"])
        return events[:max_events]

    fallback = strip_empty_header(inspection_text, "查房记录")
    if not fallback or is_encoded_binary_payload(fallback):
        return []
    timestamps = re.findall(r"\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}", fallback)
    if timestamps:
        first_timestamp = timestamps[0]
        first_position = fallback.find(first_timestamp)
        second_position = fallback.find(first_timestamp, first_position + len(first_timestamp))
        if second_position > first_position:
            fallback = fallback[:second_position]
    problems, plan = _summarize_round_narrative(fallback)
    if not problems:
        return []
    return [
        {
            "time": timestamps[0][11:16] if timestamps else "时间未记录",
            "title": "查房记录",
            "problems": problems,
            "plan": plan,
        }
    ]


def summarize_record_values(values, title, limit=220):
    unique_values = []
    seen = set()
    for value in values:
        value = clean_label_text(value).replace("\n", " ")
        if is_noise_clinical_value(value, title):
            continue
        canonical = canonical_clinical_text(value)
        if not canonical or canonical in seen:
            continue
        seen.add(canonical)
        unique_values.append(value)
    if not unique_values:
        return ""

    if "抢救" in title:
        rescue_text = " ".join(unique_values)
        for patient_match in re.finditer(r"患者", rescue_text):
            preview = rescue_text[patient_match.start() : patient_match.start() + 180]
            if any(keyword in preview for keyword in ("出现", "突发", "血压", "心率", "心律", "意识", "呼吸", "术后")):
                rescue_text = rescue_text[patient_match.start() :]
                break
        rescue_end = re.search(r"抢救成功[。！？]?", rescue_text)
        if rescue_end:
            return truncate_clinical_text(rescue_text[: rescue_end.end()], limit)

    ranked = sorted(enumerate(unique_values), key=lambda item: (-clinical_value_score(item[1]), item[0]))
    selected = []
    used = 0
    for _, value in ranked:
        separator = 1 if selected else 0
        remaining = limit - used - separator
        if remaining < 30:
            break
        piece = truncate_clinical_text(value, remaining)
        if not piece:
            continue
        selected.append(piece)
        used += len(piece) + separator
    return " ".join(selected)


def record_group_score(group):
    category_score = CATEGORY_PRIORITY.get(group["category"], 50)
    title_score = sum(weight for keyword, weight in TITLE_PRIORITY_KEYWORDS.items() if keyword in group["title"])
    content_score = max((clinical_value_score(value) for value in group["values"]), default=0)
    return category_score + title_score + content_score


def build_daily_progress_summary(raw_text, date_label, max_chars=320, max_events=1):
    """Return one concise paragraph of clinically relevant events for a day.

    Consent forms are excluded completely. Empty/null and metadata-only values
    are discarded, duplicate fields are collapsed, and only records whose
    timestamp belongs to ``date_label`` are considered.
    """
    records = parse_structured_clinical_records(raw_text)
    if not records:
        fallback_lines = []
        seen = set()
        for raw_line in norm(raw_text).replace("\r\n", "\n").replace("\r", "\n").splitlines():
            raw_line = raw_line.strip()
            if (
                not raw_line
                or raw_line.startswith("知情同意书-")
                or ":null" in raw_line.lower()
                or "：null" in raw_line.lower()
            ):
                continue
            line = clean_label_text(raw_line)
            if not line or is_encoded_binary_payload(line):
                continue
            canonical = canonical_clinical_text(line)
            if canonical and canonical not in seen:
                seen.add(canonical)
                fallback_lines.append(line)
        return truncate_clinical_text(" ".join(fallback_lines), max_chars)

    target_date = date_label[:10].replace("/", "-") if date_label else ""
    filtered = []
    for record in records:
        if record["category"] == "知情同意书":
            continue
        # Rounds are rendered once in the dedicated "查房记录" section.
        # Keeping the same source group here recreates the full narrative under
        # "病程记录" and makes the daily page look duplicated.
        if "查房" in record["title"]:
            continue
        if target_date and record["timestamp"][:10] != target_date:
            continue
        if is_noise_clinical_value(record["value"], record["title"]):
            continue
        filtered.append(record)
    if not filtered:
        return ""
    has_progress_record = any(record["category"] == "病程记录" for record in filtered)

    grouped = {}
    for record in filtered:
        key = (record["category"], record["timestamp"], record["title"])
        grouped.setdefault(
            key,
            {
                "category": record["category"],
                "timestamp": record["timestamp"],
                "title": record["title"],
                "values": [],
            },
        )["values"].append(record["value"])

    candidates = []
    for group in grouped.values():
        if has_progress_record and group["category"] == "入院记录":
            continue
        unique_values = []
        group_seen = set()
        for value in group["values"]:
            canonical = canonical_clinical_text(value)
            if not canonical or canonical in group_seen:
                continue
            group_seen.add(canonical)
            unique_values.append(value)
        group["values"] = unique_values
        content = summarize_record_values(group["values"], group["title"])
        if content:
            group["content"] = content
            group["score"] = record_group_score(group)
            candidates.append(group)

    selected = []
    selected_titles = set()
    selected_contents = set()
    for group in sorted(candidates, key=lambda item: (-item["score"], item["timestamp"])):
        title_key = re.sub(r"\s+", "", group["title"] or group["category"])
        content_key = canonical_clinical_text(group["content"])
        if title_key in selected_titles or content_key in selected_contents:
            continue
        selected.append(group)
        selected_titles.add(title_key)
        selected_contents.add(content_key)
        if len(selected) >= max_events:
            break
    selected.sort(key=lambda group: group["timestamp"])
    if not selected:
        return ""

    parts = []
    used = 0
    for group in selected:
        time_label = group["timestamp"][11:16]
        event_label = group["title"] or group["category"]
        prefix = f"{time_label} {event_label}："
        separator = 1 if parts else 0
        remaining = max_chars - used - separator - len(prefix)
        if remaining < 40:
            break
        content = truncate_clinical_text(group["content"], remaining)
        part = prefix + content.rstrip("；; ")
        if part[-1] not in "。！？；":
            part += "。"
        parts.append(part)
        used += len(part) + separator
    return truncate_clinical_text(" ".join(parts), max_chars)


def split_long_text(text, chunk=900):
    text = clean_label_text(text)
    if not text:
        return []
    if len(text) <= chunk:
        return [text]
    pieces = []
    start = 0
    while start < len(text):
        end = min(start + chunk, len(text))
        if end < len(text):
            cut_candidates = [text.rfind("。", start, end), text.rfind("；", start, end), text.rfind(";", start, end), text.rfind("\n", start, end)]
            cut = max(cut_candidates)
            if cut > start + 250:
                end = cut + 1
        pieces.append(text[start:end].strip())
        start = end
    return [p for p in pieces if p]


@lru_cache(maxsize=96)
def parse_lab_groups(raw_text):
    text = clean_label_text(raw_text, "检验")
    text = text.replace("###检验:", "").replace("###检验：", "")
    parts = [p.strip() for p in re.split(r"[;；]\s*", text) if p.strip()]
    groups = []
    current = None
    group_pat = re.compile(r"^(?P<name>.+?)\s+(?P<time>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\s+(?P<sample>[^:：;；]{1,30})[:：](?P<item>.*)$")
    for part in parts:
        match = group_pat.match(part)
        if match:
            current = {
                "name": match.group("name").strip(),
                "time": match.group("time").strip(),
                "sample": match.group("sample").strip(),
                "items": [],
            }
            groups.append(current)
            rest = match.group("item").strip()
            if rest:
                current["items"].append(rest)
        elif current is not None:
            current["items"].append(part)
    return groups


def index_lab_groups_by_calendar_date(post_rows):
    """Collect and deduplicate lab groups by their actual report timestamp."""
    groups_by_date = {}
    seen = set()
    for row in post_rows:
        source_date = row.get("date", "")[:10]
        for group in parse_lab_groups(row.get("checkout", "")):
            group_date = group.get("time", "")[:10] or source_date
            signature = (
                group.get("time", ""),
                canonical_clinical_text(group.get("name", "")),
                canonical_clinical_text(group.get("sample", "")),
                tuple(canonical_clinical_text(item) for item in group.get("items", [])),
            )
            if signature in seen:
                continue
            seen.add(signature)
            groups_by_date.setdefault(group_date, []).append(group)
    for groups in groups_by_date.values():
        groups.sort(key=lambda group: group.get("time", ""))
    return groups_by_date


STATUS_RE = re.compile(r"(高危急|低危急|危急|高|低|阳性|弱阳性|异常)")
NUMBER_RE = re.compile(r"([<>]?-?\d+(?:\.\d+)?)")
LAB_VALUE_NUMBER_RE = re.compile(r"(?<![A-Za-z])([<>]?-?\d+(?:\.\d+)?)")


def item_name_value_status(item):
    item = item.strip(" ;；")
    status_match = None
    for match in STATUS_RE.finditer(item):
        status_match = match
    if not status_match:
        return None
    status = status_match.group(1)
    before_status = item[: status_match.start()].strip()
    num_match = LAB_VALUE_NUMBER_RE.search(before_status)
    if num_match:
        name = before_status[: num_match.start()].strip(" *:：")
        value = before_status[num_match.start():].strip()
        number = float(num_match.group(1).replace("<", "").replace(">", ""))
    else:
        pieces = before_status.rsplit(" ", 1)
        name = pieces[0].strip(" *:：") if pieces else before_status
        value = pieces[-1] if len(pieces) > 1 else before_status
        number = None
    if not name:
        name = item[: status_match.start()].strip(" *:：")
    return {"name": name, "value": value, "status": status, "raw": item, "number": number}


def lab_measurement_key(name, value, sample="", test_name=""):
    """Only compare the same specimen, assay and unit; never merge by name alone."""
    unit = re.sub(r"^[<>≤≥]?\s*-?\d+(?:\.\d+)?\s*", "", value).strip()
    return tuple(canonical_clinical_text(v) for v in (name, sample, test_name, unit))


def abnormal_lab_groups(groups, history):
    rows = []
    for group in groups:
        abnormal_items = []
        for item in group["items"]:
            parsed = item_name_value_status(item)
            if parsed and "正常" not in parsed["raw"]:
                parsed["sample"] = group.get("sample", "")
                parsed["test_name"] = group.get("name", "")
                key = lab_measurement_key(
                    parsed["name"], parsed["value"], parsed["sample"], parsed["test_name"]
                )
                previous = history.get(key)
                if previous and parsed["number"] is not None and previous.get("number") is not None:
                    delta = parsed["number"] - previous["number"]
                    if abs(delta) < max(abs(previous["number"]) * 0.05, 0.05):
                        trend = f"较 {previous['time']} 的 {previous['value']} 基本持平"
                    elif delta > 0:
                        trend = f"较 {previous['time']} 的 {previous['value']} 升高"
                    else:
                        trend = f"较 {previous['time']} 的 {previous['value']} 下降"
                elif previous:
                    trend = f"较 {previous['time']} 的 {previous['value']} 有变化"
                else:
                    trend = "本样本内首次记录"
                parsed["trend"] = trend
                parsed["time"] = group["time"]
                abnormal_items.append(parsed)
                history[key] = {"time": group["time"], "value": parsed["value"], "number": parsed["number"]}
        if abnormal_items:
            rows.append({**group, "abnormal_items": abnormal_items})
    return rows


def abnormal_labs(raw_text, history):
    return abnormal_lab_groups(parse_lab_groups(raw_text), history)


LAB_FOCUS_KEYWORDS = (
    ("乳酸", 92),
    ("Lac", 92),
    ("pH", 90),
    ("氧合指数", 90),
    ("氧分压", 88),
    ("二氧化碳分压", 88),
    ("pCO2", 88),
    ("钾", 86),
    ("钠", 86),
    ("钙", 80),
    ("氯", 78),
    ("肌酐", 88),
    ("尿素", 84),
    ("肾小球滤过", 84),
    ("白细胞计数", 86),
    ("C反应蛋白", 88),
    ("CRP", 88),
    ("降钙素原", 90),
    ("PCT", 90),
    ("血红蛋白", 88),
    ("红细胞比积", 76),
    ("血小板计数", 86),
    ("纤维蛋白原", 90),
    ("D-二聚体", 86),
    ("凝血酶原", 82),
    ("INR", 84),
    ("肌钙蛋白", 92),
    ("肌酸激酶同工酶", 88),
    ("BNP", 88),
    ("白蛋白", 82),
    ("胆红素", 80),
    ("转氨酶", 80),
    ("葡萄糖", 78),
    ("血糖", 78),
)
LAB_MINOR_KEYWORDS = (
    "分布宽度",
    "平均红细胞",
    "大型血小板",
    "血小板压积",
    "嗜酸性",
    "嗜碱性",
    "单核细胞",
    "中性粒细胞/淋巴细胞",
)
LAB_LLM_KEYWORDS = (
    "检验",
    "实验室",
    "提示",
    "血气",
    "贫血",
    "感染指标",
    "白细胞",
    "C反应蛋白",
    "CRP",
    "降钙素原",
    "PCT",
    "血红蛋白",
    "血小板",
    "凝血",
    "D-二聚体",
    "纤维蛋白原",
    "肌酐",
    "尿素",
    "肾功能",
    "肝功能",
    "白蛋白",
    "电解质",
    "低钾",
    "高钾",
    "低钠",
    "高钠",
    "乳酸",
    "氧分压",
)
MONITOR_LLM_KEYWORDS = (
    "生命体征",
    "血压",
    "心率",
    "体温",
    "发热",
    "血氧",
    "呼吸机",
    "机械通气",
    "吸氧",
    "尿量",
    "引流",
    "神志",
    "瞳孔",
    "GCS",
    "监测",
)


def extract_llm_focus(summary, keywords, max_sentences=2, max_chars=260):
    """Extract only topic-relevant sentences from an existing source LLM summary."""
    text = clean_label_text(summary)
    if not text:
        return ""
    sentences = [
        sentence.strip()
        for sentence in re.split(r"(?<=[。！？；])\s*|\n+", text)
        if sentence.strip()
    ]
    selected = []
    seen = set()
    for sentence in sentences:
        if not any(keyword.lower() in sentence.lower() for keyword in keywords):
            continue
        key = canonical_clinical_text(sentence)
        if not key or key in seen:
            continue
        seen.add(key)
        selected.append(sentence)
        if len(selected) >= max_sentences:
            break
    return truncate_clinical_text(" ".join(selected), max_chars)


def lab_item_priority(name, status, occurrence_count=1):
    score = 10
    if "危急" in status:
        score += 120
    elif status in {"阳性", "弱阳性"}:
        score += 45
    for keyword, keyword_score in LAB_FOCUS_KEYWORDS:
        if keyword.lower() in name.lower():
            score = max(score, keyword_score)
    if any(keyword in name for keyword in LAB_MINOR_KEYWORDS):
        score -= 45
    if any(keyword in name for keyword in ("（测定）", "（计算）", "(测定)", "(计算)", "TC")):
        score -= 8
    if "氧分压" in name and "氧合指数" not in name and status == "高":
        score -= 18
    if occurrence_count > 1:
        score += 8
    return score


def canonical_lab_item_alias(name):
    compact = canonical_clinical_text(name)
    alias_rules = (
        (("血红蛋白",), "血红蛋白"),
        (("红细胞压积", "红细胞比积"), "红细胞压积"),
        (("pHTC", "pH"), "pH"),
        (("pCO2TC", "pCO2", "二氧化碳分压"), "pCO2"),
        (("氧分压（测定）", "氧分压（体温）"), "氧分压"),
        (("葡萄糖", "血糖"), "葡萄糖"),
        (("C反应蛋白", "CRP"), "C反应蛋白"),
        (("降钙素原", "PCT"), "降钙素原"),
        (("D-二聚体", "D-Dimer"), "D-二聚体"),
    )
    for names, alias in alias_rules:
        if any(canonical_clinical_text(candidate).lower() in compact.lower() for candidate in names):
            return alias
    return compact


def summarize_abnormal_lab_items(abnormal_groups, max_items=7):
    occurrences = {}
    for group in abnormal_groups:
        for item in group["abnormal_items"]:
            if not canonical_clinical_text(item["name"]):
                continue
            item = dict(item, sample=item.get("sample", group.get("sample", "")),
                        test_name=item.get("test_name", group.get("name", "")))
            key = lab_measurement_key(item["name"], item["value"], item["sample"], item["test_name"])
            occurrences.setdefault(key, []).append(item)

    ranked = []
    for key, items in occurrences.items():
        latest = items[-1]
        ranked.append(
            (
                max(lab_item_priority(x["name"], x["status"], len(items)) for x in items),
                latest["time"],
                key,
                (canonical_lab_item_alias(latest["name"]), *key[1:]),
                items,
            )
        )
    ranked.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
    selected = []
    seen_aliases = set()
    for entry in ranked:
        alias = entry[3]
        if alias in seen_aliases:
            continue
        selected.append(entry)
        seen_aliases.add(alias)
        if len(selected) >= max_items:
            break

    summaries = []
    for _, _, _, _, items in selected:
        items = sorted(items, key=lambda item: item["time"])
        first = items[0]
        latest = items[-1]
        first_time = first["time"][11:16]
        latest_time = latest["time"][11:16]
        source = "·".join(v for v in (latest["sample"], latest["test_name"]) if v)
        label = f"{source}：{latest['name']}" if source else latest["name"]
        critical = [i for i, x in enumerate(items) if "危急" in x["status"]]
        if critical:
            indices = {0, len(items) - 1}
            numeric = [i for i in critical if items[i].get("number") is not None]
            if numeric:
                indices.add(min(numeric, key=lambda i: items[i]["number"]))
                indices.add(max(numeric, key=lambda i: items[i]["number"]))
            else:
                indices.add(critical[0])
            detail = label + " " + "→".join(
                f"{items[i]['value']}（{items[i]['time'][11:16]}，{items[i]['status']}）"
                for i in sorted(indices)
            )
        elif len(items) > 1 and first["value"] != latest["value"]:
            detail = (
                f"{label} {first['value']}→{latest['value']}"
                f"（{first_time}→{latest_time}，{latest['status']}）"
            )
        elif len(items) > 1:
            detail = (
                f"{label} {latest['value']}"
                f"（{first_time}–{latest_time}各次异常记录同值，{latest['status']}）"
            )
        else:
            detail = f"{first_time} {label} {latest['value']}（{latest['status']}）"
        # A cut in the middle of a measurement/time/status can hide a critical result.
        summaries.append(detail)
    total_aliases = len({entry[3] for entry in ranked})
    return summaries, max(0, total_aliases - len(selected))


@lru_cache(maxsize=96)
def parse_monitor(raw_text):
    text = clean_label_text(raw_text, "监测")
    text = text.replace("###监测:", "").replace("###监测：", "")
    series = []
    for part in [p.strip() for p in re.split(r"[;；]\s*", text) if p.strip()]:
        if "，" in part:
            label, rest = part.split("，", 1)
        elif "," in part:
            label, rest = part.split(",", 1)
        else:
            label, rest = part, ""
        points = []
        for token in [t.strip() for t in rest.split(",") if t.strip()]:
            m = re.match(r"(?P<time>\d{1,2}:\d{2})\s+(?P<value>.+)$", token)
            if m:
                points.append((m.group("time"), m.group("value").strip()))
        if label.strip():
            series.append({"label": label.strip(), "points": points})

    consolidated = {}
    for item in series:
        key = canonical_clinical_text(item["label"])
        if key not in consolidated:
            consolidated[key] = {"label": item["label"], "points": []}
        seen_points = set(consolidated[key]["points"])
        for point in item["points"]:
            if point not in seen_points:
                consolidated[key]["points"].append(point)
                seen_points.add(point)
    return list(consolidated.values())


def as_number(value):
    match = NUMBER_RE.search(str(value))
    if not match:
        return None
    try:
        return float(match.group(1).replace("<", "").replace(">", ""))
    except ValueError:
        return None


def monitor_findings(raw_text):
    series = parse_monitor(raw_text)
    findings = []
    for item in series:
        label = item["label"]
        points = item["points"]
        if not points:
            continue
        nums = [(t, as_number(v), v) for t, v in points]
        nums = [(t, n, v) for t, n, v in nums if n is not None]
        flagged = []
        if "体温" in label and "部位" not in label:
            flagged = [(t, v) for t, n, v in nums if n > 37.5 or n < 36]
            if flagged:
                findings.append(("体温", "体温偏高或偏低", flagged[:8]))
        elif "呼吸频率" in label:
            flagged = [(t, v) for t, n, v in nums if n > 20 or n < 8]
            if flagged:
                findings.append(("呼吸频率", "呼吸频率异常", flagged[:8]))
        elif "心率" in label or "脉搏" in label:
            flagged = [(t, v) for t, n, v in nums if n > 100 or n < 50]
            if flagged:
                findings.append((label, "心率/脉搏异常", flagged[:8]))
        elif "收缩压" in label:
            flagged = [(t, v) for t, n, v in nums if n > 140 or n < 90]
            if flagged:
                findings.append((label, "收缩压异常", flagged[:8]))
        elif "舒张压" in label:
            flagged = [(t, v) for t, n, v in nums if n > 90 or n < 60]
            if flagged:
                findings.append((label, "舒张压异常", flagged[:8]))
        elif "血氧饱和度" in label:
            flagged = [(t, v) for t, n, v in nums if n < 92]
            if flagged:
                findings.append((label, "血氧饱和度偏低", flagged[:8]))
        elif "中心静脉压" in label:
            flagged = [(t, v) for t, n, v in nums if n > 12 or n < 2]
            if flagged:
                findings.append((label, "中心静脉压异常", flagged[:8]))

        values = [v for _, v in points if v and v not in {"-", "--", "nan"}]
        if len(values) > 1:
            changes = []
            previous = values[0]
            previous_time = points[0][0]
            for time, value in points[1:]:
                if value and value != previous and value not in {"-", "--", "nan"}:
                    changes.append((previous_time, previous, time, value))
                    previous = value
                    previous_time = time
            if changes and any(key in label for key in ["呼吸/通气模式", "呼吸气道方式", "呼吸机类型", "神志状态", "光反情况"]):
                findings.append((label, "重要状态变化", changes[:5]))
    return series, findings


def _monitor_payload_summary(payload):
    if not payload:
        return ""
    if len(payload[0]) == 2:
        points = list(dict.fromkeys(payload))
        numeric = [(time, as_number(value), value) for time, value in points]
        numeric = [entry for entry in numeric if entry[1] is not None]
        if numeric:
            low = min(numeric, key=lambda entry: entry[1])
            high = max(numeric, key=lambda entry: entry[1])
            if low[1] == high[1]:
                return f"{low[0]} {low[2]}"
            return f"最低 {low[0]} {low[2]}，最高 {high[0]} {high[2]}"
        if len(points) == 1:
            return f"{points[0][0]} {points[0][1]}"
        return f"{points[0][0]} {points[0][1]}→{points[-1][0]} {points[-1][1]}"

    first = payload[0]
    last = payload[-1]
    if len(payload) == 1:
        return f"{first[0]} {first[1]}→{first[2]} {first[3]}"
    return f"{first[0]} {first[1]}→{last[2]} {last[3]}"


def summarize_monitor_findings(findings, max_items=5):
    ranked = []
    seen = set()
    for label, reason, payload in findings:
        compact_label = canonical_clinical_text(label)
        if "心率" in label or "脉搏" in label:
            alias = "心率/脉搏"
        elif "血氧饱和度" in label:
            alias = "血氧饱和度"
        elif "呼吸频率" in label:
            alias = "呼吸频率"
        elif "体温" in label and "部位" not in label:
            alias = "体温"
        elif "收缩压" in label:
            alias = "收缩压"
        elif "舒张压" in label:
            alias = "舒张压"
        elif "中心静脉压" in label:
            alias = "中心静脉压"
        else:
            alias = compact_label
        key = (alias, reason)
        if key in seen:
            continue
        seen.add(key)
        score = 50
        if "血氧" in label:
            score = 100
        elif "血压" in label or "中心静脉压" in label:
            score = 92
        elif "呼吸" in label:
            score = 88
        elif "心率" in label or "脉搏" in label:
            score = 84
        elif "体温" in label:
            score = 80
        if "重要状态变化" in reason:
            score += 15
        ranked.append((score, label, reason, payload))
    ranked.sort(key=lambda entry: entry[0], reverse=True)
    summaries = [
        f"{label}：{reason}（{_monitor_payload_summary(payload)}）"
        for _, label, reason, payload in ranked[:max_items]
    ]
    return summaries, max(0, len(ranked) - len(summaries))


def set_run_font(run, name=BODY_FONT, size=None, color=None, bold=None, italic=None):
    run.font.name = name
    run._element.rPr.rFonts.set(qn("w:ascii"), name)
    run._element.rPr.rFonts.set(qn("w:hAnsi"), name)
    run._element.rPr.rFonts.set(qn("w:eastAsia"), name)
    if size is not None:
        run.font.size = Pt(size)
    if color is not None:
        run.font.color.rgb = color
    if bold is not None:
        run.bold = bold
    if italic is not None:
        run.italic = italic


def style_paragraph(paragraph, size=10.5, color=None, before=0, after=6, line=1.15, font=BODY_FONT):
    paragraph.paragraph_format.space_before = Pt(before)
    paragraph.paragraph_format.space_after = Pt(after)
    paragraph.paragraph_format.line_spacing = line
    for run in paragraph.runs:
        set_run_font(run, font, size=size, color=color)


def add_para(doc, text="", size=10.5, bold=False, color=None, after=6, before=0, align=None, style=None, italic=False):
    paragraph = doc.add_paragraph(style=style)
    if align is not None:
        paragraph.alignment = align
    run = paragraph.add_run(text)
    set_run_font(run, BODY_FONT, size=size, color=color, bold=bold, italic=italic)
    style_paragraph(paragraph, size=size, color=color, before=before, after=after)
    return paragraph


def add_heading(doc, text, level=1):
    paragraph = doc.add_paragraph(style=f"Heading {level}")
    run = paragraph.add_run(text)
    if level == 1:
        set_run_font(run, HEAD_FONT, size=15.5, color=TITLE_COLOR, bold=True)
        paragraph.paragraph_format.space_before = Pt(14)
        paragraph.paragraph_format.space_after = Pt(8)
    elif level == 2:
        set_run_font(run, HEAD_FONT, size=12.5, color=TITLE_COLOR, bold=True)
        paragraph.paragraph_format.space_before = Pt(10)
        paragraph.paragraph_format.space_after = Pt(5)
    else:
        set_run_font(run, HEAD_FONT, size=11, color=RGBColor(31, 77, 120), bold=True)
        paragraph.paragraph_format.space_before = Pt(8)
        paragraph.paragraph_format.space_after = Pt(4)
    return paragraph


def set_cell_shading(cell, fill):
    tc_pr = cell._tc.get_or_add_tcPr()
    shd = tc_pr.find(qn("w:shd"))
    if shd is None:
        shd = OxmlElement("w:shd")
        tc_pr.append(shd)
    shd.set(qn("w:fill"), fill)


def set_cell_borders(cell, color=BORDER):
    tc = cell._tc
    tc_pr = tc.get_or_add_tcPr()
    borders = tc_pr.first_child_found_in("w:tcBorders")
    if borders is None:
        borders = OxmlElement("w:tcBorders")
        tc_pr.append(borders)
    for edge in ("top", "left", "bottom", "right"):
        tag = f"w:{edge}"
        element = borders.find(qn(tag))
        if element is None:
            element = OxmlElement(tag)
            borders.append(element)
        element.set(qn("w:val"), "single")
        element.set(qn("w:sz"), "4")
        element.set(qn("w:space"), "0")
        element.set(qn("w:color"), color)


def set_cell_margins(cell, top=80, start=120, bottom=80, end=120):
    tc = cell._tc
    tc_pr = tc.get_or_add_tcPr()
    margins = tc_pr.first_child_found_in("w:tcMar")
    if margins is None:
        margins = OxmlElement("w:tcMar")
        tc_pr.append(margins)
    for margin, value in {"top": top, "start": start, "bottom": bottom, "end": end}.items():
        node = margins.find(qn(f"w:{margin}"))
        if node is None:
            node = OxmlElement(f"w:{margin}")
            margins.append(node)
        node.set(qn("w:w"), str(value))
        node.set(qn("w:type"), "dxa")


def set_table_width(table, widths_cm):
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.autofit = False
    for row in table.rows:
        for idx, width in enumerate(widths_cm):
            cell = row.cells[idx]
            cell.width = Cm(width)
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
            set_cell_margins(cell)
            set_cell_borders(cell)


def format_table_text(table, size=9.3):
    for row in table.rows:
        for cell in row.cells:
            for paragraph in cell.paragraphs:
                paragraph.paragraph_format.space_after = Pt(0)
                paragraph.paragraph_format.line_spacing = 1.1
                for run in paragraph.runs:
                    set_run_font(run, BODY_FONT, size=size)


def add_kv_table(doc, rows, widths=(3.3, 12.7), header=None):
    if header:
        add_para(doc, header, size=9.6, bold=True, color=TITLE_COLOR, after=3)
    table = doc.add_table(rows=0, cols=2)
    set_table_width(table, list(widths))
    for label, value in rows:
        cells = table.add_row().cells
        cells[0].text = str(label)
        cells[1].text = str(value) if value else "未记录"
        set_cell_shading(cells[0], LIGHT_BLUE)
        for cell in cells:
            set_cell_margins(cell)
            set_cell_borders(cell)
    format_table_text(table)
    for row in table.rows:
        for run in row.cells[0].paragraphs[0].runs:
            set_run_font(run, BODY_FONT, size=9.3, bold=True, color=TITLE_COLOR)
    return table


def add_page_field(paragraph):
    run = paragraph.add_run()
    fld_begin = OxmlElement("w:fldChar")
    fld_begin.set(qn("w:fldCharType"), "begin")
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = " PAGE "
    fld_end = OxmlElement("w:fldChar")
    fld_end.set(qn("w:fldCharType"), "end")
    run._r.append(fld_begin)
    run._r.append(instr)
    run._r.append(fld_end)
    set_run_font(run, BODY_FONT, size=9, color=MUTED)


def configure_document(doc):
    section = doc.sections[0]
    section.orientation = WD_ORIENT.PORTRAIT
    section.page_width = Mm(210)
    section.page_height = Mm(297)
    section.top_margin = Mm(22)
    section.bottom_margin = Mm(20)
    section.left_margin = Mm(21)
    section.right_margin = Mm(21)
    section.header_distance = Mm(10)
    section.footer_distance = Mm(10)

    styles = doc.styles
    normal = styles["Normal"]
    normal.font.name = BODY_FONT
    normal._element.rPr.rFonts.set(qn("w:eastAsia"), BODY_FONT)
    normal.font.size = Pt(10.5)
    normal.paragraph_format.space_after = Pt(6)
    normal.paragraph_format.line_spacing = 1.15

    for idx, size in [(1, 15.5), (2, 12.5), (3, 11)]:
        style = styles[f"Heading {idx}"]
        style.font.name = HEAD_FONT
        style._element.rPr.rFonts.set(qn("w:eastAsia"), HEAD_FONT)
        style.font.size = Pt(size)
        style.font.bold = True
        style.font.color.rgb = TITLE_COLOR

    footer = section.footer
    footer_paragraph = footer.paragraphs[0]
    footer_paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    run = footer_paragraph.add_run("重症患者档案 - 第 ")
    set_run_font(run, BODY_FONT, size=9, color=MUTED)
    add_page_field(footer_paragraph)
    run = footer_paragraph.add_run(" 页")
    set_run_font(run, BODY_FONT, size=9, color=MUTED)


def add_title_block(doc, master):
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_before = Pt(20)
    p.paragraph_format.space_after = Pt(6)
    run = p.add_run("重症患者按天建档")
    set_run_font(run, HEAD_FONT, size=22, color=RGBColor(0, 0, 0), bold=True)
    subtitle = doc.add_paragraph()
    subtitle.alignment = WD_ALIGN_PARAGRAPH.CENTER
    subtitle.paragraph_format.space_after = Pt(14)
    run = subtitle.add_run("监测异常摘要版 - 含医生查房记录及病程记录")
    set_run_font(run, BODY_FONT, size=11, color=MUTED)
    note = doc.add_paragraph()
    note.alignment = WD_ALIGN_PARAGRAPH.CENTER
    note.paragraph_format.space_after = Pt(16)
    run = note.add_run("说明：正文按自然日归并并展示患者信息、医嘱、检验与监测重点、查房及病程记录；完整原始长字段保留在源 Excel，文末仅列追溯索引。")
    set_run_font(run, BODY_FONT, size=9.5, color=MUTED)


def add_record_list(doc, records, empty_text, limit=None):
    records = [r for r in records if r]
    if not records:
        add_para(doc, empty_text, size=10, color=MUTED, italic=True)
        return
    shown = records if limit is None else records[:limit]
    for idx, record in enumerate(shown, 1):
        p = doc.add_paragraph()
        p.paragraph_format.space_after = Pt(2)
        p.paragraph_format.line_spacing = 1.05
        run = p.add_run(record)
        set_run_font(run, BODY_FONT, size=8.8)
    if limit is not None and len(records) > limit:
        add_para(doc, f"另有 {len(records) - limit} 条记录，详见追溯附录。", size=9.2, color=MUTED, italic=True)


def add_lab_section(doc, lab_groups, history, llm_summary=""):
    abnormal = abnormal_lab_groups(lab_groups, history)
    if not abnormal:
        add_para(doc, "未见可结构化提取的异常检验项目。", size=9.6, color=MUTED, italic=True)
        return 0, 0
    total_items = sum(len(group["abnormal_items"]) for group in abnormal)
    llm_focus = extract_llm_focus(llm_summary, LAB_LLM_KEYWORDS)
    if llm_focus:
        add_para(
            doc,
            f"智能提炼（源表日摘要）：{llm_focus}",
            size=9.1,
            color=TITLE_COLOR,
            after=3,
        )

    summaries, omitted = summarize_abnormal_lab_items(abnormal)
    add_para(
        doc,
        f"结构化重点（共 {len(abnormal)} 组、{total_items} 项异常）："
        + "；".join(summaries)
        + "。",
        size=8.9,
        after=2,
    )
    if omitted:
        add_para(
            doc,
            f"另有 {omitted} 个低优先级异常指标未展开，完整结果保留在源 Excel。",
            size=8.6,
            color=MUTED,
            italic=True,
            after=2,
        )
    return len(abnormal), total_items


def format_points(points):
    return "；".join([f"{time} {value}" for time, value in points])


def add_monitor_section(doc, row):
    series, findings = monitor_findings(row.get("monitor", ""))
    if not series:
        add_para(doc, "未见监测数据。", size=9.6, color=MUTED, italic=True)
        return 0, 0
    llm_focus = extract_llm_focus(row.get("llm_day_summary", ""), MONITOR_LLM_KEYWORDS)
    if llm_focus:
        add_para(
            doc,
            f"智能提炼（源表日摘要）：{llm_focus}",
            size=9.1,
            color=TITLE_COLOR,
            after=3,
        )
    summaries, omitted = summarize_monitor_findings(findings)
    if not findings:
        add_para(
            doc,
            f"共监测 {len(series)} 项；未见按内置阈值识别出的异常或重要状态变化。",
            size=9.2,
            color=MUTED,
            italic=True,
        )
    else:
        add_para(
            doc,
            f"重点变化（共监测 {len(series)} 项）："
            + "；".join(summaries)
            + "。",
            size=8.9,
            after=2,
        )
        if omitted:
            add_para(
                doc,
                f"另有 {omitted} 条低优先级变化未展开。",
                size=8.6,
                color=MUTED,
                italic=True,
                after=2,
            )
    return len(series), len(findings)


def strip_empty_header(text, label):
    text = clean_label_text(text, label)
    text = re.sub(rf"^#+\s*{label}\s*[:：]?", "", text).strip()
    return text


def add_long_record_section(doc, title, text, empty_text):
    add_heading(doc, title, 3)
    content = strip_empty_header(text, title)
    if not content:
        add_para(doc, empty_text, size=9.6, color=MUTED, italic=True)
        return 0
    chunks = split_long_text(content, 850)
    for idx, chunk in enumerate(chunks, 1):
        if len(chunks) > 1:
            add_para(doc, f"{idx}. {chunk}", size=8.9, after=3)
        else:
            add_para(doc, chunk, size=8.9, after=3)
    return len(chunks)


def add_rounds_section(doc, rounds):
    add_heading(doc, "查房记录", 3)
    if not rounds:
        add_para(doc, "未见医生查房记录。", size=9.6, color=MUTED, italic=True)
        return 0
    for index, event in enumerate(rounds, 1):
        event_label = f"{event['time']} {event['title']}"
        if len(rounds) > 1:
            event_label = f"{index}. {event_label}"
        add_para(doc, event_label, size=9.4, bold=True, color=TITLE_COLOR, after=2)
        add_para(doc, f"重点问题：{event['problems']}", size=8.9, after=3)
        if event.get("plan"):
            add_para(doc, f"诊疗计划：{event['plan']}", size=8.9, after=5)
    return len(rounds)


def build_document_from_rows(patient_id, pre_rows, post_rows, output_dir=OUTPUT_DIR):
    raw_post_rows = sorted(post_rows, key=lambda r: r.get("date", ""))
    daily_rows = merge_post_rows_by_date(raw_post_rows)
    pre_group = merge_pre_rows(pre_rows)
    master = extract_patient_master(raw_post_rows, pre_rows, patient_id)

    doc = Document()
    configure_document(doc)
    add_title_block(doc, master)

    add_heading(doc, "1. 患者主档", 1)
    master_rows = [
        ("patient_id", master.get("patient_id", "")),
        ("姓名", master.get("姓名", "")),
        ("性别", master.get("性别", "")),
        ("年龄", master.get("年龄", "")),
        ("身高", master.get("身高", "")),
        ("体重", master.get("体重", "")),
        ("理想体重", master.get("理想体重", "")),
        ("床位号", master.get("床位号", "")),
        ("病区", master.get("病区", "")),
        ("住院号", master.get("住院号", "")),
        ("建档日期范围", master.get("建档日期范围", "")),
        ("出科时间", master.get("出科时间", "")),
        ("出科类型", master.get("出科类型", "")),
        (
            "数据记录数",
            f"入科前原始 {master.get('入科前记录数')} 条"
            f"（合并后 {master.get('入科前合并组数')} 组）；"
            f"入科后原始 {master.get('入科后原始记录数')} 条；"
            f"同日归并后 {master.get('入科后每日记录数')} 天",
        ),
    ]
    add_kv_table(doc, master_rows)

    add_heading(doc, "2. 入科前资料", 1)
    if not pre_group:
        add_para(doc, "未在入科前数据表中匹配到该患者。", size=10, color=MUTED, italic=True)
    elif not pre_group["_has_effective_content"]:
        summary = clean_label_text(pre_group.get("pre_summary")) or "未见有效入科前检验、检查、手术或病理资料。"
        add_para(doc, summary, size=9.4, color=MUTED, italic=True)
    else:
        pre_section = 1
        pre_summary = pre_group.get("pre_summary", "")
        if pre_summary and not is_empty_pre_summary(pre_summary):
            add_heading(doc, f"2.{pre_section} 入科前摘要", 2)
            pre_section += 1
            for piece in split_long_text(pre_summary, 900):
                add_para(doc, piece, size=9.2, after=4)

        detail_fields = [
            ("入科前检查", pre_group.get("pre_exams", "")),
            ("入科前检验", pre_group.get("pre_check", "")),
            ("入科前手术记录", pre_group.get("pre_surgery_record", "")),
            ("入科前病理记录", pre_group.get("pre_pathological_record", "")),
        ]
        if any(value for _, value in detail_fields):
            add_heading(doc, f"2.{pre_section} 入科前检验/检查/手术/病理", 2)
            for label, value in detail_fields:
                if not value:
                    continue
                add_para(doc, label, size=9.6, bold=True, color=TITLE_COLOR, after=2)
                for piece in split_long_text(value, 1100):
                    add_para(doc, piece, size=8.7, after=3)

    add_heading(doc, "3. 建档后按天展示", 1)
    add_para(
        doc,
        "日期归档说明：带完整日期时间的手术、操作、抢救、转入及检验按实际自然日归档；跨日手术按开始日期展示，并保留结束日期。抢救、转入等用药采用病程记录时间（不等同于护理实际执行时间）。原始医嘱未提供时刻的项目保留在源日期，并按“当日持续/泵入、单次给药、其他治疗”归组，不推定具体时间。检验、采血、耗材、收费、护理常规及重复项目已清理或合并。",
        size=9.2,
        color=MUTED,
        italic=True,
        after=6,
    )
    lab_history = {}
    all_doctor_advice = "\n".join(
        row.get("doctor_advice", "") for row in raw_post_rows if row.get("doctor_advice")
    )
    operation_records_by_date = index_operation_records_by_calendar_date(raw_post_rows)
    lab_groups_by_date = index_lab_groups_by_calendar_date(raw_post_rows)
    all_timed_alias_orders = deduplicate_clinical_orders(all_doctor_advice, "")
    early_next_day_events = {}
    early_event_seen = set()
    for calendar_date in sorted({row.get("date", "")[:10] for row in raw_post_rows if row.get("date")}):
        date_operation_records = operation_records_by_date.get(calendar_date, "")
        date_events = extract_timed_treatment_events(
            date_operation_records,
            calendar_date,
        )
        date_events.extend(
            extract_timed_medication_events(
                date_operation_records,
                calendar_date,
                all_timed_alias_orders,
            )
        )
        for event in date_events:
            try:
                event_time = dt.datetime.fromisoformat(
                    event.get("sort_timestamp", event["timestamp"])
                )
            except (TypeError, ValueError):
                continue
            if event_time.hour >= 6:
                continue
            source_date = (event_time.date() - dt.timedelta(days=1)).isoformat()
            signature = (
                source_date,
                event.get("sort_timestamp", event["timestamp"]),
                canonical_clinical_text(event["text"]),
            )
            if signature in early_event_seen:
                continue
            early_event_seen.add(signature)
            early_next_day_events.setdefault(source_date, []).append(event)
    daily_stats = []
    last_static_values = {}
    if not daily_rows:
        add_para(doc, "未在入科后数据表中匹配到该患者；本档案仅包含入科前资料。", size=10, color=MUTED, italic=True)
    for idx, row in enumerate(daily_rows, 1):
        date_label = row.get("date", "")[:10] or f"第 {idx} 天"
        add_heading(doc, f"3.{idx} {date_label} 每日档案", 2)
        daily_operation_records = operation_records_by_date.get(date_label, "")
        order_timeline = build_daily_order_timeline(
            row.get("doctor_advice", ""),
            daily_operation_records,
            date_label,
            timed_order_source=all_timed_alias_orders,
            suppress_timed_events=early_next_day_events.get(date_label, []),
        )
        daily_lab_groups = lab_groups_by_date.get(date_label, [])
        pre_lab_history_snapshot = dict(lab_history)
        lab_groups = abnormal_lab_groups(daily_lab_groups, pre_lab_history_snapshot)
        monitor_series, monitor_flags = monitor_findings(row.get("monitor", ""))
        rounds = build_daily_rounds_summary(
            row.get("inspection_visit", ""),
            daily_operation_records,
            date_label,
        )
        progress_text = build_daily_progress_summary(daily_operation_records, date_label)
        summary_rows = [
            (
                "检验异常",
                f"原始异常 {sum(len(g['abnormal_items']) for g in lab_groups)} 项，正文仅列临床重点",
            ),
            (
                "监测项目",
                f"{len(monitor_series)} 项，识别重要变化/异常 {len(monitor_flags)} 条，正文仅列重点",
            ),
            ("医嘱/执行记录", summarize_order_timeline(order_timeline)),
            ("医生查房记录", f"{len(rounds)} 个去重时间点" if rounds else "未见记录"),
            ("病程记录", "有记录" if progress_text else "未见记录"),
        ]
        add_kv_table(doc, summary_rows, widths=(3.6, 12.4), header="每日概览")

        patient_info = clean_label_text(row.get("patient_info"), "患者信息")
        patient_info_key = canonical_clinical_text(patient_info)
        # The patient master table already carries this static information.
        # Suppress the redundant block on the first daily archive while still
        # preserving a genuine later-day change.
        if idx == 1:
            if patient_info:
                last_static_values["patient_info"] = patient_info_key
        elif patient_info and patient_info_key != last_static_values.get("patient_info"):
            add_heading(doc, "患者信息", 3)
            add_para(doc, patient_info, size=9.2, after=5)
            last_static_values["patient_info"] = patient_info_key
        chief_complaint = clean_label_text(row.get("chief_complaint"), "主诉")
        chief_complaint_key = canonical_clinical_text(chief_complaint)
        if chief_complaint and chief_complaint_key != last_static_values.get("chief_complaint"):
            add_heading(doc, "主诉", 3)
            add_para(doc, chief_complaint, size=9.2)
            last_static_values["chief_complaint"] = chief_complaint_key
        history_illness = clean_label_text(row.get("history_illness"), "现病史")
        history_illness_key = canonical_clinical_text(history_illness)
        if history_illness and history_illness_key != last_static_values.get("history_illness"):
            add_heading(doc, "现病史", 3)
            for piece in split_long_text(history_illness, 900):
                add_para(doc, piece, size=8.9, after=3)
            last_static_values["history_illness"] = history_illness_key

        add_heading(doc, "医嘱/执行记录", 3)
        add_record_list(doc, order_timeline, "未见经清洗后需展示的医嘱/执行记录。")

        add_rounds_section(doc, rounds)
        add_heading(doc, "病程记录", 3)
        if progress_text:
            add_para(doc, progress_text, size=9.2, after=4)
        else:
            add_para(doc, "未见本日有效病程记录。", size=9.6, color=MUTED, italic=True)

        add_heading(doc, "检验异常摘要", 3)
        lab_group_count, lab_item_count = add_lab_section(
            doc,
            daily_lab_groups,
            lab_history,
            row.get("llm_day_summary", ""),
        )

        add_heading(doc, "监测数据", 3)
        monitor_count, monitor_flag_count = add_monitor_section(doc, row)

        daily_stats.append(
            {
                "date": date_label,
                "orders": len(order_timeline),
                "lab_groups": lab_group_count,
                "lab_items": lab_item_count,
                "monitor_items": monitor_count,
                "monitor_flags": monitor_flag_count,
                "rounds": bool(rounds),
                "progress": bool(progress_text),
            }
        )

    add_heading(doc, "4. 追溯索引", 1)
    add_para(
        doc,
        "为控制档案长度，本节仅保留源行索引。完整检验明细、逐点监测数据及其他原始长文本继续保留在源 Excel，可按 patient_id、date 与 info_id 回查。",
        size=9.5,
        color=MUTED,
    )
    if pre_group:
        pre_source_ids = "、".join(pre_group.get("_source_info_ids", [])) or "未记录"
        add_para(
            doc,
            f"入科前原始 {pre_group.get('_source_row_count', 1)} 行｜pre_info_id：{pre_source_ids}",
            size=8.7,
            after=2,
        )

    for row in daily_rows:
        source_ids = "、".join(row.get("_source_info_ids", [])) or "未记录"
        add_para(
            doc,
            f"{row.get('date', '')[:10]}｜原始 {row.get('_source_row_count', 1)} 行｜info_id：{source_ids}",
            size=8.7,
            after=2,
        )

    output_dir.mkdir(parents=True, exist_ok=True)
    name = master.get("姓名") or patient_id
    safe_name = re.sub(r'[\\/:*?"<>|]+', "_", f"{patient_id}_{name}_重症患者档案_含查房及病程记录.docx")
    out_path = output_dir / safe_name
    doc.save(out_path)
    return out_path, daily_stats


def build_daily_text_summary(patient_id, pre_rows, post_rows):
    """Build a plain-text digest of the cleaned daily archive content for LLM input."""
    raw_post_rows = sorted(post_rows, key=lambda r: r.get("date", ""))
    daily_rows = merge_post_rows_by_date(raw_post_rows)
    master = extract_patient_master(raw_post_rows, pre_rows, patient_id)

    lines = [
        f"患者：{master.get('姓名', patient_id)}，性别：{master.get('性别', '')}，"
        f"年龄：{master.get('年龄', '')}，床位：{master.get('床位号', '')}，"
        f"病区：{master.get('病区', '')}",
    ]
    discharge_time = master.get("出科时间", "")
    discharge_type = master.get("出科类型", "")
    if discharge_time or discharge_type:
        lines.append(f"出科时间：{discharge_time}，出科类型：{discharge_type}")

    chief = ""
    history = ""
    for r in raw_post_rows:
        if not chief and r.get("chief_complaint"):
            chief = clean_label_text(r.get("chief_complaint"), "主诉")
        if not history and r.get("history_illness"):
            history = clean_label_text(r.get("history_illness"), "现病史")
        if chief and history:
            break
    if chief:
        lines.append(f"主诉：{chief}")
    if history:
        lines.append(f"现病史：{history}")

    operation_records_by_date = index_operation_records_by_calendar_date(raw_post_rows)
    lab_groups_by_date = index_lab_groups_by_calendar_date(raw_post_rows)
    all_doctor_advice = "\n".join(
        row.get("doctor_advice", "") for row in raw_post_rows if row.get("doctor_advice")
    )
    all_timed_alias_orders = deduplicate_clinical_orders(all_doctor_advice, "")
    lab_history = {}

    for idx, row in enumerate(daily_rows, 1):
        date_label = row.get("date", "")[:10] or f"第{idx}天"
        lines.append("")
        lines.append(f"【{date_label}】")

        daily_operation_records = operation_records_by_date.get(date_label, "")
        order_timeline = build_daily_order_timeline(
            row.get("doctor_advice", ""),
            daily_operation_records,
            date_label,
            timed_order_source=all_timed_alias_orders,
        )
        if order_timeline:
            lines.append("医嘱/执行：")
            lines.extend(f"- {item}" for item in order_timeline)

        daily_lab_groups = lab_groups_by_date.get(date_label, [])
        lab_groups = abnormal_lab_groups(daily_lab_groups, lab_history)
        if lab_groups:
            lab_summaries, _ = summarize_abnormal_lab_items(lab_groups)
            lines.append("检验异常：" + "；".join(lab_summaries))

        rounds = build_daily_rounds_summary(
            row.get("inspection_visit", ""),
            daily_operation_records,
            date_label,
        )
        for round_event in rounds:
            lines.append(
                f"查房({round_event['time']})：问题：{round_event['problems']}"
                f"；计划：{round_event['plan']}"
            )

        progress_text = build_daily_progress_summary(daily_operation_records, date_label)
        if progress_text:
            lines.append(f"病程：{progress_text}")

        series, findings = monitor_findings(row.get("monitor", ""))
        if findings:
            monitor_summaries, _ = summarize_monitor_findings(findings)
            lines.append("监测变化：" + "；".join(monitor_summaries))

    return "\n".join(lines)


def build_document(patient_id, output_dir=OUTPUT_DIR):
    pre_rows = load_rows(PRE_FILE, patient_id)
    post_rows = load_rows(POST_FILE, patient_id)
    if not post_rows and not pre_rows:
        raise SystemExit(f"未在源表中找到 patient_id={patient_id}")
    return build_document_from_rows(patient_id, pre_rows, post_rows, Path(output_dir))


def source_patient_ids(source, pre_map, post_map):
    pre_ids = set(pre_map)
    post_ids = set(post_map)
    if source == "post":
        return sorted(post_ids)
    if source == "pre":
        return sorted(pre_ids)
    if source == "overlap":
        return sorted(pre_ids & post_ids)
    return sorted(pre_ids | post_ids)


def _build_patient_archive_task(task):
    seq, patient_id, pre_rows, post_rows, output_dir = task
    try:
        out_path, _ = build_document_from_rows(
            patient_id,
            pre_rows,
            post_rows,
            Path(output_dir),
        )
        return seq, str(out_path), "created"
    except Exception as exc:
        message = re.sub(r"\s+", " ", str(exc)).strip()
        return seq, "", f"failed: {message}"


def _write_patient_index(index_path, index_rows):
    if not index_rows:
        return
    with Path(index_path).open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(index_rows[0].keys()))
        writer.writeheader()
        writer.writerows(sorted(index_rows, key=lambda row: int(row["seq"])))


def build_all(
    source="union",
    limit=None,
    skip_existing=True,
    output_dir=OUTPUT_DIR,
    workers=1,
):
    pre_map = load_all_rows(PRE_FILE)
    post_map = load_all_rows(POST_FILE)
    ids = source_patient_ids(source, pre_map, post_map)
    if limit:
        ids = ids[:limit]
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    index_path = output_dir / "patient_archive_index.csv"

    index_rows = []
    row_by_seq = {}
    pending_tasks = []
    created = 0
    skipped = 0
    failed = 0
    for seq, patient_id in enumerate(ids, 1):
        pre_rows = pre_map.get(patient_id, [])
        post_rows = post_map.get(patient_id, [])
        existing = sorted(output_dir.glob(f"{patient_id}_*.docx"))
        master = extract_patient_master(post_rows, pre_rows, patient_id)
        dates = [r.get("date", "")[:10] for r in post_rows if r.get("date")]
        daily_days = len(set(dates))
        index_row = {
            "seq": seq,
            "patient_id": patient_id,
            "name": master.get("姓名", ""),
            "sex": master.get("性别", ""),
            "age": master.get("年龄", ""),
            "ward": master.get("病区", ""),
            "bed": master.get("床位号", ""),
            "pre_rows": len(pre_rows),
            "post_rows": len(post_rows),
            "daily_days": daily_days,
            "date_start": min(dates) if dates else "",
            "date_end": max(dates) if dates else "",
            "docx_path": "",
            "status": "pending",
        }
        index_rows.append(index_row)
        row_by_seq[seq] = index_row
        if skip_existing and existing:
            index_row["docx_path"] = str(existing[0])
            index_row["status"] = "skipped_existing"
            skipped += 1
        else:
            pending_tasks.append(
                (seq, patient_id, pre_rows, post_rows, str(output_dir))
            )

    _write_patient_index(index_path, index_rows)
    processed = skipped

    def record_result(result):
        nonlocal created, failed, processed
        seq, out_path, status = result
        row_by_seq[seq]["docx_path"] = out_path
        row_by_seq[seq]["status"] = status
        if status == "created":
            created += 1
        else:
            failed += 1
        processed += 1
        if processed % 100 == 0 or processed == len(ids):
            _write_patient_index(index_path, index_rows)
            print(
                f"progress {processed}/{len(ids)} "
                f"created={created} skipped={skipped} failed={failed}",
                flush=True,
            )

    workers = max(1, int(workers or 1))
    if workers == 1:
        for task in pending_tasks:
            record_result(_build_patient_archive_task(task))
    else:
        with ProcessPoolExecutor(max_workers=workers) as executor:
            future_to_seq = {
                executor.submit(_build_patient_archive_task, task): task[0]
                for task in pending_tasks
            }
            for future in as_completed(future_to_seq):
                seq = future_to_seq[future]
                try:
                    result = future.result()
                except Exception as exc:
                    message = re.sub(r"\s+", " ", str(exc)).strip()
                    result = (seq, "", f"failed: {message}")
                record_result(result)

    _write_patient_index(index_path, index_rows)
    return {
        "total_requested": len(ids),
        "created": created,
        "skipped_existing": skipped,
        "failed": failed,
        "workers": workers,
        "index_path": str(index_path),
    }


def main():
    parser = argparse.ArgumentParser(description="Build a critical-care patient archive from pre/post Excel workbooks.")
    parser.add_argument("--patient-id", help="Explicit patient identifier for a single archive.")
    parser.add_argument("--all", action="store_true", help="Build archives for every patient id.")
    parser.add_argument("--source", choices=["union", "post", "pre", "overlap"], default="union")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--output-dir", default=str(OUTPUT_DIR))
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()
    if not args.all and not args.patient_id:
        parser.error("Specify --patient-id or --all")
    if args.all:
        summary = build_all(
            source=args.source,
            limit=args.limit,
            skip_existing=not args.overwrite,
            output_dir=Path(args.output_dir),
            workers=args.workers,
        )
        print(summary)
    else:
        out_path, stats = build_document(
            args.patient_id,
            output_dir=Path(args.output_dir),
        )
        print(out_path)
        for stat in stats:
            print(stat)


if __name__ == "__main__":
    main()

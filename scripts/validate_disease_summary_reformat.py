import argparse
import json
import re
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile


W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
P_TAG = f"{{{W_NS}}}p"
T_TAG = f"{{{W_NS}}}t"
PPR_TAG = f"{{{W_NS}}}pPr"
PSTYLE_TAG = f"{{{W_NS}}}pStyle"
VAL_ATTR = f"{{{W_NS}}}val"
STYLE_TAG = f"{{{W_NS}}}style"
STYLE_ID_ATTR = f"{{{W_NS}}}styleId"
NAME_TAG = f"{{{W_NS}}}name"
SECTION5_HEADING = "5. 病情发展摘要"
MERGED_TRANSFER_PART = "转入前病情及转入原因"
REASON_ONLY_PART = "转入原因"
SECTION5_REQUIRED_PARTS = (
    "转入后病情",
    "转入科室的问诊、体检及重要检查结果",
)
SECTION5_PARTS = (
    MERGED_TRANSFER_PART,
    REASON_ONLY_PART,
) + SECTION5_REQUIRED_PARTS

PRE_ADMISSION_LABEL_RE = re.compile(
    r"^(转入前经过|转入前检查|转入前检验|转入ICU原因|转入时呼吸情况)[：:]"
)
NUMBER_MARKER_RE = re.compile(r"(?:^|：)\s*(\d+)[、.](?![0-9])", re.MULTILINE)


def paragraph_text(element):
    return "".join(node.text or "" for node in element.iter(T_TAG)).strip()


def style_id(element):
    p_pr = element.find(PPR_TAG)
    if p_pr is None:
        return ""
    p_style = p_pr.find(PSTYLE_TAG)
    if p_style is None:
        return ""
    return p_style.get(VAL_ATTR, "")


def heading_style_ids(styles_xml_bytes):
    result = {1: {"heading1", "1"}, 2: {"heading2", "2"}}
    if not styles_xml_bytes:
        return result
    root = ET.fromstring(styles_xml_bytes)
    for style in root.iter(STYLE_TAG):
        style_id_value = style.get(STYLE_ID_ATTR, "")
        name = style.find(NAME_TAG)
        style_name = name.get(VAL_ATTR, "") if name is not None else ""
        normalized = style_name.casefold().replace(" ", "")
        if normalized in {"heading1", "1"}:
            result[1].add(style_id_value.casefold().replace(" ", ""))
        elif normalized in {"heading2", "2"}:
            result[2].add(style_id_value.casefold().replace(" ", ""))
    return result


def is_heading1(element, heading_ids=None):
    valid_ids = (heading_ids or {1: {"heading1", "1"}})[1]
    return style_id(element).casefold().replace(" ", "") in valid_ids


def is_heading2(element, heading_ids=None):
    valid_ids = (heading_ids or {2: {"heading2", "2"}})[2]
    return style_id(element).casefold().replace(" ", "") in valid_ids


def extract_paragraphs(xml_bytes):
    root = ET.fromstring(xml_bytes)
    body = root.find(f"{{{W_NS}}}body")
    if body is None:
        return []
    return [child for child in body if child.tag == P_TAG]


def section5_paragraphs(paragraphs, heading_ids=None):
    start = None
    for index, paragraph in enumerate(paragraphs):
        if paragraph_text(paragraph).startswith(SECTION5_HEADING):
            start = index
            break
    if start is None:
        return []
    end = len(paragraphs)
    for index in range(start + 1, len(paragraphs)):
        if is_heading1(paragraphs[index], heading_ids) and paragraph_text(paragraphs[index]):
            end = index
            break
    return paragraphs[start:end]


def section5_text(paragraphs, heading_ids=None):
    return "\n".join(
        paragraph_text(paragraph)
        for paragraph in section5_paragraphs(paragraphs, heading_ids)
    )


def split_section5_parts(section_paragraphs_value, heading_ids=None):
    parts = {label: [] for label in SECTION5_PARTS}
    current = None
    for paragraph in section_paragraphs_value[1:]:
        text = paragraph_text(paragraph)
        if is_heading2(paragraph, heading_ids) and text in SECTION5_PARTS:
            current = text
        elif current and text:
            parts[current].append(text)
    return {label: "\n".join(value) for label, value in parts.items()}


def pre_admission_orphan_numbering(parts):
    """Flag orphaned numbered items in 转入前 content: the first numbered
    marker of a labeled sub-section (转入前经过/转入前检查/转入前检验/转入ICU原因/
    转入时呼吸情况) must be 1、/1.; starting directly at 2、/3. etc. means a
    list fragment survived the tidy step."""
    issues = []
    for part_label in (MERGED_TRANSFER_PART, REASON_ONLY_PART):
        text = parts.get(part_label, "")
        if not text:
            continue
        current = None
        sections = {}
        for line in text.split("\n"):
            match = PRE_ADMISSION_LABEL_RE.match(line.strip())
            if match:
                current = match.group(1)
                sections.setdefault(current, []).append(line)
            elif current is not None:
                sections[current].append(line)
        for label, section_lines in sections.items():
            markers = NUMBER_MARKER_RE.findall("\n".join(section_lines))
            if markers and int(markers[0]) != 1:
                issues.append(f"orphan_numbering:{part_label}:{label}=first{markers[0]}")
    return issues


def audit_document(path):
    issues = []
    try:
        with ZipFile(path) as package:
            xml_bytes = package.read("word/document.xml")
            styles_xml_bytes = package.read("word/styles.xml")
    except Exception as exc:
        return [f"invalid_docx: {exc}"]

    try:
        paragraphs = extract_paragraphs(xml_bytes)
    except Exception as exc:
        return [f"invalid_document_xml: {exc}"]

    all_texts = [paragraph_text(paragraph) for paragraph in paragraphs]
    heading_ids = heading_style_ids(styles_xml_bytes)
    section_paragraphs_value = section5_paragraphs(paragraphs, heading_ids)
    section_text = "\n".join(
        paragraph_text(paragraph) for paragraph in section_paragraphs_value
    )
    if not section_paragraphs_value:
        return ["missing_section5"]

    chapter_positions = {
        text: all_texts.index(text)
        for text in (
            "3. 建档后按天展示",
            "4. 追溯索引",
            SECTION5_HEADING,
        )
        if text in all_texts
    }
    if len(chapter_positions) == 3 and not (
        chapter_positions["3. 建档后按天展示"]
        < chapter_positions["4. 追溯索引"]
        < chapter_positions[SECTION5_HEADING]
    ):
        issues.append("chapter_order_not_3_4_5")

    parts = split_section5_parts(section_paragraphs_value, heading_ids)
    for label in SECTION5_REQUIRED_PARTS:
        count = sum(
            is_heading2(paragraph, heading_ids) and paragraph_text(paragraph) == label
            for paragraph in section_paragraphs_value
        )
        if count != 1:
            issues.append(f"section_label_count:{label}={count}")

    first_counts = {
        label: sum(
            is_heading2(paragraph, heading_ids)
            and paragraph_text(paragraph) == label
            for paragraph in section_paragraphs_value
        )
        for label in (MERGED_TRANSFER_PART, REASON_ONLY_PART)
    }
    if sum(first_counts.values()) != 1:
        issues.append(
            "first_section_choice_invalid:"
            + ",".join(f"{label}={count}" for label, count in first_counts.items())
        )

    required_by_part = {
        MERGED_TRANSFER_PART: (
            "转入前经过：",
            "转入ICU原因：",
            "转入时呼吸情况：",
        ),
        REASON_ONLY_PART: (
            "转入ICU原因：",
            "转入时呼吸情况：",
        ),
        "转入后病情": ("病情发展趋势：",),
        "转入科室的问诊、体检及重要检查结果": (
            "转入/转出时问诊、查体及关键检验摘要：",
            "转出时最近记录：",
            "重要检查结果：",
        ),
    }
    for part_label, required_labels in required_by_part.items():
        part_text = parts.get(part_label, "")
        if not part_text:
            continue
        for label in required_labels:
            if label not in part_text:
                issues.append(f"missing_content_label:{label}")

    issues.extend(pre_admission_orphan_numbering(parts))

    post_transfer_text = parts.get("转入后病情", "")
    has_dated_lines = bool(
        re.search(
            r"(?m)^\d{4}-\d{2}-\d{2}(至\d{4}-\d{2}-\d{2})?[：:]",
            post_transfer_text,
        )
    )
    if "转出/目前情况：" in post_transfer_text:
        if "呼吸" not in post_transfer_text:
            issues.append("missing_outgoing_respiratory_status")
    elif not has_dated_lines:
        issues.append("missing_dated_or_outgoing_status")

    if not (
        "护理单首组生命体征：" in section_text
        or "护理单未提供可解析的首组和末组生命体征。" in section_text
    ):
        issues.append("missing_first_vitals_statement")
    if "护理单首组生命体征：" in section_text and "护理单末组生命体征：" not in section_text:
        issues.append("missing_last_vitals_statement")
    if re.search(r"(?:护理单首组|护理单末组)生命体征[^。]{0,1000}体温\s+(?:腋下|口腔|肛温|耳温)", section_text):
        issues.append("temperature_site_used_as_value")

    duplicate_patterns = (
        "转入前经过：转入前经过：",
        "病情发展趋势：病情发展趋势：",
        "转出/目前情况：转出/目前情况：",
        "转入ICU原因：转入ICU原因：",
        "转入时呼吸情况：转入时呼吸情况：",
    )
    for pattern in duplicate_patterns:
        if pattern in section_text:
            issues.append(f"duplicate_format:{pattern}")
    for legacy_label in ("出院记录：", "主要治疗：", "病情进展：", "病情发展："):
        if legacy_label in post_transfer_text:
            issues.append(f"legacy_content_label:{legacy_label}")

    if "3. 建档后按天展示" not in all_texts:
        issues.append("missing_chapter3")
    if "4. 追溯索引" not in all_texts:
        issues.append("missing_chapter4")
    return issues


def discover_docx_files(output_dir):
    return sorted(
        path
        for path in Path(output_dir).rglob("*.docx")
        if not path.name.startswith("~$")
    )


def main():
    parser = argparse.ArgumentParser(
        description="Validate locally reformatted disease summaries in DOCX files."
    )
    parser.add_argument("output_dir")
    parser.add_argument("--report", default=None)
    args = parser.parse_args()

    output_dir = Path(args.output_dir)
    files = discover_docx_files(output_dir)
    failures = []
    for index, path in enumerate(files, 1):
        issues = audit_document(path)
        if issues:
            failures.append({"file": path.name, "issues": issues})
        if index % 500 == 0 or index == len(files):
            print(f"progress {index}/{len(files)} failures={len(failures)}", flush=True)

    report_path = (
        Path(args.report)
        if args.report
        else output_dir / "disease_summary_structural_audit.json"
    )
    report = {
        "total": len(files),
        "passed": len(files) - len(failures),
        "failed": len(failures),
        "failures": failures,
    }
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(
        f"Done. total={report['total']} passed={report['passed']} "
        f"failed={report['failed']} report={report_path}"
    )
    raise SystemExit(1 if failures else 0)


if __name__ == "__main__":
    main()

import argparse
import csv
import os
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from pathlib import Path

from docx import Document
try:
    from openai import OpenAI
except ModuleNotFoundError:  # Text helpers remain available without the SDK.
    OpenAI = None

import build_patient_archive as archive
import build_disease_summaries as summ

W_NS = summ.W_NS
P_TAG = summ.P_TAG
T_TAG = summ.T_TAG

CONFIG_PATH = Path.cwd() / "config.json"

SECTION2_HEADING = "2. 入科前资料"
SECTION3_HEADING = "3. 建档后按天展示"
SECTION5_HEADING = "5. 病情发展摘要"
CONDENSED_MARKER = "已经大模型归纳整理"

SKIP_SECTION2_CONTENTS = (
    "无",
    "无。",
    "未在入科前数据表中匹配到该患者。",
)

TIDY_SYSTEM = (
    "你是重症医学科病案质控助手。用户会给你一段从重症患者档案中提取的文本，"
    "请你做【轻度整理】：只调整格式与表述，让内容更条理、通顺、易读。\n\n"
    "铁律：\n"
    "1. 不得增删或改写任何临床事实——诊断、日期、时间、数值、单位、药物、剂量、检查项目、结论一律原样保留。\n"
    "2. 不得新增、合并或删除条目；每个事实点都要保留。\n"
    "3. 只允许：删除报告套话与重复（如\"请结合临床随诊复查\"\"请于明日……换取正式报告\"等无信息量语句的重复）、"
    "修复截断/乱序/多余标点与空格、把杂乱内容按类别/部位/日期重排为有条理的短句或列表。\n"
    "4. 保留文本中的标签行（如\"转入前经过：\"\"转入前检查：\"\"转入前检验：\"\"转入ICU原因：\"\"转入时呼吸情况：\""
    "\"转出/目前情况：\"\"重要检查结果：\"等），标签独占一行，其后为内容。\n"
    "5. 同一小节内若存在两级列表（如「转入前检查：」「转入前检验：」下先列检查/检验项目，"
    "每个项目下再列其结论），两级必须用不同编号体现分级：一级用 1、2、3…，二级用 （1）（2）（3）…，"
    "每个二级条目独占一行，不得两级都用 1、2、3，也不得把多个二级条目挤在同一行。\n"
    "6. 修掉正文中的孤立/错位编号：若某条编号（如直接从 2、或 3. 开始）没有前序编号，或前后编号不连续，"
    "把该处连续列表从 1、重新编号；无法构成列表的孤立编号则删除编号、仅保留其后内容。"
    "不得因修编号而改变任何临床事实或条目顺序。\n"
    "7. 直接输出整理后的文本，不要任何前言、解释、JSON 包裹或额外标记。"
)

PART_NOTES = {
    "转入前病情及转入原因": (
        "该段为「转入前病情及转入原因」，可能包含转入前经过/转入前检查/转入前检验/转入ICU原因/转入时呼吸情况等标签行。"
        "重点：删除影像与检验报告的套话（如\"请结合临床随诊复查\"\"请于明日……换取正式报告\"等）、"
        "去除重复报告与截断碎片，按标签分类重排为清晰内容，保留全部日期、部位、数值与结论。"
        "「转入前检查：」「转入前检验：」下若有两级列表，检查/检验项目用一级 1、2、3…，"
        "每个项目下的结论用二级 （1）（2）（3）…，每个二级条目独占一行，不得两级都用 1、2、3。"
    ),
    "转入前病情": (
        "该段为「转入前病情」，可能包含转入前经过/转入前检查/转入前检验等标签行。"
        "重点：删除影像与检验报告的套话、去除重复报告与截断碎片，按标签分类重排为清晰内容，保留全部事实。"
        "「转入前检查：」「转入前检验：」下若有两级列表，检查/检验项目用一级 1、2、3…，"
        "每个项目下的结论用二级 （1）（2）（3）…，每个二级条目独占一行，不得两级都用 1、2、3。"
    ),
    "转入原因": (
        "该段为「转入原因」（患者无入科前记录），可能包含转入前经过/转入前检查/转入前检验/转入ICU原因/转入时呼吸情况等标签行。"
        "重点：删除影像与检验报告的套话、去除重复报告与截断碎片，按标签分类重排为清晰内容，保留全部日期、部位、数值与结论；"
        "修掉正文中的孤立/错位编号（如直接从 2、或 3. 开始的编号条目），连续列表从 1、重新编号，"
        "无法构成列表的孤立编号则删除编号、仅保留其后内容，不得因此改变任何临床事实。"
        "「转入前检查：」「转入前检验：」下若有两级列表，检查/检验项目用一级 1、2、3…，"
        "每个项目下的结论用二级 （1）（2）（3）…，每个二级条目独占一行，不得两级都用 1、2、3。"
    ),
    "转入后病情": (
        "该段为「转入后病情」。保留开头\"病情发展趋势：\"句、各编号条目（1、2、3…按系统分组，每条以日期开头）"
        "和结尾\"转出/目前情况：\"标签的整体结构；只修语句通顺、断行、标点与多余空格，不改变编号顺序与内容。"
    ),
    "转入科室的问诊、体检及重要检查结果": (
        "该段为「转入科室的问诊、体检及重要检查结果」，包含\"转入/转出时问诊、查体及关键检验摘要：\""
        "\"转出时最近记录：\"\"重要检查结果：\"等标签。要求：\n"
        "1. 各标签独占一行，其后为内容。\n"
        "2. 「转出时最近记录：」下按时间先后保留全部查房/病程/转出/出院/死亡记录，"
        "每条记录以「YYYY-MM-DD HH:MM 记录类型：」开头独占一行；"
        "记录内的问题列表原编号、原条目完整保留，不得删减任何问题或细节，不得重新编号。\n"
        "3. 不得删除「重要检查结果：」标签或把其后内容并入其他标签。\n"
        "4. 只删除套话与重复、修复断行/截断/标点，保留全部日期、时间、数值与结论。"
    ),
}

SUBHEADING_RE = re.compile(r"^2\.\d+\s+\S")
SECTPR_TAG = summ.SECTPR_TAG
BR_TAG = f"{{{W_NS}}}br"

_PRE_EXAM_START_RE = re.compile(r"^转入前(检查|检验)[：:]")
_PRE_EXAM_END_RE = re.compile(
    r"^(转入前经过|转入ICU原因|转入时呼吸情况|转出[^：:]*|目前情况|"
    r"转入前手术记录|转入前病理记录)[：:]"
)
_NUMBERED_LINE_RE = re.compile(r"^(\d+)[.、]\s*(.*)$")
_PAREN_NUMBERED_RE = re.compile(r"^（(\d+)）\s*(.*)$")
_EXAM_KEYWORD_RE = re.compile(
    r"CT|彩超|超声|X线|X 线|磁共振|MRI|心电图|胃镜|肠镜|支气管镜|纤支镜|"
    r"病理|平扫|增强|组套|血常规|尿常规|生化|培养|涂片|活检|穿刺|造影|摄片|扫描"
)
_TIMESTAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def load_config():
    return summ.load_config()


def _para_text(element):
    return summ._para_text(element)


def _para_text_with_br(element):
    chunks = []
    for node in element.iter():
        if node.tag == T_TAG and node.text:
            chunks.append(node.text)
        elif node.tag == BR_TAG:
            chunks.append("\n")
    return "".join(chunks)


def extract_section5_parts_full(doc):
    start, end = summ.section5_bounds(doc)
    if start is None:
        return {}
    parts = {label: [] for label in summ.ALL_SECTION5_PARTS}
    current = None
    for child in list(doc.element.body)[start + 1:end]:
        if child.tag != P_TAG:
            continue
        text = _para_text_with_br(child).strip()
        if text in summ.ALL_SECTION5_PARTS:
            current = text
        elif current and text:
            parts[current].append(text)
    return {
        label: "\n".join(paragraphs).strip()
        for label, paragraphs in parts.items()
        if paragraphs
    }


def find_heading_index(doc, prefix):
    body = doc.element.body
    for i, child in enumerate(body):
        if child.tag == P_TAG and _para_text(child).startswith(prefix):
            return i
    return None


def extract_section2_blocks(doc):
    body = doc.element.body
    children = list(body)
    idx2 = find_heading_index(doc, SECTION2_HEADING)
    if idx2 is None:
        return [], False
    idx3 = find_heading_index(doc, SECTION3_HEADING)
    end = idx3 if idx3 is not None else len(children)
    had_marker = False
    blocks = []
    current = None
    for child in children[idx2 + 1:end]:
        if child.tag != P_TAG:
            continue
        text = _para_text_with_br(child).strip()
        if not text:
            continue
        if CONDENSED_MARKER in text:
            had_marker = True
            continue
        if SUBHEADING_RE.match(text):
            if current:
                blocks.append(current)
            current = [text, []]
        elif current is not None:
            current[1].append(text)
    if current:
        blocks.append(current)
    return blocks, had_marker


def write_section2_tidy(doc, blocks, had_marker):
    idx2 = find_heading_index(doc, SECTION2_HEADING)
    if idx2 is None:
        return
    body = doc.element.body
    idx3 = find_heading_index(doc, SECTION3_HEADING)
    end = idx3 if idx3 is not None else len(body)
    for i in range(end - 1, idx2, -1):
        body.remove(body[i])

    temp_doc = Document()
    if had_marker:
        archive.add_para(
            temp_doc,
            "（本部分已经大模型归纳整理）",
            size=9,
            color=archive.MUTED,
            italic=True,
        )
    for counter, (heading, content) in enumerate(blocks, start=1):
        m = re.match(r"^2\.\d+\s*(.*)$", heading)
        label = m.group(1).strip() if m else heading
        archive.add_heading(temp_doc, f"2.{counter} {label}", 2)
        for piece in split_paragraphs(content):
            for sub in summ._split_generated_text(piece, 1000):
                archive.add_para(temp_doc, sub, size=9.2, after=4)

    pos = idx2 + 1
    for child in list(temp_doc.element.body):
        body.insert(pos, deepcopy(child))
        pos += 1


def split_paragraphs(text):
    text = (text or "").strip()
    if not text:
        return []
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return [ln.strip() for ln in text.split("\n") if ln.strip()]


def write_section5_tidy(doc, parts):
    insert_at = summ._remove_section5(doc)
    if insert_at is None:
        insert_at = summ._default_section5_insert_index(doc)
    new_elements = []
    new_elements.append(archive.add_heading(doc, SECTION5_HEADING, 1)._element)
    for label in summ.SECTION5_PARTS:
        content = parts.get(label)
        if not content:
            continue
        new_elements.append(archive.add_heading(doc, label, 2)._element)
        for piece in split_paragraphs(content):
            for sub in summ._split_generated_text(piece, 1000):
                new_elements.append(
                    archive.add_para(doc, sub, size=9.5, after=4)._element
                )
    body = doc.element.body
    for element in new_elements:
        body.remove(element)
    for offset, element in enumerate(new_elements):
        body.insert(insert_at + offset, element)


def chunk_text(text, max_chars):
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]
    lines = text.split("\n")
    chunks, cur, cur_len = [], [], 0
    for ln in lines:
        while len(ln) > max_chars:
            if cur:
                chunks.append("\n".join(cur))
                cur, cur_len = [], 0
            chunks.append(ln[:max_chars])
            ln = ln[max_chars:]
        if cur and cur_len + len(ln) + 1 > max_chars:
            chunks.append("\n".join(cur))
            cur, cur_len = [], 0
        cur.append(ln)
        cur_len += len(ln) + 1
    if cur:
        chunks.append("\n".join(cur))
    return chunks


def call_llm_robust(client, config, messages, retries=4):
    max_tokens = config.get("max_tokens", summ.DEFAULT_MAX_TOKENS)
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
                    "模型上下文长度不足；请降低 max_input_chars 或 "
                    "max_tokens 后重试"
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


def tidy_block(client, config, block_text, part_hint):
    max_chars = min(
        config.get("max_input_chars", summ.MAX_INPUT_CHARS),
        config.get("tidy_chunk_chars", 2500),
    )
    note = PART_NOTES.get(part_hint, "")
    results = []
    for chunk in chunk_text(block_text, max_chars):
        messages = [
            {"role": "system", "content": TIDY_SYSTEM},
            {
                "role": "user",
                "content": f"以下是档案中「{part_hint}」部分的文本，请轻度整理后直接返回整理结果：\n{note}\n\n{chunk}",
            },
        ]
        raw = call_llm_robust(client, config, messages)
        results.append(raw.strip())
    return "\n\n".join(r for r in results if r)


def strip_order_list_numbering(doc):
    """Remove Word auto-numbering (List Number style) from 医嘱/执行记录 items."""
    from docx.oxml.ns import qn
    removed = 0
    for p in doc.paragraphs:
        pPr = p._p.find(qn("w:pPr"))
        if pPr is None:
            continue
        pStyle = pPr.find(qn("w:pStyle"))
        if pStyle is not None and pStyle.get(qn("w:val")) == "ListNumber":
            pPr.remove(pStyle)
            numPr = pPr.find(qn("w:numPr"))
            if numPr is not None:
                pPr.remove(numPr)
            removed += 1
    return removed


def normalize_pre_exam_hierarchy(text):
    """Convert flat "N. " numbering in 转入前检查/转入前检验 to two levels:
    exam items keep "N. ", findings under each exam become （1）（2）（3）…."""
    lines = text.split("\n")
    out = []
    in_section = False
    in_exam = False
    sub = 0
    for ln in lines:
        s = ln.strip()
        if _PRE_EXAM_START_RE.match(s):
            in_section = True
            in_exam = False
            sub = 0
            out.append(ln)
            continue
        if in_section and _PRE_EXAM_END_RE.match(s):
            in_section = False
            in_exam = False
            sub = 0
            out.append(ln)
            continue
        m = _NUMBERED_LINE_RE.match(s)
        if in_section and m:
            body = m.group(2)
            if _TIMESTAMP_RE.search(body) or _EXAM_KEYWORD_RE.search(body[:20]):
                in_exam = True
                sub = 0
                out.append(ln)
            elif in_exam:
                sub += 1
                out.append(f"（{sub}）{body}")
            else:
                out.append(ln)
            continue
        m2 = _PAREN_NUMBERED_RE.match(s)
        if in_section and m2:
            body = m2.group(2)
            if _TIMESTAMP_RE.search(body) or _EXAM_KEYWORD_RE.search(body[:20]):
                in_exam = True
                sub = 0
                out.append(ln)
            elif in_exam:
                sub += 1
                out.append(f"（{sub}）{body}")
            else:
                out.append(ln)
            continue
        out.append(ln)
    return "\n".join(out)


def process_one(client, config, src_path, out_path, overwrite):
    if not overwrite and out_path.exists():
        return "skipped_existing"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    shutil.copy2(str(src_path), str(tmp_path))
    try:
        doc = Document(str(tmp_path))
        blocks, had_marker = extract_section2_blocks(doc)
        new_blocks = []
        for heading, content in blocks:
            text = "\n".join(content).strip()
            if not text or text in SKIP_SECTION2_CONTENTS or len(text) < 60:
                new_blocks.append((heading, text))
                continue
            tidied = tidy_block(client, config, text, f"第二章{heading}")
            new_blocks.append((heading, tidied))

        parts = extract_section5_parts_full(doc)
        new_parts = {}
        for label in summ.SECTION5_PARTS:
            content = parts.get(label)
            if not content:
                continue
            if label == "转入原因":
                if len(content) < 60:
                    new_parts[label] = content
                    continue
                tidied = tidy_block(client, config, content, label)
                tidied = normalize_pre_exam_hierarchy(tidied)
                new_parts[label] = tidied
                continue
            if label == "转入科室的问诊、体检及重要检查结果":
                lines = content.split("\n")
                keep = [ln for ln in lines if ln.startswith(("护理单首组", "护理单末组"))]
                rest = [ln for ln in lines if not ln.startswith(("护理单首组", "护理单末组"))]
                rest_text = "\n".join(rest).strip()
                exam_text = ""
                marker = rest_text.find("重要检查结果")
                if marker != -1:
                    exam_lines = rest_text[marker:].split("\n")
                    exam_text = exam_lines[0].strip()
                    trailing = "\n".join(exam_lines[1:]).strip()
                    rest_text = "\n".join(
                        p
                        for p in (rest_text[:marker] + "\n" + trailing).split("\n")
                        if p.strip()
                    ).strip()
                if not rest_text:
                    new_parts[label] = content
                    continue
                rest_tidied = tidy_block(client, config, rest_text, label)
                combined = list(keep)
                if rest_tidied:
                    combined += ["", rest_tidied]
                if exam_text:
                    combined += ["", exam_text]
                new_parts[label] = "\n".join(combined).strip()
                continue
            tidied = tidy_block(client, config, content, label)
            if label in ("转入前病情及转入原因", "转入前病情"):
                tidied = normalize_pre_exam_hierarchy(tidied)
            new_parts[label] = tidied

        if blocks:
            write_section2_tidy(doc, new_blocks, had_marker)
        if parts:
            write_section5_tidy(doc, new_parts)
        strip_order_list_numbering(doc)
        doc.save(str(tmp_path))
        os.replace(str(tmp_path), str(out_path))
        return "tidied"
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
        description="Light-touch LLM tidying of section 2 and section 5."
    )
    parser.add_argument(
        "--source-root",
        default="output/patient_archives_progress_style_20260907",
    )
    parser.add_argument(
        "--output-root", default="output/patient_archives_tidied_20260907"
    )
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--patient-id", action="append", default=None)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--max-tokens", type=int, default=None)
    parser.add_argument("--max-input-chars", type=int, default=None)
    args = parser.parse_args()

    config = load_config()
    if args.max_tokens is not None:
        config["max_tokens"] = summ._positive_int(
            args.max_tokens, summ.DEFAULT_MAX_TOKENS, "max_tokens"
        )
    if args.max_input_chars is not None:
        config["max_input_chars"] = summ._positive_int(
            args.max_input_chars, summ.MAX_INPUT_CHARS, "max_input_chars"
        )

    source_root = Path(args.source_root)
    output_root = Path(args.output_root)
    tasks = discover_patients(source_root)
    if args.patient_id:
        wanted = set(args.patient_id)
        tasks = [t for t in tasks if any(pid in t[1].name for pid in wanted)]
    if args.limit:
        tasks = tasks[: args.limit]

    print(
        f"source={source_root} tasks={len(tasks)} output={output_root} "
        f"workers={args.workers} overwrite={args.overwrite}"
    )

    if OpenAI is None:
        raise SystemExit("运行大模型整理需要安装 openai SDK")
    client = OpenAI(base_url=config["base_url"], api_key=config["api_key"])

    statuses = []
    counter = {"tidied": 0, "skipped": 0, "failed": 0}
    with ThreadPoolExecutor(max_workers=max(1, int(args.workers or 1))) as executor:
        futures = {}
        for sub, docx in tasks:
            out_path = output_root / sub / docx.name
            futures[executor.submit(process_one, client, config, docx, out_path, args.overwrite)] = (sub, docx)
        for future in as_completed(futures):
            sub, docx = futures[future]
            status = future.result()
            pid = docx.name.split("_")[0]
            statuses.append((pid, docx.name, status))
            if status == "tidied":
                counter["tidied"] += 1
            elif status == "skipped_existing":
                counter["skipped"] += 1
            else:
                counter["failed"] += 1
                print(f"  failed: {pid} {status}")
            total = sum(counter.values())
            if total % 50 == 0 or total == len(tasks):
                print(
                    f"progress {total}/{len(tasks)} tidied={counter['tidied']} "
                    f"skipped={counter['skipped']} failed={counter['failed']}",
                    flush=True,
                )

    output_root.mkdir(parents=True, exist_ok=True)
    report_path = output_root / "tidy_report.csv"
    with report_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["patient_id", "file", "status"])
        writer.writerows(statuses)

    print(
        f"\nDone. tidied={counter['tidied']} skipped={counter['skipped']} "
        f"failed={counter['failed']} report={report_path}"
    )


if __name__ == "__main__":
    main()

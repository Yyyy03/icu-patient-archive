import argparse
import csv
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from pathlib import Path

from docx import Document
from openai import OpenAI

import build_patient_archive as archive
import build_disease_summaries as summ

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
P_TAG = f"{{{W_NS}}}p"
T_TAG = f"{{{W_NS}}}t"

CONFIG_PATH = Path.cwd() / "config.json"
SECTION2_HEADING = "2. 入科前资料"
SECTION3_HEADING = "3. 建档后按天展示"
CONDENSED_MARKER = "已经大模型归纳整理"

PRE_CATEGORIES = (
    ("检查", "pre_exams"),
    ("检验", "pre_check"),
    ("手术", "pre_surgery_record"),
    ("病理", "pre_pathological_record"),
)

SYSTEM_PROMPT = (
    "你是重症医学科资深医师。请把患者入科前的资料（检查、检验、手术、病理）"
    "归纳整理成简洁清晰的文本。\n\n"
    "要求：\n"
    "1. 去除重复、冗余和格式碎片，但保留所有关键临床信息"
    "（检查/检验项目名称、关键数值、异常结果、诊断结论、手术名称、病理结果等）\n"
    "2. 按检查、检验、手术、病理四类分别归纳\n"
    "3. 每类用精炼的文字列出要点，不丢失重要发现\n"
    "4. 若某类无内容，输出“无”\n\n"
    "请严格按以下格式输出，不要输出其他任何内容：\n"
    "【检查】\n（要点文字）\n\n"
    "【检验】\n（要点文字）\n\n"
    "【手术】\n（要点文字）\n\n"
    "【病理】\n（要点文字）\n"
)


def load_config():
    return summ.load_config()


def _para_text(element):
    return "".join(node.text or "" for node in element.iter(T_TAG))


def build_pre_text(pre_group):
    parts = []
    summary = pre_group.get("pre_summary", "")
    if summary:
        parts.append("【入科前摘要】\n" + summary)
    for label, field in PRE_CATEGORIES:
        value = pre_group.get(field, "")
        if value:
            parts.append(f"【{label}】\n" + value)
    return "\n\n".join(parts)


def parse_pre_response(text):
    text = (text or "").strip()
    result = {}
    pattern = re.compile(
        r"【(检查|检验|手术|病理)】\s*(.*?)(?=【(?:检查|检验|手术|病理)】|$)",
        re.DOTALL,
    )
    for m in pattern.finditer(text):
        cat = m.group(1)
        content = re.sub(r"\s+", " ", m.group(2)).strip()
        if content and content not in ("无", "无。", "无记录", "未见记录"):
            result[cat] = content
    if not result:
        raise ValueError("no parseable pre-admission summary")
    return result


def find_heading_index(doc, prefix):
    body = doc.element.body
    for i, child in enumerate(body):
        if child.tag == P_TAG and _para_text(child).startswith(prefix):
            return i
    return None


def has_condensed_marker(doc):
    idx = find_heading_index(doc, SECTION2_HEADING)
    idx3 = find_heading_index(doc, SECTION3_HEADING)
    if idx is None:
        return False
    end = idx3 if idx3 is not None else len(doc.element.body)
    for child in list(doc.element.body)[idx:end]:
        if child.tag == P_TAG and CONDENSED_MARKER in _para_text(child):
            return True
    return False


def write_condensed_section(doc, pre_map):
    idx2 = find_heading_index(doc, SECTION2_HEADING)
    idx3 = find_heading_index(doc, SECTION3_HEADING)
    if idx2 is None:
        return
    body = doc.element.body
    if idx3 is None:
        idx3 = len(body)
    for i in range(idx3 - 1, idx2, -1):
        body.remove(body[i])

    temp_doc = Document()
    archive.add_para(
        temp_doc,
        "（本部分已经大模型归纳整理）",
        size=9,
        color=archive.MUTED,
        italic=True,
    )
    counter = 0
    for label, _ in PRE_CATEGORIES:
        content = pre_map.get(label)
        if not content:
            continue
        counter += 1
        archive.add_heading(temp_doc, f"2.{counter} 入科前{label}", 2)
        archive.add_para(temp_doc, content, size=9.2, after=4)

    pos = idx2 + 1
    for child in list(temp_doc.element.body):
        body.insert(pos, deepcopy(child))
        pos += 1


def process_patient(task):
    client, patient_id, output_dir, config, pre_rows, overwrite = task
    output_dir = Path(output_dir)
    pre_group = archive.merge_pre_rows(pre_rows)
    if not pre_group or not pre_group.get("_has_effective_content"):
        return patient_id, "no_pre_content"
    existing = sorted(output_dir.glob(f"{patient_id}_*.docx"))
    if not existing:
        return patient_id, "no_docx"
    docx_path = str(existing[0])
    try:
        doc = Document(docx_path)
        if not overwrite and has_condensed_marker(doc):
            return patient_id, "skipped_existing"

        pre_text = build_pre_text(pre_group)
        pre_text = summ.truncate_daily_text(
            pre_text,
            config.get("max_input_chars", summ.MAX_INPUT_CHARS),
        )
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "患者入科前资料如下：\n" + pre_text},
        ]
        raw = summ.call_llm(
            client,
            config["model"],
            messages,
            max_tokens=config.get(
                "max_tokens", summ.DEFAULT_MAX_TOKENS
            ),
        )
        try:
            pre_map = parse_pre_response(raw)
        except ValueError:
            messages.append(
                {
                    "role": "user",
                    "content": "你上次的输出无法解析。请严格按【检查】【检验】【手术】【病理】四段格式重新输出，不要用 JSON、不要多余说明。",
                }
            )
            raw = summ.call_llm(
                client,
                config["model"],
                messages,
                max_tokens=config.get(
                    "max_tokens", summ.DEFAULT_MAX_TOKENS
                ),
            )
            pre_map = parse_pre_response(raw)

        write_condensed_section(doc, pre_map)
        doc.save(docx_path)
        return patient_id, "condensed"
    except Exception as exc:
        return patient_id, f"failed: {exc}"


def main():
    parser = argparse.ArgumentParser(
        description="Condense pre-admission content (section 2) via LLM."
    )
    parser.add_argument("output_dir")
    parser.add_argument("--workers", type=int, default=16)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--patient-id", default=None)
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
    output_dir = Path(args.output_dir)

    pre_map = archive.load_all_rows(archive.PRE_FILE)

    index_path = output_dir / "patient_archive_index.csv"
    if index_path.exists():
        with index_path.open("r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        patient_ids = [
            r["patient_id"] for r in rows
            if r.get("status") in ("created", "skipped_existing")
        ]
    else:
        patient_ids = sorted(pre_map.keys())

    if args.patient_id:
        patient_ids = [args.patient_id]

    client = OpenAI(base_url=config["base_url"], api_key=config["api_key"])

    tasks = [
        (client, pid, str(output_dir), config, pre_map.get(pid, []), args.overwrite)
        for pid in patient_ids
    ]

    condensed = 0
    skipped = 0
    no_content = 0
    failed = 0

    workers = max(1, int(args.workers or 1))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(process_patient, task): task[1] for task in tasks}
        for future in as_completed(futures):
            pid = futures[future]
            _, status = future.result()
            if status == "condensed":
                condensed += 1
            elif status == "skipped_existing":
                skipped += 1
            elif status == "no_pre_content":
                no_content += 1
            else:
                failed += 1
                print(f"  failed: {pid} {status}")
            total = condensed + skipped + no_content + failed
            if total % 50 == 0 or total == len(tasks):
                print(
                    f"progress {total}/{len(tasks)} condensed={condensed} "
                    f"skipped={skipped} no_content={no_content} failed={failed}",
                    flush=True,
                )

    print(
        f"\nDone. condensed={condensed} skipped={skipped} "
        f"no_content={no_content} failed={failed}"
    )


if __name__ == "__main__":
    main()

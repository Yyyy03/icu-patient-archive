"""Remove the redundant patient-information block from the first daily archive.

The repair is intentionally narrow: only the first ``3.x YYYY-MM-DD 每日档案``
section is inspected, and only its level-three ``患者信息`` heading plus the
content up to the next level-three (or higher) heading is removed.  Later-day
patient-information changes remain intact.  Matching Markdown exports are
repaired with the same boundary rules.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence

from docx import Document
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph


DAILY_HEADING_RE = re.compile(
    r"^3\.\S+\s+\d{4}-\d{2}-\d{2}\s+每日档案$"
)
MARKDOWN_DAILY_RE = re.compile(
    r"^##\s+3\.\S+\s+\d{4}-\d{2}-\d{2}\s+每日档案\s*$"
)
MARKDOWN_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*$")


@dataclass
class RepairResult:
    source: str
    destination: str
    kind: str
    status: str
    removed_elements: int = 0
    detail: str = ""


def _text(value: str) -> str:
    return "".join(str(value or "").split())


def _heading_level(paragraph: Paragraph) -> int | None:
    style_name = str(getattr(paragraph.style, "name", "") or "")
    match = re.search(r"(?:Heading|标题)\s*(\d+)", style_name, re.I)
    if match:
        return int(match.group(1))
    ppr = paragraph._p.pPr
    if ppr is not None:
        outline = ppr.find(qn("w:outlineLvl"))
        if outline is not None:
            raw = outline.get(qn("w:val"))
            if raw is not None and str(raw).isdigit():
                return int(raw) + 1
    return None


def remove_first_day_patient_info_docx(source: Path, destination: Path) -> RepairResult:
    source = Path(source)
    destination = Path(destination)
    document = Document(str(source))
    body = document.element.body
    first_daily_seen = False
    patient_heading = None

    for element in list(body):
        if element.tag != qn("w:p"):
            continue
        paragraph = Paragraph(element, document)
        text = " ".join(str(paragraph.text or "").split())
        level = _heading_level(paragraph)
        if not first_daily_seen:
            if level == 2 and DAILY_HEADING_RE.fullmatch(text):
                first_daily_seen = True
            continue
        if level is not None and level <= 2:
            break
        if level == 3 and _text(text) == "患者信息":
            patient_heading = element
            break

    destination.parent.mkdir(parents=True, exist_ok=True)
    if patient_heading is None:
        shutil.copy2(source, destination)
        return RepairResult(
            source=str(source),
            destination=str(destination),
            kind="docx",
            status="not-present",
            detail=(
                "first daily archive or its patient-information block was not present"
            ),
        )

    removed = 0
    current = patient_heading
    while current is not None:
        next_element = current.getnext()
        if current is not patient_heading and current.tag == qn("w:p"):
            paragraph = Paragraph(current, document)
            level = _heading_level(paragraph)
            if level is not None and level <= 3:
                break
        body.remove(current)
        removed += 1
        current = next_element

    document.save(str(destination))
    return RepairResult(
        source=str(source),
        destination=str(destination),
        kind="docx",
        status="removed",
        removed_elements=removed,
    )


def remove_first_day_patient_info_markdown_text(text: str) -> tuple[str, int]:
    lines = text.splitlines(keepends=True)
    in_first_daily = False
    first_daily_done = False
    removing = False
    removed = 0
    output: list[str] = []

    for line in lines:
        stripped = line.rstrip("\r\n")
        heading = MARKDOWN_HEADING_RE.match(stripped)
        if first_daily_done:
            output.append(line)
            continue
        if not in_first_daily:
            output.append(line)
            if MARKDOWN_DAILY_RE.fullmatch(stripped):
                in_first_daily = True
            continue

        if removing:
            if heading and len(heading.group(1)) <= 3:
                removing = False
                if len(heading.group(1)) <= 2:
                    first_daily_done = True
                output.append(line)
            else:
                removed += 1
            continue

        if heading and len(heading.group(1)) <= 2:
            first_daily_done = True
            output.append(line)
            continue
        if heading and len(heading.group(1)) == 3 and _text(heading.group(2)) == "患者信息":
            removing = True
            removed += 1
            continue
        output.append(line)

    return "".join(output), removed


def remove_first_day_patient_info_markdown(source: Path, destination: Path) -> RepairResult:
    source = Path(source)
    destination = Path(destination)
    original = source.read_text(encoding="utf-8")
    repaired, removed = remove_first_day_patient_info_markdown_text(original)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(repaired, encoding="utf-8")
    return RepairResult(
        source=str(source),
        destination=str(destination),
        kind="markdown",
        status="removed" if removed else "not-present",
        removed_elements=removed,
    )


def discover_files(root: Path, suffix: str) -> list[Path]:
    return sorted(
        path
        for path in root.rglob(f"*{suffix}")
        if not path.name.startswith(("~$", "."))
    )


def _copy_support_files(source_root: Path, output_root: Path) -> None:
    for path in source_root.iterdir():
        if path.name in {"修复后Word", "Markdown"}:
            continue
        destination = output_root / path.name
        if path.is_dir():
            shutil.copytree(path, destination, dirs_exist_ok=True)
        else:
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, destination)


def repair_collection(source_root: Path, output_root: Path) -> dict:
    source_root = source_root.resolve()
    output_root = output_root.resolve()
    if source_root == output_root:
        raise ValueError("source and output roots must be different")
    if output_root.exists():
        raise FileExistsError(f"output directory already exists: {output_root}")

    word_root = source_root / "修复后Word"
    markdown_root = source_root / "Markdown"
    if not word_root.is_dir():
        raise FileNotFoundError(f"missing Word directory: {word_root}")
    if not markdown_root.is_dir():
        raise FileNotFoundError(f"missing Markdown directory: {markdown_root}")

    output_root.mkdir(parents=True)
    _copy_support_files(source_root, output_root)
    results: list[RepairResult] = []
    word_destinations: dict[Path, Path] = {}
    for source in discover_files(word_root, ".docx"):
        relative = source.relative_to(word_root)
        destination = output_root / "修复后Word" / relative
        results.append(remove_first_day_patient_info_docx(source, destination))
        word_destinations[relative.with_suffix(".md")] = destination
    existing_markdown: set[Path] = set()
    for source in discover_files(markdown_root, ".md"):
        relative = source.relative_to(markdown_root)
        existing_markdown.add(relative)
        destination = output_root / "Markdown" / relative
        results.append(remove_first_day_patient_info_markdown(source, destination))

    missing_markdown = sorted(set(word_destinations) - existing_markdown)
    if missing_markdown:
        from repair_post_transfer_archives import document_to_markdown

        for relative in missing_markdown:
            word_path = word_destinations[relative]
            markdown_path = output_root / "Markdown" / relative
            markdown_path.parent.mkdir(parents=True, exist_ok=True)
            markdown_path.write_text(
                document_to_markdown(Document(str(word_path))),
                encoding="utf-8",
            )
            results.append(
                RepairResult(
                    source=str(word_path),
                    destination=str(markdown_path),
                    kind="markdown",
                    status="generated",
                )
            )

    counts: dict[str, int] = {}
    for result in results:
        key = f"{result.kind}_{result.status}"
        counts[key] = counts.get(key, 0) + 1
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_root": str(source_root),
        "output_root": str(output_root),
        "counts": counts,
        "results": [asdict(result) for result in results],
    }
    report_path = output_root / "remove_first_day_patient_info_report.json"
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Remove the patient-information block from the first daily archive "
            "in every Word and Markdown document."
        )
    )
    parser.add_argument("source_root", type=Path)
    parser.add_argument("output_root", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        report = repair_collection(args.source_root, args.output_root)
    except Exception as exc:
        print(f"repair failed: {type(exc).__name__}: {exc}")
        return 1
    print(json.dumps(report["counts"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

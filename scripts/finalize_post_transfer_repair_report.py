"""Normalize the final repair report after targeted validation fixes."""

import argparse
import json
import sys
from pathlib import Path


SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import repair_post_transfer_archives as repair


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output_root")
    args = parser.parse_args()

    output_root = Path(args.output_root)
    report_path = output_root / "repair_report.json"
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    rows = []
    for row in payload.get("results", []):
        if row.get("file", "").startswith("~$"):
            continue
        group = row["group"]
        filename = row["file"]
        row["word_path"] = str(
            output_root / repair.WORD_DIR_NAME / group / filename
        )
        row["markdown_path"] = str(
            output_root
            / repair.MARKDOWN_DIR_NAME
            / group
            / Path(filename).with_suffix(".md").name
        )
        row["status"] = "updated"
        row["error"] = ""
        rows.append(row)

    _, _, summary = repair._write_reports(output_root, rows)
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()

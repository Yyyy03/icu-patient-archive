import sys
from pathlib import Path
from types import SimpleNamespace
import docx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import mirror_db_word as mirror


def test_roundtrip(tmp_path):
    doc = docx.Document()
    for title in ["1. 基本", "2. 背景", "3. 每日", "4. 追溯", mirror.parser.SECTION5_HEADING]:
        doc.add_heading(title, 1)
    src = tmp_path / "input.docx"
    doc.save(src)
    dst = tmp_path / "output.docx"
    summary = dict.fromkeys(mirror.SUMMARY, "示例")
    summary["first_section_type"] = mirror.parser.FIRST_SECTION_TYPES[0]
    day = dict.fromkeys(mirror.FIELDS, "内容")
    day.update(archive_date="2026-01-01",source_info_ids=["1"],source_row_count=1)
    mirror.render(src,dst,[day],summary,set())
    result = docx.Document(dst)
    rows, errors = mirror.parser._parse_daily_sections(result)
    assert not errors
    rows[0].update(mirror.parser._parse_trace_index(result)[day["archive_date"]])
    parsed = SimpleNamespace(is_valid=True,daily_rows=rows,
                             summary_row=mirror.parser._parse_section5(result)[0])
    assert mirror.match(parsed,[day],summary)
    assert not mirror.match(parsed,[dict(day,progress_record="改动")],summary)
    assert not mirror.match(parsed,[dict(day,source_info_ids=["2"])],summary)
    assert not mirror.match(parsed,[],summary)


def test_never_overwrite_user_edit(tmp_path):
    path = tmp_path / "fixture.docx"
    path.write_bytes(b"changed")
    assert mirror.sync((path,[],{"patient_id":"test"},"previous",True))[0]=="local_edit"
    assert path.read_bytes()==b"changed"

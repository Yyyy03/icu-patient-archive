import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

from docx import Document

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

SCRIPT_PATH = SCRIPTS_DIR / "build_patient_archive.py"
SPEC = importlib.util.spec_from_file_location("build_patient_archive", SCRIPT_PATH)
archive = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(archive)

SYNC_PATH = SCRIPTS_DIR / "sync_patient_archives.py"
SYNC_SPEC = importlib.util.spec_from_file_location("sync_patient_archives", SYNC_PATH)
sync_mod = importlib.util.module_from_spec(SYNC_SPEC)
SYNC_SPEC.loader.exec_module(sync_mod)


class ReNumberTests(unittest.TestCase):
    def test_renumber_daily_headings(self):
        doc = Document()
        archive.add_heading(doc, "3.5 2025-04-17 每日档案", 2)
        archive.add_heading(doc, "3.7 2025-04-18 每日档案", 2)
        archive.add_heading(doc, "3.9 2025-04-19 每日档案", 2)

        sync_mod._renumber_daily_headings(doc.element.body)

        texts = [
            sync_mod._para_text(p)
            for p in doc.element.body
            if p.tag == sync_mod.P_TAG and "每日档案" in sync_mod._para_text(p)
        ]
        self.assertEqual(texts, [
            "3.1 2025-04-17 每日档案",
            "3.2 2025-04-18 每日档案",
            "3.3 2025-04-19 每日档案",
        ])

    def test_renumber_handles_placeholder_X(self):
        doc = Document()
        archive.add_heading(doc, "3.1 2025-04-17 每日档案", 2)
        archive.add_heading(doc, "3.X 2025-04-19 每日档案", 2)

        sync_mod._renumber_daily_headings(doc.element.body)

        texts = [
            sync_mod._para_text(p)
            for p in doc.element.body
            if p.tag == sync_mod.P_TAG and "每日档案" in sync_mod._para_text(p)
        ]
        self.assertEqual(texts, [
            "3.1 2025-04-17 每日档案",
            "3.2 2025-04-19 每日档案",
        ])


class InsertTests(unittest.TestCase):
    def test_find_body_child_index(self):
        doc = Document()
        doc.add_paragraph("some text")
        doc.add_paragraph("4. 追溯索引")
        doc.add_paragraph("after")

        idx = sync_mod._find_body_child_index(doc, "4. 追溯索引")
        self.assertEqual(idx, 1)

    def test_find_body_child_index_not_found(self):
        doc = Document()
        doc.add_paragraph("other")

        idx = sync_mod._find_body_child_index(doc, "4. 追溯索引")
        self.assertIsNone(idx)

    def test_insert_before_marker(self):
        doc = Document()
        doc.add_paragraph("before")
        doc.add_paragraph("4. 追溯索引")
        doc.add_paragraph("after")

        source = Document()
        source.add_paragraph("new para 1")
        source.add_paragraph("new para 2")

        idx = sync_mod._find_body_child_index(doc, "4. 追溯索引")
        sync_mod._insert_body_children_before(doc, source, idx)

        texts = [
            sync_mod._para_text(p) for p in doc.element.body if p.tag == sync_mod.P_TAG
        ]
        self.assertEqual(texts, ["before", "new para 1", "new para 2", "4. 追溯索引", "after"])

    def test_insert_at_end_when_no_marker(self):
        doc = Document()
        doc.add_paragraph("first")

        source = Document()
        source.add_paragraph("appended")

        sync_mod._insert_body_children_before(doc, source, len(doc.element.body))

        texts = [
            sync_mod._para_text(p) for p in doc.element.body if p.tag == sync_mod.P_TAG
        ]
        self.assertEqual(texts, ["first", "appended"])


class SyncIntegrationTests(unittest.TestCase):
    def _make_base_docx(self, path, patient_id="P1"):
        pre_rows = [{"pre_info_id": "1", "patient_id": patient_id, "pre_summary": "\u65e0\u3002", "pre_check": ""}]
        post_rows = [
            {
                "patient_id": patient_id, "date": "2025-04-17 00:00:00", "info_id": "101",
                "patient_info": "\u60a3\u8005\u4fe1\u606f\uff1a\u59d3\u540d\uff1a\u6d4b\u8bd5\uff0c\u6027\u522b\uff1a\u7537\uff0c\u5e74\u9f84\uff1a50\u5c81",
                "doctor_advice": "###\u533b\u5631\uff1a\u6c2f\u5316\u94a0\u6ce8\u5c04\u6db2 100ml",
                "monitor": "",
                "llm_day_summary": "",
                "inspection_visit": "",
                "operation_record": "",
                "checkout": "",
                "instrument_test": "",
                "chief_complaint": "",
                "history_illness": "",
            },
            {
                "patient_id": patient_id, "date": "2025-04-18 00:00:00", "info_id": "102",
                "patient_info": "\u60a3\u8005\u4fe1\u606f\uff1a\u59d3\u540d\uff1a\u6d4b\u8bd5\uff0c\u6027\u522b\uff1a\u7537\uff0c\u5e74\u9f84\uff1a50\u5c81",
                "doctor_advice": "",
                "monitor": "",
            },
        ]
        archive.build_document_from_rows(patient_id, pre_rows, post_rows, path)
        return Path(path) / next(Path(path).glob(f"{patient_id}_*.docx")).name

    def test_new_rows_appended_to_existing_docx(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "sync_test"
            out_dir.mkdir()
            docx_path = self._make_base_docx(out_dir, "P1")

            doc = Document(str(docx_path))
            body_texts = [sync_mod._para_text(p) for p in doc.element.body if p.tag == sync_mod.P_TAG]
            daily_count_before = sum(1 for t in body_texts if "\u6bcf\u65e5\u6863\u6848" in t)
            self.assertEqual(daily_count_before, 2)

            new_rows = [
                {
                    "patient_id": "P1", "date": "2025-04-19 00:00:00", "info_id": "103",
                    "patient_info": "\u60a3\u8005\u4fe1\u606f\uff1a\u59d3\u540d\uff1a\u6d4b\u8bd5\uff0c\u6027\u522b\uff1a\u7537\uff0c\u5e74\u9f84\uff1a50\u5c81",
                    "doctor_advice": "###\u533b\u5631\uff1a\u5934\u5b62\u54cc\u916e 2g \u9759\u6ef4",
                    "monitor": "",
                    "llm_day_summary": "",
                    "inspection_visit": "",
                    "operation_record": "",
                    "checkout": "",
                    "instrument_test": "",
                    "chief_complaint": "",
                    "history_illness": "",
                },
            ]

            new_daily = archive.merge_post_rows_by_date(new_rows)
            operation_by_date = archive.index_operation_records_by_calendar_date(new_rows)
            lab_groups_by_date = archive.index_lab_groups_by_calendar_date(new_rows)

            temp_doc = Document()
            archive.configure_document(temp_doc)
            for row in new_daily:
                date_label = row.get("date", "")[:10]
                archive.add_heading(temp_doc, f"3.X {date_label} 每日档案", 2)
                date_ops = operation_by_date.get(date_label, "")
                order_timeline = archive.build_daily_order_timeline(
                    row.get("doctor_advice", ""), date_ops, date_label,
                    timed_order_source=archive.deduplicate_clinical_orders(
                        row.get("doctor_advice", ""), ""
                    ),
                )
                summary_rows = [
                    ("检验异常", "无"),
                    ("监测项目", "无"),
                    ("医嘱/执行记录", archive.summarize_order_timeline(order_timeline)),
                    ("医生查房记录", "未见记录"),
                    ("病程记录", "未见记录"),
                ]
                archive.add_kv_table(temp_doc, summary_rows, widths=(3.6, 12.4), header="每日概览")
                archive.add_heading(temp_doc, "医嘱/执行记录", 3)
                archive.add_record_list(temp_doc, order_timeline, "无。")
                archive.add_heading(temp_doc, "病程记录", 3)
                archive.add_para(temp_doc, "未见本日有效病程记录。", size=9.6, color=archive.MUTED, italic=True)
                archive.add_heading(temp_doc, "检验异常摘要", 3)
                archive.add_lab_section(temp_doc, [], {}, "")
                archive.add_heading(temp_doc, "监测数据", 3)
                archive.add_monitor_section(temp_doc, row)

            insert_idx = sync_mod._find_body_child_index(doc, "4. 追溯索引")
            self.assertIsNotNone(insert_idx)
            sync_mod._insert_body_children_before(doc, temp_doc, insert_idx)
            sync_mod._append_traceability(doc, new_daily)
            sync_mod._renumber_daily_headings(doc.element.body)

            doc.save(str(docx_path))

            doc2 = Document(str(docx_path))
            final_texts = [sync_mod._para_text(p) for p in doc2.element.body if p.tag == sync_mod.P_TAG]
            daily_count_after = sum(1 for t in final_texts if "每日档案" in t)
            self.assertEqual(daily_count_after, 3)
            self.assertIn("3.1 2025-04-17 每日档案", final_texts)
            self.assertIn("3.2 2025-04-18 每日档案", final_texts)
            self.assertIn("3.3 2025-04-19 每日档案", final_texts)
            self.assertIn("头孢哌酮", " ".join(final_texts))

    def test_preserves_section_4_after_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "sync_test2"
            out_dir.mkdir()
            docx_path = self._make_base_docx(out_dir, "P2")

            doc = Document(str(docx_path))
            texts_before = [sync_mod._para_text(p) for p in doc.element.body if p.tag == sync_mod.P_TAG]
            self.assertTrue(any("4. 追溯索引" in t for t in texts_before))

            new_rows = [{
                "patient_id": "P2", "date": "2025-04-19 00:00:00", "info_id": "201",
                "patient_info": "患者信息：姓名：测试2，性别：女，年龄：40岁",
                "doctor_advice": "", "monitor": "",
            }]
            new_daily = archive.merge_post_rows_by_date(new_rows)

            temp_doc = Document()
            archive.configure_document(temp_doc)
            for row in new_daily:
                archive.add_heading(temp_doc, f"3.X {row.get('date','')[:10]} 每日档案", 2)
                archive.add_kv_table(temp_doc, [], widths=(3.6, 12.4))
                archive.add_para(temp_doc, "无。", size=9.6, color=archive.MUTED, italic=True)

            insert_idx = sync_mod._find_body_child_index(doc, "4. 追溯索引")
            sync_mod._insert_body_children_before(doc, temp_doc, insert_idx)
            sync_mod._append_traceability(doc, new_daily)
            sync_mod._renumber_daily_headings(doc.element.body)
            doc.save(str(docx_path))

            doc2 = Document(str(docx_path))
            texts_after = [sync_mod._para_text(p) for p in doc2.element.body if p.tag == sync_mod.P_TAG]
            self.assertTrue(any("4. 追溯索引" in t for t in texts_after))
            trace_idx = next(i for i, t in enumerate(texts_after) if "4. 追溯索引" in t)
            after_trace = texts_after[trace_idx:]
            self.assertTrue(any("2025-04-19" in t for t in after_trace),
                            "New date should appear in traceability section after heading")


if __name__ == "__main__":
    unittest.main()

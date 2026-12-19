import copy
import datetime as dt
import json
from pathlib import Path
import sys
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import gpt_publication_gate as gate
import publish_gpt_review as publisher


def test_focused_evidence_excludes_unrelated_history_and_marks_daily_as_input():
    raw = [{'patient_id': 'test', 'date': '2026-09-01'},
           {'patient_id': 'test', 'date': '2026-10-19'}]
    daily = [{'archive_date': '2026-09-01', 'progress_record': '旧日档'},
             {'archive_date': '2026-10-19', 'progress_record': '新增条目'}]
    old = {key: '旧第五章上下文' for key in gate.FIELDS}
    with mock.patch.object(gate, 'clinical_evidence', return_value=[]) as clinical:
        evidence = gate.incremental_evidence(raw, daily, [], old, ['2026-10-19'])
    assert clinical.call_args.args == ([raw[1]], [], [])
    assert {r['source_id'] for r in evidence} == {'previous_chapter5', 'new_daily:2026-10-19'}
    assert '未经本轮逐字段全文审核' in evidence[-1]['text']
    assert '旧日档' not in json.dumps(evidence, ensure_ascii=False)


def test_focused_evidence_without_raw_input_fails_closed():
    with pytest.raises(gate.ReviewRejected):
        gate.incremental_evidence([], [], [], {}, ['2026-10-19'])


def test_stage_does_not_claim_daily_approval_or_invent_a_historical_snapshot():
    rows = [{'archive_date': '2026-09-01', 'origin': 'docx'},
            {'archive_date': '2026-10-19', 'origin': 'daily_job'}]
    old = {key: '旧第五章' for key in gate.FIELDS}
    old['content_sha256'] = 'old-hash'
    with mock.patch.object(publisher, 'resolve_patient', return_value='test'), \
         mock.patch.object(publisher.db, 'fetch_disease_summary', return_value=old), \
         mock.patch.object(publisher.db, 'fetch_patient_daily_archives', return_value=rows), \
         mock.patch.object(publisher.db, 'daily_set_sha256', return_value='daily-hash'), \
         mock.patch.object(publisher.sync, 'fetch_patient_history_rows', return_value=[]), \
         mock.patch.object(publisher.sync.archive, 'extract_patient_master', return_value={}), \
         mock.patch.object(gate, 'incremental_evidence', return_value=[]) as evidence, \
         mock.patch.object(gate, 'review_and_repair', side_effect=gate.ReviewPending) as review:
        with pytest.raises(gate.ReviewPending):
            publisher.stage(object(), 'anonymous', focus_update=True)
    assert evidence.call_args.args[-1] == ['2026-10-19']
    assert set(review.call_args.args[0]) == {'chapter5'}
    context = review.call_args.kwargs['publication_context']
    assert context['review_scope'] == gate.INCREMENTAL_SCOPE
    assert 'not_reconstructed_historical_snapshot' in context['context_basis']


def test_conflicting_scope_options_are_rejected():
    with pytest.raises(gate.ReviewRejected):
        publisher.stage(object(), 'anonymous', include_daily=True, focus_update=True)


@pytest.mark.parametrize('current_contract', [False, True])
def test_focused_daily_publication_keeps_generator_provenance_and_records_scope(current_contract):
    old = {'content_sha256': 'old', **{k: '历史上下文' for k in gate.FIELDS}}
    prior = {'patient_id': 'test', 'archive_date': '2026-10-18',
             **{k: '原有条目' for k in gate.DAILY_FIELDS}}
    raw = [{'patient_id': 'test', 'date': '2026-10-19'}]
    draft = {k: '新增条目' for k in gate.DAILY_FIELDS}
    chapter = {k: '来源资料' for k in gate.FIELDS}
    chapter['post_transfer_condition'] = ('2026-10-18：继续治疗。\n2026-10-19：继续监测。\n'
                                          '病情发展趋势：截至2026-10-19继续监测。')
    evidence = [{'source_id': 'raw:00001', 'text': '来源资料'}]
    if current_contract:
        evidence.append(publisher.corrections.prepared_input(dt.date(2026, 10, 19), {}, []))
    digest = lambda rows: gate.source_hash([[str(r['archive_date']),
        *(r.get(k, '') for k in gate.DAILY_FIELDS)] for r in rows])
    packet = {'patient_ref': 'anonymous', 'version': gate.VERSION,
              'candidate': {'chapter5': chapter}, 'sources': evidence,
              'candidate_sha256': gate.source_hash({'chapter5': chapter}),
              'evidence_sha256': gate.source_hash(evidence),
              'publication_context': {'kind': 'daily', 'review_scope': gate.INCREMENTAL_SCOPE,
                  'target_date': '2026-10-19', 'daily_draft': draft,
                  'daily_generator_model': 'qwen3.8-27b', 'daily_prompt_version': 'draft-v1',
                  'previous_summary_hash': 'old', 'previous_daily_set_sha256': digest([prior]),
                  'source_rows_sha256': 'raw-hash'}}
    if current_contract:
        packet['publication_context']['source_contract'] = publisher.sync.DAILY_SOURCE_CONTRACT
    final = {'verdict': 'approved', 'issues': [], 'candidate': copy.deepcopy(packet['candidate']),
             'coverage': {f'chapter5.{k}': [{'source_id': 'raw:00001', 'quote': '来源资料'}]
                          for k in gate.FIELDS}}
    decision = {'packet_sha256': gate.source_hash(packet), 'rounds': [final]}
    connection = mock.MagicMock()
    connection.cursor.return_value.__enter__.return_value.fetchone.return_value = {'content_sha256': 'old'}
    with mock.patch.object(publisher, 'resolve_patient', return_value='test'), \
         mock.patch.object(publisher.db, 'fetch_disease_summary', return_value=old), \
         mock.patch.object(publisher.db, 'fetch_patient_daily_archives', return_value=[prior]), \
         mock.patch.object(publisher.db, 'daily_set_sha256', side_effect=digest), \
         mock.patch.object(publisher.sync, 'fetch_patient_history_rows', return_value=raw), \
         mock.patch.object(publisher.sync, 'source_rows_sha256', return_value='raw-hash'), \
         mock.patch.object(publisher.sync.archive, 'extract_patient_master', return_value={}), \
         mock.patch.object(gate, 'incremental_evidence', return_value=evidence), \
         mock.patch.object(publisher.sync, 'build_preprocessed_daily_facts', return_value=({}, {}, [])), \
         mock.patch.object(publisher.sync, 'build_daily_overview', return_value='概况'), \
         mock.patch.object(publisher.sync, 'validate_daily_model_output', side_effect=lambda d,*a,**k:d), \
         mock.patch.object(gate, 'store_receipt') as store, \
         mock.patch.object(publisher.db, 'upsert_daily_archive') as save_daily, \
         mock.patch.object(publisher.db, 'upsert_disease_summary'):
        result = publisher.publish(connection, packet, decision)
    assert result['status'] == 'published_after_current_gpt_approval'
    published = [c.args[1] for c in save_daily.call_args_list if str(c.args[1]['archive_date']) == '2026-10-19'][0]
    assert published['model_name'] == 'qwen3.8-27b'
    assert all(published[k] == draft[k] for k in gate.DAILY_FIELDS)
    assert store.call_args.args[3]['review_scope'] == gate.INCREMENTAL_SCOPE
    assert set(store.call_args.args[3]['rounds'][-1]['candidate']) == {'chapter5'}
    if current_contract:
        baseline = store.call_args.args[3]['correction_baseline']
        assert baseline['daily_content_sha256'] == published['content_sha256']
        assert baseline['source_sha256'] == publisher.corrections.signature(evidence)
    else:
        assert 'correction_baseline' not in store.call_args.args[3]
    connection.commit.assert_called_once()


def test_new_patient_bootstrap_submits_chapter_only_and_retains_daily_provenance(tmp_path):
    import bootstrap_patient_archive as bootstrap
    path = tmp_path / 'initial.docx'
    path.write_bytes(b'synthetic test fixture')
    daily = {'patient_id': 'test', 'archive_date': '2026-10-19', 'daily_overview': '合成概况',
             'origin': 'docx', 'model_name': '', 'generation_status': 'imported',
             **{key: '合成条目' for key in gate.DAILY_FIELDS}}
    parsed = mock.Mock(patient_id='test', daily_rows=[daily],
                       summary_row={key: '合成摘要' for key in gate.FIELDS})
    database = mock.Mock()
    database.prepare_daily_archive.side_effect = lambda row: row
    database.daily_set_sha256.return_value = 'synthetic-hash'
    database.write_archive_batch.return_value = (1, 1)
    with mock.patch.object(bootstrap, 'build_or_reuse_document', return_value=path), \
         mock.patch.object(bootstrap, 'parse_validated_document', return_value=parsed), \
         mock.patch.object(bootstrap.archive, 'extract_patient_master', return_value={}), \
         mock.patch.object(gate, 'review_config', return_value={'backend': 'current_chatgpt'}), \
         mock.patch.object(gate, 'incremental_evidence', return_value=[]), \
         mock.patch.object(gate, 'review_and_repair', side_effect=lambda candidate,*a,**k:(candidate,{})) as review, \
         mock.patch.object(gate, 'store_receipt'):
        bootstrap.ensure_patient_archive(database, mock.Mock(), 'test',
            [{'patient_id': 'test', 'date': '2026-10-19'}], dt.date(2026, 10, 19), tmp_path)
    assert set(review.call_args.args[0]) == {'chapter5'}
    context = review.call_args.kwargs['publication_context']
    assert context['review_scope'] == gate.INCREMENTAL_SCOPE
    assert len(context['bootstrap_document_sha256']) == 64
    published_daily = database.write_archive_batch.call_args.args[1][0]
    assert published_daily['generation_status'] == 'imported'
    assert published_daily['model_name'] == ''

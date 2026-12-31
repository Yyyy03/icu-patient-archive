import copy
import datetime as dt
import json
from pathlib import Path
import sys
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import backfill_patient_archives_db as backfill
import daily_source_corrections as corrections


DAY = dt.date(2026, 11, 20)
PID = 'synthetic-patient'


@pytest.fixture
def snapshots(monkeypatch, tmp_path):
    monkeypatch.setattr(corrections.sync.archive, 'PRE_FILE', tmp_path / 'absent.xlsx')
    target = {'patient_id': PID, 'date': str(DAY), 'info_id': '2',
              'doctor_advice': '继续监测', 'examine': '合成例：原始记录。'}
    prior = {'patient_id': PID, 'date': '2026-11-19', 'info_id': '1', 'examine': '另一日原始记录。'}
    future = {'patient_id': PID, 'date': '2026-11-21', 'info_id': '3', 'examine': '次日记录。'}
    changed = {**target, 'examine': '合成例：补充检查所见。'}
    return [target], [prior, target, future], [prior, changed, future]


def test_same_day_change_detects_without_requeuing_unrelated_dates(snapshots):
    original, other_dates, changed = snapshots
    assert corrections.current_signature(PID, DAY, original) == corrections.current_signature(PID, DAY, other_dates)
    assert corrections.current_signature(PID, DAY, changed) != corrections.current_signature(PID, DAY, other_dates)


def test_cross_day_lab_change_detected_with_literal_timestamp(snapshots):
    original, other_dates, _ = snapshots
    other_dates[-1]['checkout'] = '###检验:血气分析 2026-11-20 18:05:00 动脉血:乳酸 2.5mmol/L 高;'
    assert corrections.current_signature(PID, DAY, original) != corrections.current_signature(PID, DAY, other_dates)


def baseline_row(original):
    return {'patient_id': PID, 'archive_date': DAY, 'source_sha256': corrections.sync.source_rows_sha256(original),
            'baseline_version': corrections.SIGNATURE_VERSION, 'content_sha256': 'content-v1',
            'baseline_content': 'content-v1', 'baseline_hash': corrections.current_signature(PID, DAY, original)}


def test_normal_backfill_queues_changed_existing_day_and_clears_after_new_receipt(snapshots, monkeypatch):
    original, _, changed = snapshots
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchall.return_value = [baseline_row(original)]
    monkeypatch.setattr(corrections.sync, 'fetch_patient_history_rows', lambda *_: changed)
    monkeypatch.setattr(backfill, 'pending', lambda *_: {PID: [DAY + dt.timedelta(days=1)]})
    groups, stats = backfill.pending_with_corrections(connection, DAY, DAY + dt.timedelta(days=1))
    assert groups[PID] == [DAY, DAY + dt.timedelta(days=1)]
    assert stats['detected_days'] == 1
    connection.commit.assert_not_called()

    cursor.fetchall.return_value = [baseline_row(changed)]
    groups, stats = backfill.pending_with_corrections(connection, DAY, DAY + dt.timedelta(days=1))
    assert groups[PID] == [DAY + dt.timedelta(days=1)]
    assert stats['unchanged_days'] == 1
    assert not stats['detected_days']


@pytest.mark.parametrize('missing_source', [True, False])
def test_missing_source_or_baseline_is_unresolved_and_never_queued(snapshots, monkeypatch, tmp_path, missing_source):
    original, other_dates, _ = snapshots
    connection = MagicMock()
    row = {**baseline_row(original), 'baseline_version': None, 'baseline_content': None}
    connection.cursor.return_value.__enter__.return_value.fetchall.return_value = [row]
    monkeypatch.setattr(corrections.sync, 'fetch_patient_history_rows', lambda *_: [] if missing_source else other_dates)
    groups, stats = corrections.plan(connection, DAY, DAY, tmp_path)
    assert not groups
    assert stats['missing_target_days' if missing_source else 'unavailable_baselines'] == 1
    assert corrections.has_unresolved(stats)


def test_recent_selection_keeps_prior_day_corrections(snapshots,monkeypatch,tmp_path):
    original,_,changed=snapshots
    connection=MagicMock()
    cursor=connection.cursor.return_value.__enter__.return_value
    cursor.fetchall.return_value=[baseline_row(original),dict(baseline_row(original),patient_id='other')]
    fetch=MagicMock(return_value=changed)
    monkeypatch.setattr(corrections.sync,'fetch_patient_history_rows',fetch)
    groups,stats=corrections.plan(connection,DAY,DAY+dt.timedelta(days=55),tmp_path,patient_scope={PID})
    fetch.assert_called_once_with(connection,[PID])
    assert groups=={PID:[DAY]} and stats['eligible_days']==1


def test_legacy_baseline_requires_the_full_published_receipt_packet_hash(snapshots, tmp_path):
    original, _, _ = snapshots
    facts, _, identifiers = corrections.sync.build_preprocessed_daily_facts(PID, DAY, original)
    sources = corrections.gate.incremental_evidence(original, [], [PID], None, [DAY],
                                                    source_contract=corrections.sync.DAILY_SOURCE_CONTRACT)
    sources.append(corrections.prepared_input(DAY, facts, identifiers))
    packet = {'status': 'pending_current_chatgpt', 'sources': sources}
    row = {'patient_id': PID, 'packet_sha256': corrections.gate.source_hash(packet)}
    saved = copy.deepcopy(packet)
    saved['status'] = 'published_after_deepseek_approval'
    path = tmp_path / (corrections.sync.patient_log_reference(PID) + '_published.json')
    path.write_text(json.dumps(saved), encoding='utf-8')
    assert corrections.legacy_signature(tmp_path, row) == corrections.current_signature(PID, DAY, original)
    saved['sources'][0]['text'] += 'tampered'
    path.write_text(json.dumps(saved), encoding='utf-8')
    assert corrections.legacy_signature(tmp_path, row) is None


def test_restage_same_prose_preserves_review_packet_for_prior_source(monkeypatch, tmp_path):
    gate = corrections.gate
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gate, 'review_config', lambda: {'backend': 'deepseek_api'})
    context = {'source_contract': corrections.sync.DAILY_SOURCE_CONTRACT}
    for text in ('first source', 'corrected source', 'corrected source'):
        with pytest.raises(gate.ReviewPending):
            gate.review_and_repair({'chapter5': {}}, [{'source_id': 'raw:01', 'text': text}],
                                   'anonymous', publication_context=context)
    packets = [json.loads(path.read_text('utf-8')) for path in Path('output/gpt_review_queue').glob('*.json')]
    assert {packet['sources'][0]['text'] for packet in packets} == {'first source', 'corrected source'}
    assert len(packets) == 2

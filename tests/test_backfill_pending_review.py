import datetime as dt
import json
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import backfill_patient_archives_db as job


@pytest.fixture
def pending(monkeypatch, tmp_path):
    day = dt.date(2026, 10, 20)
    sources = [{"source_id": "new_daily:2026-10-20", "text": 'input: {"progress_record":"draft"}'}]
    candidate = {"chapter5": {"post_transfer_condition": "unreviewed"}}
    packet = {"status": "pending_current_chatgpt", "version": job.sync.publication_gate.VERSION,
              "candidate": candidate, "sources": sources,
              "candidate_sha256": job.sync.publication_gate.source_hash(candidate),
              "evidence_sha256": job.sync.publication_gate.source_hash(sources),
              "publication_context": {"kind": "daily", "target_date": str(day),
                  "review_scope": job.sync.publication_gate.INCREMENTAL_SCOPE,
                  "previous_summary_hash": "old", "previous_daily_set_sha256": "daily-old",
                  "source_rows_sha256": "old-source-set", "daily_draft": {"progress_record": "draft"},
                  "daily_generator_model": "qwen3.8-27b"}}
    queue = tmp_path / "output/gpt_review_queue"
    queue.mkdir(parents=True)
    path = queue / "anonymous_packet.json"
    path.write_text(json.dumps(packet), encoding="utf-8")
    monkeypatch.setattr(job, "ROOT", tmp_path)
    monkeypatch.setattr(job.sync, "patient_log_reference", lambda _: "anonymous")
    monkeypatch.setattr(job.db, "fetch_disease_summary", lambda *_: {"content_sha256": "old"})
    monkeypatch.setattr(job.db, "daily_set_sha256", lambda _: "daily-old")
    monkeypatch.setattr(job.sync.archive, "extract_patient_master", lambda *_: {})
    monkeypatch.setattr(job.sync, "source_rows_sha256", lambda _: "new-source-set")
    monkeypatch.setattr(job.sync.publication_gate, "review_config", lambda: {"backend": "current_chatgpt"})
    monkeypatch.setattr(job.sync.publication_gate, "incremental_evidence", lambda *_: sources)
    review = Mock(side_effect=job.sync.publication_gate.ReviewPending("pending"))
    monkeypatch.setattr(job.sync.publication_gate, "review_and_repair", review)
    return day, packet, path, review


def test_identical_scoped_draft_restages_without_generation(pending):
    day, packet, _, review = pending
    with pytest.raises(job.sync.publication_gate.ReviewPending):
        job.reuse_pending_review(None, "private", day, [], [])
    args, kwargs = review.call_args
    assert args[0] == packet["candidate"]
    assert kwargs["publication_context"]["source_rows_sha256"] == "new-source-set"
    assert kwargs["publication_context"]["daily_generator_model"] == "qwen3.8-27b"


@pytest.mark.parametrize("mutation", ["snapshot", "tampered", "approved", "date"])
def test_invalid_cache_is_not_reused(pending, mutation):
    day, packet, path, review = pending
    if mutation == "snapshot":
        packet["publication_context"]["previous_summary_hash"] = "changed"
    elif mutation == "tampered":
        packet["candidate"]["chapter5"]["post_transfer_condition"] = "changed"
    elif mutation == "approved":
        packet["status"] = "approved"
    else:
        packet["publication_context"]["target_date"] = "2026-10-19"
    path.write_text(json.dumps(packet), encoding="utf-8")
    assert job.reuse_pending_review(None, "private", day, [], []) is False
    review.assert_not_called()


def test_changed_scoped_evidence_requires_fresh_generation(pending, monkeypatch):
    day, _, _, review = pending
    monkeypatch.setattr(job.sync.publication_gate, "incremental_evidence", lambda *_: [])
    assert job.reuse_pending_review(None, "private", day, [], []) is False
    review.assert_not_called()


def test_run_patient_does_not_create_model_client_for_pending(pending, monkeypatch):
    day, _, _, review = pending
    connection = Mock()
    monkeypatch.setattr(job.db, "connect_database", lambda: connection)
    monkeypatch.setattr(job.sync, "fetch_patient_history_rows", lambda *_: [])
    monkeypatch.setattr(job.db, "fetch_patient_daily_archives", lambda *_: [])
    monkeypatch.setattr(job, "audit", Mock())
    client = Mock()
    monkeypatch.setattr(job.sync, "create_model_client", client)
    assert job.run_patient("private", [day], None, None) == (0, 0)
    client.assert_not_called()
    review.assert_called_once()

def test_saved_pending_draft_survives_lost_connection_cleanup(pending,monkeypatch):
    day,_,_,review=pending
    connection=Mock();connection.rollback.side_effect=RuntimeError('lost connection')
    monkeypatch.setattr(job.db,'connect_database',lambda:connection)
    monkeypatch.setattr(job.sync,'fetch_patient_history_rows',lambda *_:[])
    monkeypatch.setattr(job.db,'fetch_patient_daily_archives',lambda *_:[])
    audit=Mock();monkeypatch.setattr(job,'audit',audit)
    client=Mock();monkeypatch.setattr(job.sync,'create_model_client',client)
    assert job.run_patient('synthetic',[day],None,None)==(0,0)
    assert audit.call_args.args[1]['status']=='pending_current_gpt_review'
    client.assert_not_called();review.assert_called_once()

import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import audit_incremental_publications as audit
import gpt_publication_gate as gate


def receipt(body, model='codex-gpt-current', verdict='approved', issues=None):
    return {
        'standard_version': gate.VERSION, 'reviewer_model': model,
        'receipt_json': json.dumps({'rounds': [{'verdict': verdict,
            'issues': issues or [], 'candidate': body}]}),
    }


def test_model_generated_is_not_reviewed():
    body = {'daily_2026-10-19': {'orders_execution': '测试记录'}}
    assert not audit.matching_daily_approvals([receipt(body, model='DeepSeek-V4-Flash')])


def test_chapter_only_review_does_not_approve_daily():
    assert not audit.matching_daily_approvals([receipt({'chapter5': {'first_section_type': '转入原因'}})])


def test_revision_or_outstanding_issue_does_not_approve():
    body = {'daily_2026-10-19': {'orders_execution': '测试记录'}}
    assert not audit.matching_daily_approvals([receipt(body, verdict='revise')])
    assert not audit.matching_daily_approvals([receipt(body, issues=['需核对'])])


def test_approved_dated_body_can_be_compared_with_current_row():
    body = {'orders_execution': '测试记录'}
    result = audit.matching_daily_approvals([receipt({'daily_2026-10-19': body})])
    assert result['2026-10-19'] == [body]


def test_undated_daily_receipt_is_not_assigned_to_an_arbitrary_day():
    assert not audit.matching_daily_approvals([receipt({'daily': {'orders_execution': '测试记录'}})])

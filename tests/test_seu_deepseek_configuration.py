"""The explicitly authorized gateway must preserve the publication gate."""
import os
from unittest import mock

import pytest

import gpt_publication_gate as gate
import publish_gpt_review as publisher


@pytest.mark.parametrize('endpoint,model,accepted',[
    ('https://openapi.seu.edu.cn/v1','DeepSeek-V4.1-Flash',True),
    ('https://api.deepseek.com/v1','DeepSeek-V4.1-Flash',False),
    ('https://openapi.seu.edu.cn/v1','DeepSeek-V4-Flash',False),
    ('https://openapi.seu.edu.cn/v1/','DeepSeek-V4-Flash',False),
    ('https://openapi.seu.edu.cn/v1','deepseekv4-flash',False),
    ('https://openapi.seu.edu.cn/v1','deepseek-v4-pro',False),
    ('https://api.deepseek.com/v1','deepseekv4-flash',False),
    ('https://example.invalid/v1','deepseekv4-flash',False),
    ('http://openapi.seu.edu.cn/v1','deepseekv4-flash',False),
])
def test_only_authorized_endpoint_model_pairs(endpoint,model,accepted):
    values={'PATIENT_ARCHIVE_REVIEW_PROVIDER':'deepseek',
            'PATIENT_ARCHIVE_REVIEW_BASE_URL':endpoint,
            'PATIENT_ARCHIVE_REVIEW_MODEL':model,
            'PATIENT_ARCHIVE_REVIEW_API_KEY':'synthetic-test-key'}
    with mock.patch.dict(os.environ,values,clear=True):
        if accepted:
            assert gate.review_config()['backend']=='deepseek_api'
            assert gate.review_config()['model']==model
        else:
            with pytest.raises(gate.ReviewUnavailable):gate.review_config()


def test_existing_guard_is_upgraded_and_historical_models_remain_valid():
    connection=mock.MagicMock();cursor=connection.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value={'action_sql':gate.DEEPSEEK_VERSION+" ('deepseek-flash','deepseek-v4-pro')"}
    gate.install_database_guard(connection)
    created=[call.args[0] for call in cursor.execute.call_args_list if call.args[0].startswith('CREATE TRIGGER')]
    assert len(created)==2
    for sql in created:
        assert all("'"+model+"'" in sql for model in gate.DEEPSEEK_MODELS)
        assert 'SIGNAL SQLSTATE' in sql and 'publication_sha256' in sql and 'daily_set_sha256' in sql
    connection.commit.assert_called_once()


def test_current_guard_is_not_dropped_again():
    connection=mock.MagicMock();cursor=connection.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value={'action_sql':gate.DEEPSEEK_VERSION+repr(sorted(gate.DEEPSEEK_MODELS))}
    gate.install_database_guard(connection)
    assert not any(call.args[0].startswith(('DROP TRIGGER','CREATE TRIGGER')) for call in cursor.execute.call_args_list)


def test_gateway_model_is_subject_to_deepseek_origin_check(monkeypatch):
    packet={'version':gate.VERSION,'candidate':{},'sources':[]}
    packet.update(evidence_sha256=gate.source_hash([]),candidate_sha256=gate.source_hash({}))
    decision={'packet_sha256':gate.source_hash(packet),'reviewer_model':'DeepSeek-V4-Flash','review_origin':'fabricated'}
    monkeypatch.setattr(gate,'review_config',lambda:{'backend':'deepseek_api','model':'DeepSeek-V4-Flash'})
    with pytest.raises(gate.ReviewRejected,match='来源与当前配置不匹配'):
        publisher.publish(mock.Mock(),packet,decision)


def test_gateway_review_uses_its_supported_reasoning_parameter():
    parameters=gate.review_request_parameters({'backend':'deepseek_api','base_url':'https://openapi.seu.edu.cn/v1','model':'DeepSeek-V4.1-Flash'})
    assert parameters['max_tokens']==32768
    assert parameters['reasoning_effort']=='none'
    assert 'extra_body' not in parameters
    assert parameters['response_format']=={'type':'json_object'}
    legacy=gate.review_request_parameters({'backend':'deepseek_api','base_url':'https://api.deepseek.com','model':'deepseek-v4-pro'})
    assert legacy['extra_body']=={'thinking':{'type':'disabled'}}

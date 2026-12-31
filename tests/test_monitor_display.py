import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import monitor_display as display
import parallel_archive_service as service

RAW = ('模式：23:00 有创；次日00:00 有创\n'
       '氧浓度 %：23:00 40；次日00:00 35\n'
       '心率：23:00 81；次日01:00 未测')


def test_verify_time_value_roundtrip():
    text = display.sync.compact_monitor(RAW)
    assert display.verify(RAW,text)==4
    assert '心率：23:00 81；次日01:00 未测' in text
    assert display.sync.compact_monitor(text)==text


@pytest.mark.parametrize('a,b',[('次日00:00','00:00'),('40；35','35；40'),('有创','无创'),
                               ('氧浓度 %','氧浓度'),('40；35','35'),('未测','正常')])
def test_block_corrupt_projection(a,b):
    text = display.sync.compact_monitor(RAW)
    with pytest.raises(ValueError):
        display.verify(RAW,text.replace(a,b))


def test_projection_invalidated_by_source_and_format_changes():
    assert 'a.content_sha256=BINARY m.original_digest' in display.VIEW_SQL
    assert 'SHA2(a.monitoring_data,256)=m.monitor_digest' in display.VIEW_SQL
    assert 'SHA2(m.display_text,256)=m.display_digest' in display.VIEW_SQL


def test_low_pressure_decreases_faster_than_recovery():
    adjust=service.adjust_limit
    for err in ['RateLimitError','InternalServerError','APITimeoutError','SlowGateway']:
        assert adjust(4,4,err,'held_or_failed',60,0)==(3,60)
        assert adjust(3,4,err,'generation_failed',120,60)==(2,120)
    assert adjust(2,4,None,'published_verified',299,0)==(2,0)
    assert adjust(2,4,None,'published_verified',300,0)==(3,300)
    assert adjust(4,4,None,'published_verified',600,0)==(4,0)

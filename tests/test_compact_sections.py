import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from compact_sections import compact_sections


def check(key, original, expected):
    raw = {key: original, 'other': '原文'}
    result = compact_sections(raw)
    assert result == {key: expected, 'other': '原文'}
    assert raw[key] == original
    assert compact_sections(result) == result


def test_orders_keep_dose_rate_and_nonexecution():
    raw = '[药甲] 08:00 1 mg 2 ml/h；[药甲] 10:00 1 mg 2 ml/h；[药甲] 12:00 2 mg 未执行'
    # Ambiguous nested time groups fall back to unchanged text.
    check('orders_execution', raw, raw)
    check('orders_execution', raw.replace('] ', '] 12-01 '),
          '[药甲]：12-01 08:00 1 mg 2 ml/h；12-01 10:00 1 mg 2 ml/h；[药甲] 12-01 12:00 2 mg 未执行')


def test_labs_keep_specimen_flags_and_times():
    stamp = '2026-12-01 12:00:00 '
    a, b = stamp+'动脉血 ', stamp+'静脉血 '
    extra = '；'+b+'钠 135 mmol/L；次日00:00 钠 130 mmol/L 低'
    check('abnormal_labs_summary', a+'钠 148 mmol/L 高；'+a+'氯 110 mmol/L 高'+extra,
          a.strip()+'：钠 148 mmol/L 高；氯 110 mmol/L 高'+extra)


def test_progress_preserves_context():
    d = '2026-12-01 '
    raw = d+'08:00 未发热\n'+d+'09:00 发热\n'+d+'10:00 复核2026-11-30检查'
    check('progress_record', raw, '2026-12-01：\n08:00 未发热\n09:00 发热\n'+d+'10:00 复核2026-11-30检查')


def test_orders_keep_repeated_times():
    check('orders_execution', '吸痰 08:00；吸痰 08:00；吸痰 10:00', '吸痰 08:00、08:00、10:00')

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from audit_icu_departures import audit_rows


def source(pid, hospital, departure, *, ward='重症医学科病区', kind='转出'):
    return {'patient_id': pid, 'date': '2026-11-21',
            'patient_info': f'住院号：{hospital}，病区：{ward}，出科时间：{departure}，出科类型：{kind}'}


def test_explicit_same_row_link_keeps_literal_departure_and_deduplicates():
    first = source('syn01', 'syn01', '2026-11-20 23:55:00 标签说明')
    report = audit_rows([first, first, source('syn02', 'syn02', '2026-11-20 00:00:00', ward='普通病区')])
    assert report['counts']['rows_linking_hospital_number_to_icu_departure'] == 2
    assert report['counts']['departure_rows_without_explicit_icu_ward'] == 1
    assert report['observed_patient_hospital_pair_status'] == {'unique_observed_icu_departure': 1}
    assert not report['verified_complete_stay_intervals']
    assert not report['verified_report_availability_times']


def test_no_arbitrary_selection_for_repeated_stays_or_colliding_hospital_numbers():
    rows = [source('syn01', 'enc01', '2026-11-19 09:00:00'),
            source('syn01', 'enc01', '2026-11-20 10:00:00'),
            source('syn02', 'enc02', '2026-11-20 12:00:00'),
            source('syn03', 'enc02', '2026-11-20 13:00:00')]
    assert audit_rows(rows)['observed_patient_hospital_pair_status'] == {
        'multiple_icu_departures': 1, 'hospital_number_shared_by_source_patient_ids': 2}


def test_rejects_multiple_or_invalid_timestamps_and_conflicting_labels():
    rows = [source('syn01', 'enc01', '2026-11-19 09:00:00 / 2026-11-20 09:00:00'),
            source('syn02', 'enc02', '2026-11-32 10:00:00'),
            source('syn03', 'enc03', '2026-11-20 12:00:00，出科时间：2026-11-20 13:00:00')]
    counts = audit_rows(rows)['counts']
    assert counts['ambiguous_departure_time_rows'] == 2
    assert counts['incomplete_or_conflicting_departure_rows'] == 1

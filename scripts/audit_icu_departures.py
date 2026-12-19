"""Read-only audit of explicit hospitalization and ICU departures in daily source rows."""

import argparse
from collections import Counter, defaultdict
import datetime as dt
import json
from pathlib import Path
import re


LABELS = ('住院号', '病区', '出科时间', '出科类型')
FIELDS = {label: re.compile(rf'(?:^|[，,；;。\s]){label}\s*[:：]\s*([^，,；;。\r\n]+)')
          for label in LABELS}
ICU_WARD = re.compile(r'(?<![A-Za-z])(?:[A-Z]?ICU)(?![A-Za-z])|重症|危重症|加强监护', re.I)
TIMESTAMP = re.compile(r'\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}')


def read_fields(text):
    if isinstance(text, bytes):
        text = text.decode('utf-8', errors='replace')
    return {key: {match.strip() for match in pattern.findall(text or '') if match.strip()}
            for key, pattern in FIELDS.items()}


def audit_rows(rows):
    counts = Counter()
    departures = defaultdict(set)
    hospital_patients = defaultdict(set)
    patient_hospitals = defaultdict(set)
    for row in rows:
        counts['source_rows_examined'] += 1
        fields = read_fields(row['patient_info'])
        numbers, wards, times, kinds = (fields[key] for key in LABELS)
        pid = row['patient_id']
        if len(numbers) == 1 and pid:
            number = next(iter(numbers))
            hospital_patients[number].add(pid)
            patient_hospitals[pid].add(number)
            counts['explicit_hospital_number_rows'] += 1
            counts['hospital_number_equals_patient_id_rows'] += number == pid
        if not times:
            continue
        counts['rows_with_departure_time_field'] += 1
        if not pid or len(numbers) != 1 or len(wards) != 1 or len(times) != 1 or len(kinds) > 1:
            counts['incomplete_or_conflicting_departure_rows'] += 1
            continue
        ward = next(iter(wards))
        if not ICU_WARD.search(ward):
            counts['departure_rows_without_explicit_icu_ward'] += 1
            continue
        value = next(iter(times))
        timestamp_parts = TIMESTAMP.findall(value)
        if (len(timestamp_parts) != 1 or not value.startswith(timestamp_parts[0])
                or (len(value) > 19 and not value[19].isspace())):
            counts['ambiguous_departure_time_rows'] += 1
            continue
        try:
            timestamp = dt.datetime.fromisoformat(timestamp_parts[0])
        except ValueError:
            counts['ambiguous_departure_time_rows'] += 1
            continue
        counts['rows_linking_hospital_number_to_icu_departure'] += 1
        number = next(iter(numbers))
        departures[(pid, number)].add((ward, timestamp.isoformat(), next(iter(kinds), '')))

    status = Counter()
    for (pid, number), events in departures.items():
        if len(hospital_patients[number]) != 1:
            status['hospital_number_shared_by_source_patient_ids'] += 1
        elif len({(ward, timestamp) for ward, timestamp, _ in events}) != 1:
            status['multiple_icu_departures'] += 1
        elif len({kind for _, _, kind in events if kind}) > 1:
            status['conflicting_departure_types'] += 1
        else:
            status['unique_observed_icu_departure'] += 1

    return {'counts': dict(counts), 'observed_patient_hospital_pair_status': dict(status),
            'source_patient_ids_with_multiple_observed_hospital_numbers':
                sum(len(numbers) > 1 for numbers in patient_hospitals.values()),
            'verified_complete_stay_intervals': False, 'verified_report_availability_times': False}


SOURCE_QUERY = ('SELECT info_id, patient_id, patient_info, date FROM patient_info '
                'WHERE date >= %s AND date < %s')


def main():
    import backfill_patient_archives_db as settings
    from pymysql.cursors import SSDictCursor

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--from-date', type=dt.date.fromisoformat, required=True)
    parser.add_argument('--through-date', type=dt.date.fromisoformat, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.from_date > args.through_date:
        parser.error('from-date is later than through-date')
    output = args.output.resolve()
    settings.configure()
    connection = settings.db.connect_database()
    try:
        with connection.cursor() as cur:
            cur.execute('SET TRANSACTION READ ONLY')
            cur.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
        with connection.cursor(SSDictCursor) as cur:
            cur.execute(SOURCE_QUERY, (args.from_date, args.through_date + dt.timedelta(days=1)))
            audit = audit_rows(cur)
    finally:
        connection.close()
    audit.update(from_date=str(args.from_date), through_date=str(args.through_date),
                 source_query=SOURCE_QUERY, read_only=True, source_rows_exported=0)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(audit, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(audit, ensure_ascii=True))


if __name__ == '__main__':
    main()

"""Deterministic checks for literal source mappings and explicit measurements."""
import hashlib
import json
import re
from decimal import Decimal


def exact_key(fact):
    return fact['statement'], tuple(sorted(fact['source_ids']))


def collapse_exact(facts):
    """Keep the first exact assertion and retain every original ID."""
    retained = {}
    aliases = {}
    for fact in facts:
        key = exact_key(fact)
        if key not in retained:
            retained[key] = fact
        aliases[fact['fact_id']] = retained[key]['fact_id']
    return list(retained.values()), aliases


_MEASUREMENT = re.compile(
    r'(?P<name>[\u4e00-\u9fffA-Za-z][\u4e00-\u9fffA-Za-z0-9_-]{0,27}?)\s*[:：=]?\s*'
    r'(?P<op><=|>=|[<>≤≥])?\s*(?P<value>-?(?:\d+(?:\.\d+)?|\.\d+))'
    r'(?![\d.^:])\s*(?P<unit>(?:[μµu]g|mg|g|mmol|mol|mL|ml|L|IU)/(?:min|hr|h|kg|min|dL|L|ml|mL)'
    r'|mmHg|kPa|℃|%|小时|分钟|次/分)?(?![\d.^:])'
)
_SPECIMEN = re.compile(r'动脉血|静脉血|全血|血浆|血清|尿液|脑脊液|胸腔积液|腹水')
_CLOCK_TIME = re.compile(r'(?<!\d)(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?(?!\d)')


def clock_times(text):
    return {':'.join(value.split(':')[:2]).zfill(5) for value in _CLOCK_TIME.findall(text)}


def measurements(text):
    for match in _MEASUREMENT.finditer(text):
        name = match['name'].casefold()
        # Short labels such as 钠/钾 immediately followed by a value are valid.
        operator = {'≤': '<=', '≥': '>='}.get(match['op'], match['op'] or '')
        unit = (match['unit'] or '').casefold().replace('µ', 'μ').replace('ug/', 'μg/')
        yield name, operator, Decimal(match['value']), unit


def measurement_mismatches(statement, source_texts):
    """Test recognizable triples only. Unrecognized clinical syntax needs semantic review."""
    originals = [item for text in source_texts for item in measurements(text)]
    for label, op, value, unit in measurements(statement):
        matches = [item[1:] for item in originals if item[0] == label]
        if matches and (op, value, unit) not in matches:
            yield {'item': label, 'operator': op, 'value': str(value), 'unit': unit}
    # For a single observation with explicit context, compare the value,
    # specimen and time as one record. Do not guess which clause owns a time
    # or specimen when a sentence mentions several.
    proposed=list(measurements(statement))
    if len(proposed)!=1:
        return
    specimens=set(_SPECIMEN.findall(statement))
    times=clock_times(statement)
    if len(specimens)>1 or len(times)>1 or not (specimens or times):
        return
    originals_with_context=[]
    for text in source_texts:
        for line in text.splitlines():
            if proposed[0] in measurements(line):
                line_specimens=set(_SPECIMEN.findall(line))
                line_times=clock_times(line)
                if len(line_specimens)<=1 and len(line_times)<=1 and (not specimens or line_specimens) and (not times or line_times):
                    originals_with_context.append((line_specimens,line_times))
    if originals_with_context and not any(
        (not specimens or specimens==original_specimens) and (not times or times==original_times)
        for original_specimens,original_times in originals_with_context
    ):
        yield {'item':proposed[0][0], 'specimen':next(iter(specimens),None),
               'source_time':next(iter(times),None)}


def revision_changes(before, after):
    old = {f['fact_id']: f for f in before['facts']} if before else {}
    new = {f['fact_id']: f for f in after['facts']}
    return [
        {'fact_id': key, 'action': 'added' if key not in old else 'removed' if key not in new else 'modified',
         'before': old.get(key), 'after': new.get(key)}
        for key in sorted(old.keys() | new.keys()) if old.get(key) != new.get(key)
    ]


def stable_digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()

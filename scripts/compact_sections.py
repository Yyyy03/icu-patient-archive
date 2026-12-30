"""Lossless grouping for model-generated daily sections, before chapter review."""
import re

_DATE = r"(?:19|20)\d{2}-\d\d-\d\d"
_CLOCK = r"(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?"
_LAB = re.compile(fr"({_DATE} {_CLOCK} (?:动脉血|静脉血|血清|血浆|全血|尿液|脑脊液|胸腔积液|腹水|末梢血|痰液|混合静脉血)) (.+)")
_ORDER = re.compile(fr"(.+?) ((?:次日)?(?:\d\d-\d\d )?{_CLOCK})( .+)?")
_TIMED = re.compile(fr"({_CLOCK}) (.+)")
_PROGRESS = re.compile(fr"({_DATE}) ({_CLOCK} .+)")
_STAMP = re.compile(fr"{_CLOCK}|{_DATE}")


def _groups(line, key):
    out = []
    current = None
    parts = []

    def emit():
        if not current or len(parts) < 2:
            out.extend(parts)
            return
        prefix, suffix = current
        inner = [p[len(prefix):len(p)-len(suffix)] for p in parts]
        if key == 'abnormal_labs_summary':
            out.append(prefix.rstrip() + '：' + '；'.join(inner))
        elif key == 'progress_record':
            out.append(prefix.rstrip() + '：' + '；'.join(inner))
        else:
            if prefix and suffix:
                # Keep every time bound to its own dose and infusion rate.
                out.append(prefix.rstrip()+'：'+'；'.join(x+suffix for x in inner))
            else:
                out.append(prefix + '、'.join(inner) + suffix)

    for part in line.split('；'):
        group = None
        if key == 'abnormal_labs_summary':
            match = _LAB.fullmatch(part)
            if match and not _STAMP.search(match[2]):
                group = (match[1]+' ', '')
        elif key == 'progress_record':
            match = _PROGRESS.fullmatch(part)
            if match and len(_STAMP.findall(match[2])) == 1:
                group = (match[1]+' ', '')
        else:
            match = _TIMED.fullmatch(part)
            if match and not _STAMP.search(match[2]):
                group = ('', ' '+match[2])
            else:
                match = _ORDER.fullmatch(part)
                if match and (not match[3] or re.fullmatch(r'\[[^\[\]]+\]',match[1])) and not _STAMP.search(match[1]+(match[3] or '')):
                    group = (match[1]+' ', match[3] or '')
        if group != current:
            emit()
            parts = []
            current = group
        parts.append(part)
    emit()
    return '；'.join(out)


_HEADER = re.compile(fr"([一-龥]{{0,10}} ?\d{{4}}[-/]\d{{2}}[-/]\d{{2}}) ({_CLOCK}.*)")


def _progress_headers(lines):
    out = []
    prev = None
    for line in lines:
        match = _HEADER.fullmatch(line)
        label = match[1] if match and not re.search(r'\d{4}[-/]\d', match[2]) else None
        if label and label == prev:
            if not grouped:
                out[-1] = label+'：\n'+out[-1][len(label)+1:]
            out.append(match[2])
            grouped = True
        else:
            out.append(line)
            grouped = False
        prev = label
    return out


def _compact_once(sections):
    result = dict(sections)
    for key in ('orders_execution', 'abnormal_labs_summary', 'progress_record'):
        if key not in result:
            continue
        lines = []
        for line in result[key].split('\n'):
            if key == 'orders_execution' and '：' in line:
                title, body = line.split('：',1)
                if _TIMED.match(body):
                    lines.append(title+'：'+_groups(body,key))
                    continue
            lines.append(_groups(line,key))
        if key == 'progress_record':
            lines = _progress_headers(lines)
        result[key] = '\n'.join(lines)
    return result

def compact_sections(sections):
    # Ambiguous nested headings must never be regrouped on a second pass.
    result = _compact_once(sections)
    for key, value in _compact_once(result).items():
        if value != result[key]:
            result[key] = sections[key]
    return result

"""Lossless, domain-specific review windows into frozen evidence.

The index is navigation only. Every final reviewer still sees the complete
ordered sources and the exact candidate; no module can authorise a release.
"""
from collections import defaultdict
import json
import re

LAYOUT = "daily_modules_v3"
GROUPS = {
    'orders': ('doctor_advice', 'orders_execution'),
    'measurements': ('checkout', 'examine', 'instrument_test', 'monitor',
                     'abnormal_labs_summary', 'monitoring_data'),
    'course': ('inspection_visit', 'operation_record', 'surgery_record',
               'patient_info', 'progress_record', 'rounds_record', 'daily_overview')
}
FIELD_TO_GROUP = {k:name for name,keys in GROUPS.items() for k in keys}
POLICY = """
分模块核查目标日后再交叉复核。module_index 内的编号区间仅作定位，coverage 只列明确选中的单个编号，不写区间。同一片段可能涵盖相邻字段。所有证据都在 sources，按原文上下文判断。
orders 核对药物剂量、途径、开停与实际执行。measurements 核对标本、单位、数值、监测时序与关键变化。course 核对查房、病程、手术、转折与去向。跨栏比对关键事件和否定语境，不能用一栏缺项否定另一栏明确记录。
严重冲突无法消解必须 blocked。实质错漏列出依据并一次修好。仅排版、等义措辞、合理简写、在不同栏目已有准确表述，不修订。没有新增关键检查时沿用检查栏，日行或趋势已有的结果无需重复搬入检查栏。仅在确实需要时修改相关栏目，避免反复扩写。max_chars 是容许上限，趋势上限只算末行。超限才要求缩写，优先合并同标本同单位重复描述。保留真实变化和所有日期，禁止截断或捏造。无法安全缩写须 blocked。"""


def limits(days):
    return (3200,2600) if days>=14 else (2200,2000)


def field_ranges(text):
    """Read top-level JSON positions with a real decoder, even for escaped values."""
    decoder=json.JSONDecoder()
    pos=text.find('{')
    if pos<0:
        return []
    pos+=1
    ranges=[]
    def skip(offset):
        while offset<len(text) and text[offset].isspace():
            offset+=1
        return offset
    try:
        while True:
            pos=skip(pos)
            if text[pos]=='}':
                return ranges if not text[pos+1:].strip() else []
            name,end=decoder.raw_decode(text,pos)
            if not isinstance(name,str) or text[skip(end)]!=':':
                return []
            value_start=skip(skip(end)+1)
            _,end=decoder.raw_decode(text,value_start)
            ranges.append((pos,end,FIELD_TO_GROUP.get(name,'course')))
            pos=skip(end)
            if text[pos]==',':
                pos+=1
            elif text[pos]!='}':
                return []
    except (IndexError,ValueError):
        return []


def by_module(segments):
    """Retain original citation IDs. Include both sides of a field boundary."""
    per_source=defaultdict(list)
    groups={name:[] for name in GROUPS}
    for part in segments:
        sid=part['original_source_id']
        if sid.startswith(('raw:','raw_crossday:','new_daily:')):
            per_source[sid].append(part)
    for sid,parts in per_source.items():
        cross=sid.startswith('raw_crossday:')
        ranges=[] if cross else field_ranges(''.join(p['text'] for p in parts))
        for part in parts:
            names={name for lo,hi,name in ranges if lo<part['end'] and part['start']<hi}
            if not names:
                names={'measurements' if cross else 'course'}
            for name in groups:
                if name in names:
                    groups[name].append(part)
    return groups


def module_index(segments):
    def intervals(parts):
        runs=[]
        for p in parts:
            i=int(p['citation_id'][1:])
            if runs and i==runs[-1][1]+1:
                runs[-1][1]=i
            else:
                runs.append([i,i])
        return [f'C{a:06d}-C{b:06d}' if a!=b else f'C{a:06d}' for a,b in runs]
    return {k:intervals(v) for k,v in by_module(segments).items()}


def ineffective(before, after):
    """Ignore incidental horizontal spaces except inside quantities and times."""
    def norm(field):
        return re.sub(r'(?<=[\u4e00-\u9fff，。；、])[ \t]+(?=[\u4e00-\u9fff，。；、])','',field)
    return all(norm(v)==norm(after['chapter5'][k]) for k,v in before['chapter5'].items())


def windows(segments, budget=18000):
    """Bound per-module probes, retaining one neighbouring span on long splits."""
    for name,parts in by_module(segments).items():
        batch=[]
        used=0
        for p in parts:
            entry={k:p[k] for k in ('original_source_id','citation_id','text')}
            cost=len(json.dumps(entry,ensure_ascii=False))+1
            if cost>budget:
                raise ValueError('single span exceeds module budget')
            if used+cost>budget:
                yield name,batch
                tail=len(json.dumps(batch[-1],ensure_ascii=False))+1
                batch=[batch[-1]] if tail+cost<=budget and len(batch)>1 else []
                used=tail if batch else 0
            batch.append(entry)
            used+=cost
        if batch:
            yield name,batch

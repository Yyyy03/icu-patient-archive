"""Lossless raw lab drafts, including normal/negative/zero observations.

Embedded source timestamps are not promoted to event_time or available_time:
their upstream semantics remain unresolved. These drafts are not publishable
standard facts and never carry a SUPPORTED label.
"""
import hashlib
import re

HEADER=re.compile(r'^(?P<name>.+?)\s+(?P<time>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\s+(?P<sample>[^:：;；]{1,30})[:：](?P<item>.*)$',re.S)
NUMERIC=re.compile(r'^(?P<name>.+?)\s+(?P<value>[<>≤≥]?-?\d+(?:\.\d+)?)(?P<unit>[^\s]*)\s+(?P<status>高危急|低危急|正常|阴性|阳性|高|低)$')
QUALITATIVE=re.compile(r'^(?P<name>.+?)\s+(?P<status>阴性|阳性|正常)$')
TEXTUAL_RESULT=re.compile(r'^(?P<name>.+?)\s+(?P<value>\S+)\s+(?P<status>高危急|低危急|正常|阴性|阳性|高|低)$')
UNFLAGGED_NUMERIC=re.compile(r'^(?P<name>.+?)\s+(?P<value>[<>≤≥]?-?\d+(?:\.\d+)?)(?P<unit>[A-Za-zμµ%°×^/0-9]+)?$')


def extract_raw_lab_observations(text, *, source_id):
    if not isinstance(text,str) or not isinstance(source_id,str) or not source_id.strip():
        raise ValueError('Original text and stable source ID required')
    version=hashlib.sha256(text.encode()).hexdigest()
    context=None;observations=[];unparsed=[];segments=[]
    for match in re.finditer(r'[^;；]+[;；]*|[;；]+',text):
        raw=match.group();segments.append(raw)
        payload=raw.rstrip(';；').strip()
        payload=re.sub(r'^\s*#+\s*检验[:：]\s*','',payload)
        header=HEADER.match(payload)
        if header:
            context={'test_name':header['name'],'source_timestamp':header['time'],'specimen':header['sample']}
            payload=header['item'].strip()
        reference={'source_id':source_id,'source_sha256':version,'start':match.start(),'end':match.end(),'quote':raw}
        parsed=NUMERIC.match(payload) or UNFLAGGED_NUMERIC.match(payload)
        textual=TEXTUAL_RESULT.match(payload) if not parsed else None
        qualitative=QUALITATIVE.match(payload) if not parsed and not textual else None
        if not context or not (parsed or textual or qualitative):
            unparsed.append({'source_ref':reference,'reason':'UNPARSED_OR_NO_GROUP_HEADER','reported_context':context});continue
        fields=(parsed or textual or qualitative).groupdict()
        unit=fields.get('unit') or ''
        ambiguity=bool(parsed and (re.search(r'\d+10\^\d',payload) or unit.startswith('^')))
        raw_value=fields.get('value',fields.get('status'))
        raw_literal=raw_value+unit if parsed else raw_value
        observations.append({**context,'name':fields['name'].lstrip('*'),'raw_value':raw_value,
                             'raw_unit':unit or None,'source_status':fields.get('status'),
                             'parse_status':'AMBIGUOUS_NUMERIC_POWER' if ambiguity else 'PARSED_DRAFT',
                             'value':None if ambiguity else raw_value,
                             'raw_result_literal':raw_literal,'numeric_unit_boundary_confirmed':not ambiguity,
                             'raw_value_is_unconfirmed_parser_fragment':ambiguity,
                             'event_time':None,'record_time':None,'available_time':None,
                             'time_semantics':'UPSTREAM_MAPPING_REQUIRED','verification_status':'UNREVIEWED',
                             'standard_fact_ready':False,'source_ref':reference})
    if ''.join(segments)!=text:raise ValueError('Raw laboratory source span coverage failure')
    return {'observations':observations,'unparsed_segments':unparsed,'source_sha256':version,
            'all_characters_accounted':True,'publication_approved':False}

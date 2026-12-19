"""Lossless source spans selected by the model, never automatic fact support.

The model selects fixed IDs. This module expands only that explicit selection
into the exact frozen source substring required by publication validation.
"""
import copy
import hashlib

def sha(text):return hashlib.sha256(text.encode('utf-8')).hexdigest()

def build(evidence, maximum=600):
    segments=[];lookup={}
    for source in evidence:
        text=source['text'];start=0
        while start<len(text):
            end=min(start+maximum,len(text))
            if end<len(text):
                boundary=max(text.rfind('。',start+maximum//2,end),text.rfind('；',start+maximum//2,end),text.rfind('\n',start+maximum//2,end))
                if boundary>=start:end=boundary+1
                if len(text)-end<4:end=len(text)
            citation_id=f'C{len(segments)+1:06d}'
            segment=dict(citation_id=citation_id,original_source_id=source['source_id'],
                start=start,end=end,text=text[start:end])
            segments.append(segment);lookup[citation_id]=segment;start=end
    return segments,lookup

def materialize(result,lookup,evidence):
    """No fuzzy matching, invented quote, candidate edit or verdict edit."""
    output=copy.deepcopy(result);bindings=[]
    if not isinstance(output,dict) or not isinstance(output.get('coverage'),dict):return output,bindings
    originals={s['source_id']:s['text'] for s in evidence}
    for field,entries in output['coverage'].items():
        if not isinstance(entries,list):continue
        for index,item in enumerate(entries):
            selection=item if isinstance(item,str) else item.get('citation_id') if isinstance(item,dict) else None
            if selection is None:continue
            if (not isinstance(selection,str) or isinstance(item,dict) and set(item)!={'citation_id'} or selection not in lookup):
                raise ValueError('引用片段编号不存在或结构不符')
            segment=lookup[selection];original=originals.get(segment['original_source_id'])
            if original is None or original[segment['start']:segment['end']]!=segment['text']:
                raise ValueError('冻结原文片段或位置哈希发生变化')
            output['coverage'][field][index]={'source_id':segment['original_source_id'],'quote':segment['text']}
            bindings.append(dict(field=field,citation_id=selection,native_encoding='id_string' if isinstance(item,str) else 'id_object',source_id=segment['original_source_id'],
                start=segment['start'],end=segment['end'],quote_sha256=sha(segment['text']),source_text_sha256=sha(original)))
    return output,bindings

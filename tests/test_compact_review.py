import sys
from pathlib import Path
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import gpt_publication_gate as gate


def test_compact_preserves_clinical_evidence_and_original_offsets():
    ctx=dict(kind='daily',source_contract='v1',target_date='2026-01-02')
    evidence=[dict(source_id=k,text=v) for k,v in [
        ('raw:1','23:59 未用药，00:01 给药 0.5 mg。'*90),
        ('prepared_day_facts','生成用工作表'),
        ('raw_crossday:1','静脉血 2 mmol/L'),
        ('previous_chapter5','既往摘要'),
        ('new_daily:2026-01-02','日档')]]
    segments,_=gate.source_citations.build(evidence)
    kept=gate.compact_segments(evidence,ctx,segments)
    assert len(kept)==len(segments)-1
    lookup={p['citation_id']:p for p in kept}
    for p in kept:
        row=next(x for x in evidence if x['source_id']==p['original_source_id'])
        assert p['text']==row['text'][p['start']:p['end']]
    hidden=next(p for p in segments if p not in kept)
    with pytest.raises(ValueError):
        gate.source_citations.materialize({'coverage':{'key':[hidden['citation_id']]}},lookup,evidence)
    with pytest.raises(gate.ReviewRejected):
        gate.compact_segments(evidence,ctx,segments[1:])
    assert gate.compact_segments(evidence,{},segments) is None
    assert gate.compact_segments(evidence[1:],ctx,segments) is None
    assert gate.compact_segments(evidence,dict(ctx,target_date='2026-01-03'),segments) is None


def test_replay_rejects_altered_raw_even_with_updated_file_digest(tmp_path, monkeypatch):
    import json, hashlib
    import publish_gpt_review as pub
    monkeypatch.chdir(tmp_path)
    ctx=dict(kind='daily',source_contract='test',target_date='2026-01-02')
    sources=[dict(source_id=k,text='synthetic text') for k in
             ['raw:1','prepared_day_facts','new_daily:2026-01-02']]
    segments,lookup=gate.source_citations.build(sources)
    kept=gate.compact_segments(sources,ctx,segments)
    candidate={'chapter5':{'field':'synthetic'}}
    packet=dict(candidate=candidate,sources=sources,publication_context=ctx)
    native=dict(verdict='revise',candidate=candidate,issues=['test'],
                coverage={'chapter5.field':[{'citation_id':kept[0]['citation_id']}]})
    reviewed,bindings=gate.source_citations.materialize(native,lookup,sources)
    path=tmp_path/'output/deepseek_review/wire/test.json'
    path.parent.mkdir(parents=True)
    layout='daily_without_worksheet_v1'
    binding=dict(input_layout=layout,native_wire_file=str(path),bindings=bindings,
                 native_result_sha256=gate.source_hash(native))
    original=dict(rounds=[reviewed],citation_rounds=[binding],reviewer_base_url='test',
                  reviewer_model='test',citation_span_manifest_sha256=gate.source_hash(segments))
    def replay():
        request=dict(candidate=candidate,sources=kept,input_layout=layout)
        choice=dict(message=dict(content=json.dumps(native)),finish_reason='stop')
        wire=dict(base_url='test',parameters=dict(model='test'),response=dict(choices=[choice]),
                  messages=[dict(content=json.dumps(request))])
        path.write_text(json.dumps(wire),encoding='utf8')
        binding['native_wire_sha256']=hashlib.sha256(path.read_bytes()).hexdigest()
        pub.verify_native_rounds(packet,original,'test')
    replay()
    kept[0]['text']='altered'
    with pytest.raises(gate.ReviewRejected):
        replay()

"""Stage evidence for current ChatGPT, or publish its exact approved revision."""
import argparse
import datetime as dt
import hashlib
import json
from pathlib import Path

import backfill_patient_archives_db as settings
import patient_archive_db as db
import sync_patient_archives_db as sync
import gpt_publication_gate as gate
import daily_source_corrections as corrections


def resolve_patient(connection, reference):
    with connection.cursor() as cur:
        cur.execute('SELECT patient_id FROM icu_disease_summary UNION SELECT patient_id FROM patient_info')
        matches=[r['patient_id'] for r in cur.fetchall() if sync.patient_log_reference(r['patient_id'])==reference]
    if len(matches)!=1: raise gate.ReviewRejected('匿名引用无法唯一定位')
    connection.commit()
    return matches[0]


def stage(connection, reference, include_daily=False, focus_update=False):
    if include_daily and focus_update:
        raise gate.ReviewRejected('聚焦第五章审核不能同时要求每日全文签审')
    pid=resolve_patient(connection,reference)
    old=db.fetch_disease_summary(connection,pid)
    rows=db.fetch_patient_daily_archives(connection,pid)
    raw=sync.fetch_patient_history_rows(connection,[pid])
    master=sync.archive.extract_patient_master(raw,[],pid)
    identifiers=[pid,master.get('姓名',''),master.get('住院号','')]
    if not old or not rows: raise gate.ReviewRejected('没有完整入科后病历；进入原始资料补充队列')
    proposal={'chapter5':{k:sync.deidentify_text(str(old.get(k,'') or ''),identifiers) for k in gate.FIELDS}}
    if include_daily:
        for row in rows:
            proposal['daily_'+str(row['archive_date'])[:10]]={k:sync.deidentify_text(str(row.get(k,'') or sync.NO_RECORD),identifiers) for k in gate.DAILY_FIELDS}
    context={'kind':'historical','previous_summary_hash':old['content_sha256'],
             'previous_daily_set_sha256':db.daily_set_sha256(rows),'source_rows_sha256':sync.source_rows_sha256(raw)}
    if focus_update:
        dates=sorted({str(r['archive_date'])[:10] for r in rows if r.get('origin')!='docx'})
        if not dates:
            raise gate.ReviewRejected('该患者没有增量条目；不将普通历史病例冒充增量更新审核')
        context.update(review_scope=gate.INCREMENTAL_SCOPE, review_dates=dates,
                       context_basis='current_stored_chapter5_before_repair_not_reconstructed_historical_snapshot')
        evidence=gate.incremental_evidence(raw,rows,identifiers,old,dates)
    else:
        evidence=gate.clinical_evidence(raw,rows,identifiers)
    gate.review_and_repair(proposal,evidence,reference,publication_context=context)


def verify_native_rounds(packet, original, endpoint):
    """Verify that each accepted round came from an unchanged native reply."""
    rounds=original['rounds']
    bindings=original.get('citation_rounds',[])
    sources=packet['sources']
    segments,lookup=gate.source_citations.build(sources)
    if (len(bindings)!=len(rounds) or original.get('reviewer_base_url','').rstrip('/')!=endpoint
        or original.get('citation_span_manifest_sha256')!=gate.source_hash(segments)):
        raise gate.ReviewRejected('审核凭证缺少对应的实际请求和冻结原文片段')
    wire_root=(Path.cwd()/'output/deepseek_review/wire').resolve()
    previous=packet['candidate']
    used=set()
    for reviewed,binding in zip(rounds,bindings):
        wire=Path(binding.get('native_wire_file','')).resolve()
        if not wire.is_relative_to(wire_root) or wire in used or not wire.is_file():
            raise gate.ReviewRejected('缺少独立审核的原始调用文件')
        used.add(wire)
        raw_wire=wire.read_bytes()
        if hashlib.sha256(raw_wire).hexdigest()!=binding.get('native_wire_sha256'):
            raise gate.ReviewRejected('原始审核调用指纹不匹配')
        try:
            value=json.loads(raw_wire)
            request=json.loads(value['messages'][-1]['content'])
            choice=value['response']['choices'][0]
            native=gate.parse_review_response(choice['message']['content'])
            expected,round_lookup=segments,lookup
            layout=binding.get('input_layout')
            if request.get('input_layout')!=layout or layout not in (None,'daily_without_worksheet_v1',gate.concise.LAYOUT,gate.modules.LAYOUT):
                raise gate.ReviewRejected('审核输入版本不一致')
            if layout:
                expected=gate.compact_segments(sources,packet['publication_context'],segments)
                if not expected:
                    raise gate.ReviewRejected('无法验证精简审核输入')
                round_lookup={x['citation_id']:x for x in expected}
            if layout==gate.modules.LAYOUT:
                dates=request.get("publication_requirements",{}).get("expected_archive_dates")
                days=len(dates) if dates else gate.chapter_lengths(previous)[1]
                trend,exam=gate.modules.limits(days)
                if (endpoint!=gate.SEU_ENDPOINT or request.get('module_index')!=gate.modules.module_index(expected)
                        or request.get('max_chars')!={'trend':trend,'transfer_exam_results':exam}
                        or len(value['messages'])!=2 or value['messages'][0]!={'role':'system',
                            'content':gate.modular_system()+gate.DAILY_CONTEXT_NOTE}
                        or value['messages'][1]['role']!='user'
                        or sorted(request.get('required_coverage_keys',[]))!=sorted('chapter5.'+k for k in gate.FIELDS)):
                    raise gate.ReviewRejected('分模块审核来源索引、提示词或字数约束不符')
            if layout in (gate.concise.LAYOUT,gate.modules.LAYOUT):
                if (set(previous)!={'chapter5'} or set(previous['chapter5'])!=set(gate.FIELDS)
                        or request.get('target_date')!=packet['publication_context']['target_date']
                        or choice['message'].get('refusal')):
                    raise gate.ReviewRejected('精简审核与原稿或目标日不一致')
                expected=gate.concise.grouped(expected)
                if json.dumps(request['sources'],ensure_ascii=False)!=json.dumps(expected,ensure_ascii=False):
                    raise gate.ReviewRejected('原始片段或顺序不一致')
            expanded,selected=gate.expand_review(native,layout,round_lookup,sources)
            valid=(value['base_url'].rstrip('/')==endpoint
                   and value['parameters']['model']==original['reviewer_model']
                   and ((original['reviewer_model'] not in gate.BOOTSTRAP_MODELS and not gate.official_backfill.get())
                        or value['response']['model']==original['reviewer_model'])
                   and request['candidate']==previous and request['sources']==expected
                   and choice['finish_reason']=='stop'
                   and gate.source_hash(native)==binding.get('native_result_sha256')
                   and expanded==reviewed and selected==binding.get('bindings'))
        except (KeyError,TypeError,IndexError,ValueError,AttributeError) as exc:
            raise gate.ReviewRejected('原始审核请求或返回格式无效') from exc
        if not valid:
            raise gate.ReviewRejected('原始审核请求、引文与精确审核结论不一致')
        previous=reviewed['candidate']


def api_provenance(packet,decision,candidate):
    strict=bool(packet.get('publication_context',{}).get('source_contract')) or decision.get('reviewer_model') in gate.BOOTSTRAP_MODELS
    if not decision.get('api_receipt_sha256'):
        if strict:raise gate.ReviewRejected('当前待审稿须绑定实际DeepSeek调用凭证')
        return {}
    base=(Path.cwd()/'output/gpt_review_receipts').resolve()
    name=decision.get('api_receipt_file') or str(base/(packet['patient_ref']+'_'+gate.source_hash(candidate)+'.json'))
    path=Path(name).resolve()
    if not path.is_relative_to(base) or not path.is_file():
        raise gate.ReviewRejected('缺少实际API审核凭证或凭证路径不合法')
    original=json.loads(path.read_text('utf-8'))
    if (gate.source_hash(original)!=decision['api_receipt_sha256'] or original['rounds']!=decision['rounds']
        or original['reviewer_model']!=decision['reviewer_model']
        or original['candidate_sha256']!=gate.source_hash(candidate)
        or original['evidence_sha256']!=packet['evidence_sha256']):
        raise gate.ReviewRejected('实际API审核凭证与待发布精确稿或来源不匹配')
    if strict:
        if original.get('publication_context')!=packet['publication_context']:
            raise gate.ReviewRejected('实际API审核的目标日或来源配置与待审稿不一致')
        verify_native_rounds(packet,original,gate.review_config()['base_url'].rstrip('/'))
    fields=['citation_mode','citation_span_manifest_sha256','citation_rounds','reviewer_base_url']
    result={key:original[key] for key in fields if key in original}
    result.update(api_receipt_sha256=decision['api_receipt_sha256'],api_receipt_file=str(path.relative_to(Path.cwd().resolve())),
        coverage_representation='Model-selected immutable source spans materialized to exact original quotes; candidate, verdict and issues unchanged.' if original.get('citation_mode') else 'Native verbatim citations')
    return result


def section_title_error(packet, candidate):
    """The first section is a Word heading, not a free-text medical field."""
    from import_patient_archives_to_db import FIRST_SECTION_TYPES
    original=packet.get('candidate',{}).get('chapter5',{})
    fields=candidate.get('chapter5',{})
    if 'first_section_type' not in original and 'first_section_type' not in fields:
        return None
    title=fields.get('first_section_type')
    expected=original.get('first_section_type')
    # Older database headings may predate the Word template. Leave a valid
    # stored heading untouched on incremental updates, never expand it.
    if (packet.get('publication_context',{}).get('kind')!='bootstrap'
            and title==expected and isinstance(title,str) and 0<len(title)<=64):
        return None
    if title not in FIRST_SECTION_TYPES or (expected in FIRST_SECTION_TYPES and title!=expected):
        return 'first_section_type 只能是原有规范标题，转入前病情和原因应完整写入 transfer_before_or_reason，禁止截断。'
    return None


def publish(connection, packet, decision):
    if packet.get('version')!=gate.VERSION or decision.get('packet_sha256')!=gate.source_hash(packet):
        raise gate.ReviewRejected('审核文件版本或待审稿哈希不匹配')
    if packet['evidence_sha256']!=gate.source_hash(packet['sources']) or packet['candidate_sha256']!=gate.source_hash(packet['candidate']):
        raise gate.ReviewRejected('审核证据或候选正文被改变')
    reviewer=decision.get('reviewer_model','codex-gpt-current')
    extra_backfill=reviewer in gate.BOOTSTRAP_MODELS and packet.get('publication_context',{}).get('kind')!='bootstrap'
    if extra_backfill and not gate.permitted_backfill_review(packet['publication_context'],reviewer,gate.backfill_cutoff.get()):
        raise gate.ReviewRejected('Additional reviewer outside authorised scope')
    is_deepseek=reviewer in gate.DEEPSEEK_MODELS
    if is_deepseek and (gate.review_config().get('backend')!='deepseek_api' or reviewer!=gate.review_config()['model'] or decision.get('review_origin')!=gate.review_origin(reviewer)):
        raise gate.ReviewRejected('DeepSeek审核来源与当前配置不匹配')
    if not is_deepseek and gate.review_config().get('backend')=='deepseek_api':
        raise gate.ReviewRejected('用户已停止GPT发布；须使用DeepSeek实际审核结论')
    standard=gate.DEEPSEEK_VERSION if is_deepseek else gate.VERSION
    candidate=packet['candidate']
    rounds=decision.get('rounds',[])
    if not rounds: raise gate.ReviewRejected('没有当前GPT审核结论')
    approved=False
    for result in rounds:
        gate.check_response(result,candidate,packet['sources'])
        gate.check_daily_source_coverage(result,packet.get('publication_context',{}),packet['sources'])
        # A separate DeepSeek check may revoke a provisional approval and revise.
        # Preserve that full history; the final exact candidate still needs approval.
        if (approved and not is_deepseek) or result['verdict']=='blocked': raise gate.ReviewRejected('审核轮次无效或需人工核对')
        candidate=result['candidate']
        approved=result['verdict']=='approved'
    if is_deepseek and len(rounds)<2:
        raise gate.ReviewRejected('DeepSeek须独立二次请求复核精确稿')
    if not approved: raise gate.ReviewRejected('最终稿没有通过全部质量门禁')
    title_error=section_title_error(packet,candidate)
    if title_error: raise gate.ReviewRejected(title_error)
    provenance=api_provenance(packet,decision,candidate) if is_deepseek else {}
    proof=provenance.get('citation_rounds') or []
    flexible=bool(proof and packet.get('publication_context',{}).get('kind')=='daily'
                  and packet['publication_context'].get('source_contract')
                  and proof[-1].get('input_layout')==gate.modules.LAYOUT)
    problems=gate.local_gate(candidate,flexible=True) if flexible else gate.local_gate(candidate)
    if problems:
        raise gate.ReviewRejected('最终稿没有通过全部质量门禁')
    pid=resolve_patient(connection,packet['patient_ref'])
    # Recheck evidence and published snapshot inside the publication transaction.
    with connection.cursor() as cur:
        cur.execute('SELECT content_sha256 FROM icu_disease_summary WHERE patient_id=%s FOR UPDATE',(pid,))
        current=cur.fetchone()
    old=db.fetch_disease_summary(connection,pid)
    daily=db.fetch_patient_daily_archives(connection,pid)
    raw=sync.fetch_patient_history_rows(connection,[pid])
    context=packet['publication_context']
    if gate.official_backfill.get() and not gate.official_allowed(context,reviewer,gate.backfill_cutoff.get()):
        raise gate.ReviewRejected('官方补建范围不匹配')
    if extra_backfill or gate.official_backfill.get():
        end=gate.backfill_cutoff.get()
        target=context['target_date']
        now=dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
        cutoff=now.date()-dt.timedelta(days=1 if now.hour>=8 else 2)
        if (end!=cutoff or context.get('source_contract')!=sync.DAILY_SOURCE_CONTRACT
                or any(str(r['archive_date'])[:10]==target for r in daily)
                or not any(str(end-dt.timedelta(days=29))<=str(r['date'])[:10]<=str(end) for r in raw)):
            raise gate.ReviewRejected('补建范围或目标日期发生变化，须重新排队')
    expected_raw=raw
    if context['kind']=='bootstrap':
        expected_raw=[r for r in raw if str(r.get('date',''))[:10]<=context['target_date']]
    if (current or {}).get('content_sha256','')!=context['previous_summary_hash'] or db.daily_set_sha256(daily)!=context['previous_daily_set_sha256'] or sync.source_rows_sha256(expected_raw)!=context['source_rows_sha256']:
        raise gate.ReviewRejected('审核后原文或已发布版本变化；必须重新审核')
    if context['kind']=='historical':
        master=sync.archive.extract_patient_master(raw,[],pid)
        identifiers=[pid,master.get('姓名',''),master.get('住院号','')]
        current_evidence=(gate.incremental_evidence(raw,daily,identifiers,old,context['review_dates'])
                          if context.get('review_scope')==gate.INCREMENTAL_SCOPE
                          else gate.clinical_evidence(raw,daily,identifiers))
        if gate.source_hash(current_evidence)!=packet['evidence_sha256']:
            raise gate.ReviewRejected('审核后证据改变，包括入科前源文件；必须重新审核')
    master=sync.archive.extract_patient_master(expected_raw,[],pid)
    identifiers=[pid,master.get('姓名',''),master.get('住院号','')]
    if context.get('review_scope')==gate.INCREMENTAL_SCOPE:
        fresh_evidence=gate.incremental_evidence(expected_raw,daily,identifiers,old,
            context.get('review_dates') or [context['target_date']],
            **({'source_contract': context['source_contract']} if context.get('source_contract') else {}))
    else:
        fresh_evidence=gate.clinical_evidence(expected_raw,daily,identifiers)
    only_original=lambda sources:[s for s in sources if s['source_id'].startswith('raw')]
    if gate.source_hash(only_original(fresh_evidence))!=gate.source_hash(only_original(packet['sources'])):
        raise gate.ReviewRejected('审核后的原始证据发生变化；拒绝发布过期审核')
    indexed={str(r['archive_date'])[:10]:dict(r) for r in daily}
    target=context.get('target_date')
    correction_baseline = None
    if context['kind']=='bootstrap' and context.get('review_scope')==gate.INCREMENTAL_SCOPE:
        import bootstrap_patient_archive as bootstrap
        root=bootstrap.configured_output_root().resolve()
        documents=bootstrap._existing_documents(root,pid)
        if len(documents)!=1 or hashlib.sha256(documents[0][1].read_bytes()).hexdigest()!=context.get('bootstrap_document_sha256'):
            raise gate.ReviewRejected('初建Word输入发生变化或缺失，须重新审核第五章')
        parsed=bootstrap.parse_validated_document(documents[0][1],root)
        if parsed.patient_id!=pid or sorted(str(r['archive_date'])[:10] for r in parsed.daily_rows)!=context['review_dates']:
            raise gate.ReviewRejected('初建Word患者或日期范围变化')
        for row in parsed.daily_rows:
            item=dict(row)
            item.update({key:sync.deidentify_text(str(item.get(key) or sync.NO_RECORD),identifiers)
                         for key in gate.DAILY_FIELDS})
            item['daily_overview']=sync.deidentify_text(str(item.get('daily_overview') or ''),identifiers)
            item.pop('content_sha256',None)
            indexed[str(item['archive_date'])[:10]]=db.prepare_daily_archive(item)
    if context['kind']=='daily' and context.get('review_scope')==gate.INCREMENTAL_SCOPE:
        # The exact generated daily input is bound into the reviewed packet,
        # but is NOT labelled as independently GPT-reviewed daily prose.
        draft=context.get('daily_draft')
        if not isinstance(draft,dict) or set(draft)!=set(gate.DAILY_FIELDS):
            raise gate.ReviewRejected('缺少第五章更新所依赖的每日候选输入')
        day=dt.date.fromisoformat(target)
        facts,stats,fact_identifiers=sync.build_preprocessed_daily_facts(pid,day,raw)
        if context.get('source_contract') == sync.DAILY_SOURCE_CONTRACT:
            prepared = corrections.prepared_input(day, facts, fact_identifiers)
            if prepared not in packet['sources']:
                raise gate.ReviewRejected('审核后目标日整理输入变化，须重新审核')
            correction_baseline = corrections.signature([*only_original(fresh_evidence), prepared])
        validated_daily=sync.validate_daily_model_output(draft,day,identifiers,source_facts=facts)
        if validated_daily!=draft:
            raise gate.ReviewRejected('每日输入规范化发生变化，须重新审查第五章')
        indexed[target]=sync.make_daily_record(pid,day,sync.build_daily_overview(stats),draft,
            context['source_rows_sha256'],source_docx=(indexed.get(target) or {}).get('source_docx',''),
            source_info_ids=[r.get('info_id','') for r in raw if r.get('info_id')],source_row_count=len(raw),
            model_name=context.get('daily_generator_model',''),
            prompt_version=context.get('daily_prompt_version',''),
            generated_at=dt.datetime.now(dt.timezone.utc).replace(tzinfo=None))
    for section,fields in candidate.items():
        if section=='chapter5': continue
        day=target if section=='daily' else section.removeprefix('daily_')
        dt.date.fromisoformat(day)
        if day not in indexed:
            facts,stats,_=sync.build_preprocessed_daily_facts(pid,dt.date.fromisoformat(day),raw)
            indexed[day]=sync.make_daily_record(pid,dt.date.fromisoformat(day),sync.build_daily_overview(stats),fields,sync.source_rows_sha256(raw),
                source_info_ids=[r.get('info_id','') for r in raw if r.get('info_id')],source_row_count=len(raw))
        indexed[day].update(fields)
        indexed[day].pop('content_sha256',None)
        indexed[day].update(model_name=reviewer,prompt_version=standard,generation_status='generated',origin='daily_job',generated_at=dt.datetime.now(dt.timezone.utc).replace(tzinfo=None))
        indexed[day]=db.prepare_daily_archive(indexed[day])
    approved_daily=[indexed[k] for k in sorted(indexed)]
    if not approved_daily: raise gate.ReviewRejected('没有每日档案，不能发布入科后总结')
    summary=dict(old or {},patient_id=pid)
    summary.update(candidate['chapter5'])
    validated=sync.validate_summary_model_output(summary['post_transfer_condition'],sorted(indexed),identifiers,
        history_text='\n'.join(s['text'] for s in packet['sources']))
    if validated!=summary['post_transfer_condition']:
        raise gate.ReviewRejected('批准稿需要重新规范化；必须重新审核规范化后的精确正文')
    summary.pop('content_sha256',None)
    digest=db.daily_set_sha256(approved_daily)
    summary.update(summary_through_date=max(indexed),daily_set_sha256=digest,origin='daily_job',
        model_name=reviewer,prompt_version=standard,generation_status='generated',
        generated_at=dt.datetime.now(dt.timezone.utc).replace(tzinfo=None))
    receipt={'reviewer_model':reviewer,'version':standard,
             'packet_sha256':decision['packet_sha256'],
             'evidence_sha256':packet['evidence_sha256'],'candidate_sha256':gate.source_hash(candidate),
             'rounds':rounds,'review_origin':gate.review_origin(reviewer) if is_deepseek else 'current_ChatGPT_task',
             'review_scope':context.get('review_scope','explicit_candidate_fields'),
             'publication_context':context,
             'previous_summary':{k:(old or {}).get(k,'') for k in gate.FIELDS},
             'previous_summary_hash':context['previous_summary_hash'],
             'previous_daily_snapshots':[
                 {k:str(r.get(k,'') or '') for k in ('archive_date',*gate.DAILY_FIELDS,'content_sha256','source_sha256')}
                 for r in daily if ('daily_'+str(r['archive_date'])[:10]) in candidate
                 or (('daily' in candidate or context.get('daily_draft'))
                     and str(r['archive_date'])[:10]==target)]}
    receipt.update(provenance)
    if correction_baseline:
        receipt['correction_baseline'] = dict(version=corrections.SIGNATURE_VERSION,
            source_sha256=correction_baseline, daily_content_sha256=indexed[target]['content_sha256'])
    gate.store_receipt(connection,summary,digest,receipt)
    for row in approved_daily: db.upsert_daily_archive(connection,row)
    db.upsert_disease_summary(connection,summary)
    connection.commit()
    packet['status']='published_after_deepseek_approval' if is_deepseek else 'published_after_current_gpt_approval'
    if reviewer in gate.BOOTSTRAP_MODELS: packet['status']='published_after_seu_approval'
    return {'patient_ref':packet['patient_ref'],'status':packet['status'],'publication_sha256':gate.fingerprint(summary)}


def inventory(connection):
    with connection.cursor() as cur:
        cur.execute(f'''SELECT z.patient_id,z.content_sha256,z.origin,z.model_name,
        EXISTS(SELECT 1 FROM {gate.TABLE} r WHERE r.patient_id=z.patient_id
        AND BINARY r.publication_sha256=BINARY SHA2(CONCAT_WS(CHAR(31),z.patient_id,z.first_section_type,
        z.transfer_before_or_reason,z.post_transfer_condition,z.transfer_exam_results),256)
        AND BINARY r.daily_set_sha256=BINARY COALESCE(z.daily_set_sha256,'')
        AND r.standard_version=%s) approved FROM icu_disease_summary z ORDER BY z.patient_id''',(gate.VERSION,))
        rows=cur.fetchall()
    path=Path('output/gpt_review_queue/inventory.json');path.parent.mkdir(parents=True,exist_ok=True)
    # This is an inventory, never a claim of successful GPT review.
    findings=Path('output/database_audit_200_20261020/adjudicated_findings.json')
    cases=Path('output/database_audit_200_20261020/cases_anonymous.json')
    priority=set()
    if findings.exists() and cases.exists():
        failed=set(json.loads(findings.read_text(encoding='utf-8'))['confirmed_issue_case_ids'])
        priority={r['patient_ref'] for r in json.loads(cases.read_text(encoding='utf-8')) if r['case'] in failed}
    items=[{'patient_ref':sync.patient_log_reference(r['patient_id']),
        'published_content_sha256':r['content_sha256'],
        'status':'approved_current_version' if r['approved'] else 'requires_gpt_review',
        'priority':0 if sync.patient_log_reference(r['patient_id']) in priority else (1 if r['origin']=='daily_job' else 2),
        'generator_model':r['model_name'],'origin':r['origin']} for r in rows]
    items.sort(key=lambda r:(r['priority'],r['patient_ref']))
    path.write_text(json.dumps(items,ensure_ascii=False,indent=2),encoding='utf-8')
    return {'inventory_count':len(rows),'approved_versions':sum(bool(r['approved']) for r in rows)}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--install-db-guard',action='store_true')
    p.add_argument('--inventory',action='store_true')
    p.add_argument('--stage-patient-ref')
    p.add_argument('--include-daily',action='store_true',help='Include historical daily blocks when repairing upstream clinical errors')
    p.add_argument('--focus-update',action='store_true',help='Review chapter five using incremental entries and current stored chapter five; no full-daily approval')
    p.add_argument('--packet',type=Path)
    p.add_argument('--decision',type=Path)
    args=p.parse_args();settings.configure();conn=db.connect_database()
    try:
        if args.install_db_guard:
            gate.install_database_guard(conn);print('GPT publication database guard installed.')
        elif args.inventory: print(json.dumps(inventory(conn)))
        elif args.stage_patient_ref:
            try: stage(conn,args.stage_patient_ref,args.include_daily,args.focus_update)
            except gate.ReviewPending: print('Staged for current ChatGPT; no clinical DB write.')
        elif args.packet and args.decision:
            packet=json.loads(args.packet.read_text(encoding='utf-8'))
            decision=json.loads(args.decision.read_text(encoding='utf-8'))
            print(json.dumps(publish(conn,packet,decision)))
            args.packet.write_text(json.dumps(packet,ensure_ascii=False,indent=2),encoding='utf-8')
            for other in args.packet.parent.glob(packet['patient_ref']+'_*.json'):
                if other==args.packet: continue
                previous=json.loads(other.read_text(encoding='utf-8'))
                if previous.get('status')=='pending_current_chatgpt':
                    previous['status']='superseded_by_published_review'
                    other.write_text(json.dumps(previous,ensure_ascii=False,indent=2),encoding='utf-8')
        else:p.error('Choose staging, inventory, guard installation, or packet+decision publication')
    except Exception:
        conn.rollback();raise
    finally:conn.close()


if __name__=='__main__': main()

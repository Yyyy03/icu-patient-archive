"""Read-only verification of recorded real database publications and native review rounds."""
import argparse
from collections import Counter
import datetime as dt
import json
from pathlib import Path

import run_deepseek_reviews as job


def read_publications(connection, since, model, max_candidates, required_contract=None):
    with connection.cursor() as cursor:
        cursor.execute('SET TRANSACTION READ ONLY')
        cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
        contract_filter=""
        args=[model,since]
        if required_contract:
            contract_filter="AND JSON_UNQUOTE(JSON_EXTRACT(r.receipt_json,'$.publication_context.source_contract'))=%s"
            args.append(required_contract)
        cursor.execute("""
            SELECT r.* FROM icu_gpt_publication_review r
            JOIN (SELECT patient_id, MAX(id) AS id FROM icu_gpt_publication_review
                  GROUP BY patient_id) recent ON recent.id=r.id
            WHERE r.reviewer_model=%s AND r.approved_at>=%s
              AND JSON_UNQUOTE(JSON_EXTRACT(r.receipt_json,'$.publication_context.kind'))='daily'
        """+contract_filter+"""
            ORDER BY r.approved_at DESC, r.id DESC LIMIT %s
        """, (*args,max_candidates))
        return cursor.fetchall()


def load_local_artifacts(receipt, reference):
    key=receipt['packet_sha256']
    review_dir=job.OUT.resolve()
    queue=(job.ROOT/'output/gpt_review_queue').resolve()
    for file in sorted(review_dir.glob(reference+'_'+key[:16]+'_*_decision.json'),reverse=True):
        decision=json.loads(file.read_text('utf-8'))
        if decision['packet_sha256']!=key or decision['rounds']!=receipt['rounds']:
            continue
        path=Path(decision['packet_file']).resolve()
        if not path.is_relative_to(queue) or not path.is_file():
            continue
        packet=json.loads(path.read_text('utf-8'))
        # The publisher records status after transaction commit. Recover the
        # original status only if the full reconstructed packet hash agrees.
        for status in (packet.get('status'), 'pending_current_chatgpt', 'pending_deepseek_review'):
            original={**packet,'status':status}
            if job.p.gate.source_hash(original)==key:
                return original,decision
    raise ValueError('No matching original packet and decision')


def verify_row(connection, row, receipt, endpoint):
    patient_id=row['patient_id']
    archive=job.p.db.fetch_patient_daily_archives(connection,patient_id)
    summary=job.p.db.fetch_disease_summary(connection,patient_id)
    context=receipt['publication_context']
    target=dt.date.fromisoformat(context['target_date'])
    dates={str(value['archive_date'])[:10] for value in archive}
    if target.isoformat() not in dates or (target-dt.timedelta(days=1)).isoformat() not in dates:
        return None
    packet,decision=load_local_artifacts(receipt,job.p.sync.patient_log_reference(patient_id))
    checks=job.readback(connection,patient_id,packet,decision,[])
    checks.pop('other_daily',None)  # This later read cannot establish the pre-write state.
    checks['database_receipt_body']=job.p.gate.fingerprint(summary)==row['publication_sha256']
    checks['database_receipt_source']=row['evidence_sha256']==packet['evidence_sha256']
    checks['database_rounds_approved']=receipt['rounds'][-1]['verdict']=='approved' and len(receipt['rounds'])>=2
    checks['native_receipt_hash_bound']=(receipt.get('api_receipt_sha256')==decision.get('api_receipt_sha256')
                                         and bool(decision.get('api_receipt_sha256')))
    # Current-contract receipts are revalidated by api_provenance. Earlier
    # receipts have native artifacts too, so apply the same round replay here.
    provenance=job.p.api_provenance(packet,decision,decision['rounds'][-1]['candidate'])
    api_file=job.ROOT/provenance['api_receipt_file']
    original=json.loads(api_file.read_text('utf-8'))
    job.p.verify_native_rounds(packet,original,endpoint)
    checks['native_requests_and_returns']=True
    return dict(source_contract=context.get('source_contract','legacy'),checks=checks,passed=all(checks.values()))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--since',type=dt.date.fromisoformat,required=True)
    parser.add_argument('--limit',type=int,default=5,choices=range(1,11))
    parser.add_argument('--require-current-contract',action='store_true',
                        help='Count only publications created under the current daily source contract')
    args=parser.parse_args()
    job.p.settings.configure()
    config=job.p.gate.review_config()
    connection=job.p.db.connect_database()
    records=[]
    reasons=Counter()
    total=0
    try:
        required_contract=job.p.sync.DAILY_SOURCE_CONTRACT if args.require_current_contract else None
        source_rows=read_publications(connection,args.since,config['model'],250,required_contract)
        for row in source_rows:
            total+=1
            try:
                receipt=json.loads(row['receipt_json'])
                result=verify_row(connection,row,receipt,config['base_url'].rstrip('/'))
                if result is None:
                    reasons['NO_CONSECUTIVE_PATIENT_DAYS']+=1
                    continue
                records.append(dict(case=f'R{len(records)+1:02}',**result))
                if not result['passed']:
                    reasons['READBACK_MISMATCH']+=1
                if sum(r['passed'] for r in records)>=args.limit:
                    break
            except (ValueError,KeyError,TypeError,OSError,job.p.gate.ReviewRejected) as exc:
                reasons[type(exc).__name__]+=1
    finally:
        job.close_connection(connection,rollback=True)
    report=dict(observed_at_utc=job.policy.now().isoformat(),scope='REAL_PRODUCTION_READ_ONLY',
                records=records,examined=total,skipped_or_failed=dict(reasons),
                requested=args.limit,passed=sum(r['passed'] for r in records),
                required_contract=required_contract,
                production_writes=0,clinical_gold_standard=False)
    args.output.parent.mkdir(parents=True,exist_ok=True)
    job.write(args.output,report)
    print(json.dumps({key:report[key] for key in ('examined','passed','skipped_or_failed')}))
    return int(report['passed']<args.limit)


if __name__=='__main__':
    raise SystemExit(main())

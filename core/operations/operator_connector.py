"""Communication transport jobs submitted by the approved Executive.

The operator owns this outbox. Crash-ambiguous sends are blocked; scheduled
replies use deterministic message IDs and can be adopted after a restart.
"""
import time
import hashlib
import json
from .principal_reviews import decisions, review_requests
from .principal import CONTROL_CHANNEL, find_builder_relationship
from .models import Message, MessageDirection, MessageStatus, Relationship, ProvenanceEntry, ProvenancePhase, utcnow

PREFIX='operations.connector.'

def repair_indexes(engine):
    """One startup repair recovers a crash between job and index persistence."""
    jobs=[]
    by_task={}
    for namespace in engine.storage.list_namespaces(engine.store.identity_id):
        if not namespace.startswith(PREFIX):
            continue
        job=engine.store._load(namespace) or {}
        if not job.get('task_id') and job.get('origin') != 'reviewed_principal_email':
            continue
        jobs.append(namespace)
        if job.get('task_id'):
            by_task.setdefault(job['task_id'],[]).append(namespace)
    engine.store._save('operations.connector_jobs',{'namespaces':jobs})
    for task_id,namespaces in by_task.items():
        engine.store._save('operations.connector_index.'+task_id,{'namespaces':namespaces})


def source_for(store, review):
    if review['source']=='dashboard':
        return store.get_message(review['id'])
    job=store.get_email_job(review['id'])
    return store.find_message_by_external_id(job.rfc_message_id or job.inbound_message_id) if job else None

def process(engine, now=None):
    with engine._ingest_lock:
        result=_process(engine, now)
        from runtime.daily_digest import tick
        principal=find_builder_relationship(engine.store)
        registry=getattr(engine,'_capability_registry',None)
        capability=registry.get(engine.store.identity_id,'email') if registry else None
        backend=getattr(getattr(capability,'_transport',None),'backend',None)
        state=tick(engine.storage,engine.store.identity_id,engine._transport,principal,now=now,
            reconcile=getattr(backend,'find_sent_message',None))
        if principal and state and state.get('status')=='sent' and not engine.store.find_message_by_external_id(state['external_id']):
            record=Message(relationship_id=principal.id,direction=MessageDirection.OUTBOUND,channel='email',
                subject=state['subject'],body=state['body'],status=MessageStatus.SENT,external_id=state['external_id'],
                sent_at=__import__('datetime').datetime.fromtimestamp(state['sent_at'],__import__('datetime').timezone.utc).isoformat(),
                authorization='principal:daily_update',evidence=state.get('evidence',[]))
            engine.store.append_message(record)
        return result

def _process(engine, now=None):
    store=engine.store
    now=time.time() if now is None else now
    store.refresh_messages()
    _discover_reviewed_emails(engine)
    for namespace in (store._load("operations.connector_jobs") or {}).get("namespaces",[]):
        if not namespace.startswith(PREFIX):continue
        job=store._load(namespace) or {}
        if job.get('origin') == 'reviewed_principal_email':
            _process_reviewed_email(engine, namespace, job)
            continue
        review=next((r for r in review_requests(store) if r['id']==job.get('approval_id')),None)
        grant=(review or {}).get('decision') or {}
        task=store._load('executive.task.'+job.get('task_id','')) or {}
        if not review or grant.get('decision')!='approve' or task.get('identity_id')!=store.identity_id or not any(s.get('params',{}).get('approval_id')==job.get('approval_id') for s in task.get('steps',[])):
            if job.get('status')=='queued':
                job.update(status='failed',error='Scoped principal authorization is unavailable');store._save(namespace,job)
            continue
        source=source_for(store,review)
        if source is None:continue
        if job.get('status')=='processing':
            job.update(status='blocked',error='Execution was interrupted; inspect Sent Mail before authorizing replay');store._save(namespace,job)
            continue
        if job.get('status')=='queued':
            waiting=any(s.get('result',{}).get('receipt_wait',{}).get('namespace')==namespace for s in task.get('steps',[]))
            if task.get('status')!='running' and not (task.get('status')=='blocked' and waiting):continue
            if store.controls().paused:
                job.update(status='blocked',error='Operator is paused');store._save(namespace,job);continue
            args=job['arguments']
            if job['action']=='schedule_report':
                delay=args.get('delay_seconds')
                if not isinstance(delay,int) or not 1<=delay<=2592000 or source.channel!=CONTROL_CHANNEL:
                    job.update(status='failed',error='A valid delay and principal conversation are required')
                else:
                    job.update(status='completed',due_at=now+delay,delivery_status='scheduled',instruction=args['instruction'],result={'receipt_kind':'scheduled','due_at':now+delay,'delivered':False})
                store._save(namespace,job)
            elif job['action'] in ('send_email','send_status_report'):
                principal=find_builder_relationship(store)
                if principal is None or not principal.email:
                    job.update(status='failed',error='Principal email relationship is unavailable');store._save(namespace,job);continue
                job.update(status='processing');store._save(namespace,job)
                try:
                    from .voice import repair_outbound
                    if job['action']=='send_status_report':
                        args={'subject':'Aster: current progress, issues and improvements','body':status_report(engine)}
                    subject,_=repair_outbound(args.get('subject','Aster progress and limitations'),header=True)
                    body,clean=repair_outbound(args['body'])
                    if not clean:raise ValueError('Outbound voice validation failed')
                    record,sent,held=engine.monitor._dispatch_reply(store,principal,subject,body,kind='principal_requested_report',source=source,mode='executive_model_generation',policy_reason='Scoped principal approval')
                    if not sent:raise ValueError('Email was held by outbound controls or transport failed')
                    job.update(status='completed',result={'receipt_kind':('smtp_accepted' if any(str(e).startswith('smtp:') for e in record.evidence or []) else 'transport_accepted'),'message_id':record.id,'external_id':record.external_id,'recipient':principal.email,'recipient_read':False})
                except Exception as exc:
                    job.update(status='failed',error=str(exc)[:300])
                store._save(namespace,job)
            else:
                job.update(status='failed',error='Unknown communication action');store._save(namespace,job)
        if job.get('delivery_status')=='scheduled' and job.get('due_at',float('inf'))<=now:
            # Report actual runtime facts even when a model is unavailable. This
            # is labeled a runtime report, never fabricated model generation.
            message_id='msg_report_'+namespace[len(PREFIX):][:24]
            existing=store.get_message(message_id)
            if existing is None:
                tasks=[]
                for pending_review in review_requests(store):
                    current=(pending_review.get('decision') or {}).get('task_id')
                    if not current:continue
                    t=store._load('executive.task.'+current) or {}
                    if t.get('status') not in ('completed','cancelled'):
                        tasks.append((t.get('goal','Work')[:100],t.get('status','unknown')))
                body='Here is the scheduled runtime status update. '
                body+=('Outstanding work: '+ '; '.join(goal+': '+status for goal,status in tasks[-6:])+'.' if tasks else 'No outstanding Executive tasks are recorded.')
                body+=' Completed actions require recorded connector receipts; approvals alone do not establish completion.'
                message=Message(id=message_id,relationship_id=source.relationship_id,direction=MessageDirection.OUTBOUND,channel=CONTROL_CHANNEL,body=body,thread_id=source.thread_id,in_reply_to=source.id,sent_at=utcnow().isoformat(),status=MessageStatus.SENT,authorization='principal:scheduled_report',generation={'mode':'runtime_task_report','task_id':job['task_id']})
                store.append_message(message)
            job.update(delivery_status='delivered',report_id=message_id,delivered_at=now);store._save(namespace,job)


def _discover_reviewed_emails(engine):
    """Notice genuine authenticated principal requests in the ordinary loop."""
    store = engine.store
    principal = find_builder_relationship(store)
    for source in store.list_messages():
        envelope = (source.generation or {}).get('reviewed_outbound_email')
        if not envelope or not principal or source.relationship_id != principal.id:
            continue
        if (source.direction is not MessageDirection.INBOUND or source.channel != CONTROL_CHANNEL
                or source.authorization != 'principal:builder'):
            continue
        from .principal import normalize_reviewed_email
        try:
            normalized = normalize_reviewed_email(envelope)
        except ValueError:
            continue
        if normalized != envelope:
            continue
        key = hashlib.sha256((store.identity_id + ':' + envelope['request_key']).encode()).hexdigest()
        namespace = PREFIX + key
        digest = hashlib.sha256(json.dumps(envelope, sort_keys=True).encode()).hexdigest()
        job = store._load(namespace)
        if job is None:
            job = {'origin': 'reviewed_principal_email', 'approval_id': source.id,
                   'action': 'send_reviewed_email', 'arguments': envelope,
                   'digest': digest, 'status': 'queued', 'created_at': time.time()}
            store._save(namespace, job)
        if job.get('approval_id') != source.id or job.get('digest') != digest:
            # A conflicting request cannot replace or replay the first one.
            continue
        index = store._load('operations.connector_jobs') or {'namespaces': []}
        if namespace not in index['namespaces']:
            index['namespaces'].append(namespace)
            store._save('operations.connector_jobs', index)


def _process_reviewed_email(engine, namespace, job):
    """Claim, policy-check and dispatch an exact reviewed envelope once.

    This is an operator communication job, not model-generated pseudo-tool
    syntax. All effects use the existing outbound-mode and Gmail transport.
    A crash after claiming is ambiguous and must never cause an automatic send.
    """
    store = engine.store
    source = store.get_message(job.get('approval_id', ''))
    principal = find_builder_relationship(store)
    envelope = (source.generation or {}).get('reviewed_outbound_email') if source else None
    if (not source or not principal or source.relationship_id != principal.id
            or source.channel != CONTROL_CHANNEL or source.direction is not MessageDirection.INBOUND
            or source.authorization != 'principal:builder' or envelope != job.get('arguments')):
        if job.get('status') == 'queued':
            job.update(status='failed', error='Authenticated principal envelope is unavailable')
            store._save(namespace, job)
        return
    from .principal import normalize_reviewed_email
    try:
        valid_envelope = normalize_reviewed_email(envelope)
    except ValueError:
        valid_envelope = None
    expected_digest = hashlib.sha256(json.dumps(envelope, sort_keys=True).encode()).hexdigest()
    if (valid_envelope != envelope or job.get('digest') != expected_digest
            or job.get('action') != 'send_reviewed_email'):
        if job.get('status') == 'queued':
            job.update(status='failed', error='Reviewed envelope integrity check failed')
            store._save(namespace, job)
        return

    def finish(status, detail, *, receipt=None):
        job.update(status=status, error='' if status == 'completed' else detail)
        if receipt is not None:
            job['result'] = receipt
        store._save(namespace, job)
        source.status = MessageStatus.COMPLETED if status == 'completed' else MessageStatus.FAILED
        source.evidence = list(dict.fromkeys([*(source.evidence or []), namespace, detail]))
        store.update_message(source)
        store.append_provenance(ProvenanceEntry(
            phase=ProvenancePhase.ACT if status == 'completed' else ProvenancePhase.CONTROL,
            summary='Reviewed principal email ' + status, action='reviewed_email', result=detail,
            refs={'source_id': source.id, 'job_namespace': namespace, 'recipient': envelope['recipient']},
        ))

    if job.get('status') == 'completed':
        # Recover a crash between persisting the receipt and settling intake.
        if source.status is not MessageStatus.COMPLETED:
            finish('completed', 'Observed transport acceptance', receipt=job['result'])
        return
    if job.get('status') == 'processing':
        finish('blocked', 'Interrupted email dispatch; inspect Sent Mail before any replay')
        return
    if job.get('status') != 'queued':
        return
    store.refresh_controls()
    controls = store.controls()
    if controls.paused:
        return
    recipient = envelope['recipient']
    store.refresh_relationships()
    relationship = next((r for r in store.list_relationships() if r.email.strip().casefold() == recipient), None)
    never = {str(item).strip().casefold() for item in controls.never_contact}
    target_labels = {recipient, recipient.split('@')[-1], '@' + recipient.split('@')[-1],
                     envelope.get('recipient_name', '').casefold()}
    if relationship:
        target_labels.update({relationship.display_name.casefold(), relationship.organization.casefold()})
    target_labels.discard('')
    if (relationship and relationship.opted_out) or never.intersection(target_labels):
        finish('blocked', 'Recipient opted out or is covered by never-contact controls')
        return
    if not engine._allowlist_allows(recipient):
        finish('blocked', 'Recipient is outside the outbound allowlist')
        return
    prior_send = relationship is not None and any(
        m.direction is MessageDirection.OUTBOUND and m.status is MessageStatus.SENT
        for m in store.list_messages(relationship_id=relationship.id))
    new_contact = not prior_send
    if new_contact and store.budget().cold_outreach >= controls.max_cold_outreach_per_day:
        # Leave queued: a later ordinary loop can run within the next budget.
        return
    from .policy import AuthorityPolicy
    from .voice import validate_outbound
    decision = AuthorityPolicy(controls).evaluate(
        'send reviewed email to principal-requested contact', category='principal_instruction',
        content=envelope['subject'] + '\n' + envelope['body'], mode='commitment')
    if decision.requires_human:
        finish('blocked', 'Content requires additional review: ' + decision.reason)
        return
    if not validate_outbound(envelope['subject'], envelope['body']).ok:
        finish('blocked', 'Exact reviewed email failed outbound voice validation')
        return
    if controls.outbound_mode != 'autonomous':
        finish('blocked', 'Outbound mode does not permit automatic transmission')
        return
    if relationship is None:
        relationship = store.add_relationship(Relationship(
            display_name=envelope.get('recipient_name') or recipient, email=recipient,
            purpose='Principal-requested correspondence',
        ))
    job.update(status='processing', claimed_at=time.time())
    store._save(namespace, job)
    source.status = MessageStatus.PROCESSING
    store.update_message(source)
    try:
        record, sent, held = engine.monitor._dispatch_reply(
            store, relationship, envelope['subject'], envelope['body'], kind='principal_reviewed_email',
            source=None, mode='principal_reviewed_identity_draft', policy_reason=decision.reason)
        if not sent or record is None or not record.external_id:
            finish('blocked', 'Transport acceptance was not established; inspect evidence before retry')
            return
        if new_contact:
            store.record_usage('cold_outreach')
        finish('completed', 'Observed transport acceptance', receipt={
            'receipt_kind': 'transport_accepted', 'message_id': record.id,
            'external_id': record.external_id, 'recipient': recipient, 'recipient_read': False,
        })
    except Exception as exc:
        finish('blocked', 'Dispatch outcome uncertain: ' + type(exc).__name__ + '; inspect Sent Mail before retry')


def status_report(engine):
    """A labeled factual report, not model-authored assertions of success."""
    from .principal_reviews import failure_summary
    store=engine.store
    tasks=[]
    for ns in engine.storage.list_namespaces(store.identity_id):
        if ns.startswith('executive.task.'):
            task=store._load(ns) or {}
            if task.get('original_request') and 'probe' not in task.get('goal','').lower():
                tasks.append(task)
    tasks.sort(key=lambda t:t.get('last_updated',''),reverse=True)
    lines=['Hello Arsène,', '', 'This is my current report, composed from observed IdentityOS runtime state.', '', 'Progress and remaining work:']
    for task in tasks[:8]:
        lines.append('- '+task.get('goal','Task')[:140]+': '+task.get('status','unknown')+'.')
        if task.get('status') in ('failed','blocked'):
            lines.append('  '+failure_summary(task))
    lines+=['', 'Verified connector observations:']
    observed=[]
    for task in tasks:
        for step in task.get('steps',[]):
            for e in step.get('result',{}).get('capability_results',[]):
                if e.get('success'):
                    observed.append(e.get('action','capability'))
    lines.append(', '.join(sorted(set(observed))) or 'No successful capability results are recorded in these tasks.')
    lines+=['', 'Limitations:', '- Approval grants authority; it does not prove an action happened.', '- Provider rate limits and unavailable fallbacks have interrupted model execution.', '- Email transport acceptance confirms submission, not that you read the message.', '- A saved goal or scheduled report confirms registration; it does not mean the mission is achieved or the report has already been delivered.', '', 'Suggested improvements (proposals, not changes already made):', '- Keep completion checks tied to the actual channel and operation.', '- Preserve installed capabilities across runtime deployments.', '- Keep communication queues independent of slow model responses.', '- Add provider quota observability and resumable execution without duplicate sends.', '', 'Aster', 'IdentityOS persistent identity; acting under your delegated authority.']
    return '\n'.join(lines)

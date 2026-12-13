"""Principal review decisions, scoped to one persisted inbound request.

A decision grants no capabilities and never establishes execution success.
"""
import threading
_DECISION_LOCK = threading.RLock()

from .models import MessageDirection, MessageStatus, EmailJobStatus, utcnow
from .principal import CONTROL_CHANNEL, find_builder_relationship

NAMESPACE = "operations.principal_decisions"

def decisions(store):
    items = (store._load(NAMESPACE) or {}).get("items", {})
    for message in store.list_messages():
        if message.channel == CONTROL_CHANNEL and message.direction is MessageDirection.INBOUND:
            authority = store._load("operations.principal_authority." + message.id)
            if authority and message.id not in items:
                items[message.id] = authority
    for request_id, item in items.items():
        item.update(store._load("operations.principal_execution." + request_id) or {})
    return items

def failure_summary(task):
    if any(step.get("result", {}).get("receipt_wait") for step in task.get("steps", [])):
        return "Approved communication is queued and waiting for its service receipt. It will not be resent."
    details=[e.get('detail','') for e in task.get('evidence',[]) if not e.get('success')]
    detail=details[-1] if details else task.get('error','')
    if 'All adapters exhausted' in detail:
        return 'Model providers unavailable: rate limit, insufficient provider credits, or local model timeout. No completion was established.'
    if 'verification_missing' in str(task.get('evidence',[])):
        return 'No connector completion receipt was observed. ' + ('The model returned an empty response.' if any(not step.get('result',{}).get('output') for step in task.get('steps',[])) else 'The model response did not establish execution.')
    return detail[:300]

def completion_summary(task, store=None):
    from datetime import datetime, timezone
    for step in task.get('steps',[]):
        receipt=step.get('result',{}).get('receipt') or step.get('result',{}).get('data') or {}
        if receipt.get('receipt_kind')=='scheduled':
            due=datetime.fromtimestamp(receipt['due_at'],timezone.utc).isoformat()
            return 'Status report scheduled for '+due+'. Registration is confirmed; delivery is separate.'
    if store is not None:
        for namespace in (store._load('operations.connector_index.'+task.get('task_id','')) or {}).get('namespaces',[]):
            if not namespace.startswith('operations.connector.'):
                continue
            job=store._load(namespace) or {}
            if job.get('task_id')==task.get('task_id') and job.get('status')=='completed':
                receipt=job.get('result') or {}
                if receipt.get('receipt_kind')=='scheduled':
                    return 'Status update '+('delivered.' if job.get('delivery_status')=='delivered' else 'scheduled for '+datetime.fromtimestamp(receipt['due_at'],timezone.utc).isoformat()+'. Delivery is separate.')
                return 'Observed email transport acceptance recorded. This does not confirm the recipient read it.'
    return 'Observed connector receipts recorded; review their scope for requested outcomes.'

def review_requests(store):
    store.refresh_messages()
    store.refresh_email_jobs()
    saved = decisions(store)
    for decision in saved.values():
        if decision.get("task_id"):
            task = store._load("executive.task." + decision["task_id"]) or {}
            decision["execution_status"] = task.get("status", "unknown")
            decision['can_retry'] = task.get('status')=='failed' and bool(task.get('steps')) and all(step.get('action')=='identity_request' and 'capability_results' in step.get('result',{}) and not step['result']['capability_results'] and step.get('evidence') and all(e.get('label')=='verification_missing' for e in step['evidence']) for step in task['steps'])
            decision["detail"] = "Executive task " + decision["task_id"] + ": " + decision["execution_status"] + ". " + (failure_summary(task) if task.get("status") in ("failed", "blocked") else (completion_summary(task, store) if task.get("status") == "completed" else "Awaiting observed execution evidence."))
    builder = find_builder_relationship(store)
    items = []
    for message in store.list_messages():
        if message.direction is not MessageDirection.INBOUND or message.channel != CONTROL_CHANNEL:
            continue
        if message.status not in (MessageStatus.PERMISSION_REQUIRED, MessageStatus.DEFERRED) and message.id not in saved:
            continue
        reason = next((x for x in reversed(message.evidence or []) if not x.startswith("response:")), "Execution prerequisite unavailable")
        items.append({"id": message.id, "source": "dashboard", "subject": message.subject,
                      "body": message.body, "reason": reason,
                      "kind": "permission" if message.status is MessageStatus.PERMISSION_REQUIRED else "execution_blocker",
                      "decision": saved.get(message.id), "execution_status": "not_completed"})
    for job in store.list_email_jobs():
        if job.status is not EmailJobStatus.HELD or not builder or job.sender.strip().lower() != (builder.email or "").strip().lower():
            continue
        message = store.find_message_by_external_id(job.rfc_message_id or job.inbound_message_id)
        items.append({"id": job.id, "source": "email", "subject": job.subject,
                      "body": message.body if message else "", "reason": job.failure_reason,
                      "kind": "permission", "decision": saved.get(job.id),
                      "execution_status": "not_completed"})
    return items

def decide(store, request_id, decision):
    with _DECISION_LOCK:
        return _decide(store, request_id, decision)

def _decide(store, request_id, decision):
    if decision not in ("approve", "deny"):
        raise ValueError("Decision must be approve or deny")
    request = next((x for x in review_requests(store) if x["id"] == request_id), None)
    if request is None:
        raise ValueError("Unknown or no longer pending request")
    if request["kind"] != "permission":
        raise ValueError("This is an execution blocker, not a missing permission")
    saved = decisions(store)
    if request_id in saved:
        if saved[request_id]["decision"] != decision:
            raise ValueError("This request already has a different decision")
        return saved[request_id]
    result = {"decision": decision, "decided_at": utcnow().isoformat(),
              "scope": request_id, "actor": "authenticated_principal",
              "execution_status": "not_completed",
              "detail": "Decision recorded for this request; awaiting executor dispatch. Work has not completed." if decision == "approve" else "Request denied; it must not execute."}
    saved[request_id] = result
    store._save(NAMESPACE, {"items": saved})
    return result

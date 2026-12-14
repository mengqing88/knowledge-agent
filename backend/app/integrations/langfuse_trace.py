"""Export only typed counters from a committed attempt, never prompts or source text."""
import hashlib
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import timezone
from threading import BoundedSemaphore
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select

from app.agents.model_routing import role_rates
from app.core.models import ModelCall, QuestionRun, RunEvent

log = logging.getLogger(__name__)
workers = ThreadPoolExecutor(max_workers=1, thread_name_prefix="kb-otel")
capacity = BoundedSemaphore(16)
NODES = {"planner", "retriever", "tools", "evidence_gate", "analyst", "verifier", "route", "publish"}
ROLES = {"Planner", "Reranker", "ToolRouter", "EvidenceGate", "Analyst", "Verifier", "Embedding"}


def trace_request(db, rid, attempt):
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    events = db.execute(select(RunEvent.kind, RunEvent.payload, RunEvent.created_at).where(
        RunEvent.run_id == rid, RunEvent.attempt == attempt,
        RunEvent.kind.in_(("started", "node_started", "node_finished", "provider_http", "completed", "failed",
                           "stage_deferred", "stage_resumed", "review_pending", "cancelled", "model_started"))
    ).order_by(RunEvent.seq)).all()
    if not events:
        return None
    run = db.get(QuestionRun, rid)
    req = ExportTraceServiceRequest()
    resource = req.resource_spans.add()
    resource.resource.attributes.add(key="service.name").value.string_value = "knowledge-agent"
    group = resource.scope_spans.add()
    group.scope.name = "knowledge-agent.workflow"
    tid = hashlib.sha256(f"kb/{rid}/{attempt}".encode()).digest()[:16]

    def nanos(dt):
        return int(dt.replace(tzinfo=timezone.utc).timestamp() * 1e9)

    def span(name, start, end, parent=b"", error=False):
        ident = hashlib.sha256(tid + str(len(group.spans)).encode()).digest()[:8]
        item = group.spans.add(trace_id=tid, span_id=ident, name=name, kind=1, parent_span_id=parent,
                               start_time_unix_nano=start, end_time_unix_nano=max(start+1, end))
        item.status.code = 2 if error else 1
        return item

    def number(item, key, value):
        item.attributes.add(key=key).value.int_value = int(value)

    state = events[-1].kind
    root = span("knowledge.ask", nanos(events[0].created_at), nanos(events[-1].created_at),
                error=state in {"failed", "cancelled", "stage_deferred"})
    number(root, "kb.attempt", attempt)
    root.attributes.add(key="kb.outcome").value.string_value = state
    root.attributes.add(key="kb.run_hash").value.string_value = hashlib.sha256(rid.encode()).hexdigest()[:24]
    number(root, "kb.http_429", sum(e.payload.get("http_status") == 429 for e in events))
    number(root, "kb.wait_ms", round(sum(e.payload.get("waited_seconds", 0) for e in events) * 1000))
    parent, starts = root, {}
    for kind, payload, dt in events:
        node = payload.get("node")
        if kind == "node_started" and node in NODES:
            parent = span(node, nanos(dt), root.end_time_unix_nano, root.span_id)
        elif kind == "node_finished" and node == parent.name:
            parent.end_time_unix_nano = max(parent.start_time_unix_nano+1, nanos(dt))
            parent.status.code = 2 if payload.get("error") else 1
            parent = root
        elif kind == "model_started":
            starts[payload["call_id"]] = parent.span_id
    calls = db.execute(select(ModelCall.id, ModelCall.role, ModelCall.status, ModelCall.created_at,
                              ModelCall.elapsed_seconds, ModelCall.usage_known, ModelCall.input_tokens,
                              ModelCall.output_tokens).where(ModelCall.run_id == rid, ModelCall.attempt == attempt)
                       .order_by(ModelCall.created_at, ModelCall.id))
    for c in calls:
        start = nanos(c.created_at)
        item = span(c.role if c.role in ROLES else "model", start, start + int(1e9*c.elapsed_seconds),
                    starts.get(c.id, root.span_id), c.status != "completed")
        item.attributes.add(key="langfuse.observation.type").value.string_value = (
            "embedding" if c.role == "Embedding" else "generation")
        if c.usage_known:
            number(item, "gen_ai.usage.input_tokens", c.input_tokens)
            number(item, "gen_ai.usage.output_tokens", c.output_tokens)
            rates = role_rates(run.config, c.role)
            currency = run.config.get("price_currency")
            if None not in rates and run.config.get("price_source") and currency in ("USD", "CNY", "EUR"):
                item.attributes.add(key="kb.cost."+currency).value.double_value = (
                    c.input_tokens*rates[0]+c.output_tokens*rates[1])/1e6
        else:
            number(item, "kb.usage_unknown", 1)
    return req


def export(sessions, settings, rid, attempt):
    url = urlsplit(settings.langfuse_base_url)
    if (not url.hostname or url.username or url.password or url.query or url.fragment or
            not (url.scheme == "https" or url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1"))
            or not settings.langfuse_public_key or not settings.langfuse_secret_key):
        raise ValueError("invalid trace destination")
    with sessions() as db:
        request = trace_request(db, rid, attempt)
    if request:
        with httpx.Client(timeout=3, trust_env=False, follow_redirects=False) as client:
            client.post(settings.langfuse_base_url.rstrip("/")+"/api/public/otel/v1/traces",
                        content=request.SerializeToString(), headers={"Content-Type": "application/x-protobuf"},
                        auth=(settings.langfuse_public_key, settings.langfuse_secret_key)).raise_for_status()


def enqueue(sessions, settings, rid, attempt):
    if not settings.langfuse_enabled:
        return
    if not capacity.acquire(False):
        log.warning("追踪队列已满，跳过本次上报")
        return

    def send():
        try:
            export(sessions, settings, rid, attempt)
        except Exception as exc:
            log.warning("追踪上报失败 %s", type(exc).__name__)
        finally:
            capacity.release()

    try:
        workers.submit(send)
    except RuntimeError:
        capacity.release()

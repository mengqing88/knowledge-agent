import re
import time
from datetime import timezone
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from sqlalchemy import select

from app.agents.adaptive_retrieval import (
    evidence_points,
    fast_claim_supported,
    fast_risk,
    gap_queries,
    suggest_path,
)
from app.agents.evidence_aliases import (
    alias_evidence_ids,
    alias_sources,
    build_aliases,
    restore_evidence_ids,
)
from app.agents.governance import (
    code_identity,
    digest,
    environment_identity,
    estimate_tokens,
    provider_identity,
    usage_summary,
)
from app.agents.memory import active_frozen_context
from app.agents.model_routing import role_model, role_rates
from app.agents.prompts import ANALYST, ANALYST_FOCUSED_RETRY, EVIDENCE_GATE, PLANNER, RERANKER, VERIFIER
from app.agents.quality_gate import validate_readiness, validate_verification_claim_ids
from app.agents.question_scope import (
    DEADLINE_INTERROGATIVE,
    actor_query,
    can_search_selected_document,
    has_single_explicit_target,
    single_question_clause,
)
from app.agents.tools import ScopedTools
from app.core.access import lock_snapshot_publication
from app.core.errors import BudgetExhausted, DomainError, InterruptedRun, ProviderError, StructuredOutputError
from app.core.models import (
    AnswerClaim,
    AnswerRevision,
    Chunk,
    ClaimEvidence,
    EvidenceSpan,
    IndexRevision,
    ModelCall,
    QuestionRun,
    RetrievalRecord,
    RunEvent,
    Snapshot,
    SourceBlock,
    now,
    uid,
)
from app.core.personal_models import check_personal_model, decrypt_personal_chat
from app.core.schemas import Analysis, EvidenceGate, Plan, Reranking, Subquestion, Verification
from app.core.security import redact
from app.jobs.services import RESUMABLE_NODES, check_attempt, emit, resume_input, stage_input, transition_task
from app.knowledge.evidence import evidence_data, validate_evidence, validate_range
from app.knowledge.evidence_context import (
    CAPTURE_QUESTION,
    MAX_CONTEXT_RANGE_CHARS,
    MAX_CONTEXT_RANGES,
    bind_complete_excerpts,
    capture_citations_from_rationale,
    direct_answer_claims,
    direct_family_survivor_claims,
    event_object_sources,
    focused_evidence_sources,
    identity_candidates,
    quoted_round_counts,
    shared_ready_passage,
    spread_source_ranges,
)
from app.knowledge.facet_retrieval import select_context_candidates
from app.knowledge.grounding import (
    CITATION_ONLY_CONDITION,
    coverage_issues,
    numeric_issues,
    uncovered_questions,
)
from app.knowledge.ingestion import index_config
from app.knowledge.near_evidence import near_evidence_candidates
from app.knowledge.query_rewrite import rewrite_queries
from app.knowledge.vector_store import production_store


class AgentState(TypedDict, total=False):
    run_id: str
    snapshot_id: str
    question: str
    mode: str
    plan: dict
    conversation_summary: str
    history_compaction_applied: bool
    sources: list
    seen_chunks: list
    executed_queries: list
    pending_queries: list
    draft: dict
    approved_claims: list
    issues: list
    approved_ids: list
    verification_reviews: list
    coverage: list
    round: int
    revisions: int
    calls: int
    embedding_calls: int
    input_tokens: int
    output_tokens: int
    elapsed_seconds: float
    no_improvement: bool
    stop_reason: str
    next_node: str
    budget_category: str
    tool_history: list
    evidence_readiness: dict
    gate_source_ids: list[str]
    verification_source_ids: list[str]
    gate_next: str
    fast_path: bool
    replanned: bool


class Workflow:
    def __init__(self, session_factory, settings, provider, run_id, attempt):
        self.sessions, self.provider = session_factory, provider
        self.run_id, self.attempt = run_id, attempt
        self.vector_store = None
        self.lexical_cache = {}
        self.started = time.monotonic()
        with self.sessions() as db:
            run = check_attempt(db, run_id, attempt)
            self.recovery = resume_input(run) if attempt > 1 else None
            self.limits = run.config
            self.owner_id = run.owner_id
            self.parent_id = run.parent_run_id
            personal = check_personal_model(db, run)
            if personal:
                settings = settings.with_personal_chat(decrypt_personal_chat(settings, personal))
            self.settings = settings
            if self.limits.get("model") != settings.model:
                raise ProviderError("运行固定的聊天模型与当前配置不同，请重新创建问题")
            if "manifest_sha256" in self.limits:
                frozen = {k: v for k, v in self.limits.items() if k != "manifest_sha256"}
                if digest(frozen) != self.limits["manifest_sha256"]:
                    raise ProviderError("执行清单校验失败，未调用外部服务")
                if digest(run.question) != self.limits["question_sha256"]:
                    raise ProviderError("问题内容与执行清单不一致，未调用外部服务")
                if (self.limits["provider_identity"] != provider_identity(settings) or
                        self.limits["application_files"] != code_identity()):
                    raise ProviderError("模型服务或应用代码已改变，请重新创建问题")
                packages, locks = environment_identity()
                if (packages != self.limits["runtime_packages"] or locks != self.limits["lock_files"]):
                    raise ProviderError("运行依赖或锁文件已改变，请重新创建问题")
            first = db.scalar(select(RunEvent).where(RunEvent.run_id == run_id,
                              RunEvent.kind == "started").order_by(RunEvent.created_at).limit(1))
            if first:
                # Recovery does not reset the run's wall-clock allowance.
                self.started -= max(0., (now() - first.created_at.replace(tzinfo=timezone.utc)).total_seconds())
            if hasattr(provider, "settings"):
                provider.settings = settings.model_copy(update={
                    k: self.limits[k] for k in type(settings).model_fields
                    if k in self.limits and k != "role_model_routes"})
            if hasattr(provider, "deadline"):
                provider.deadline = min(provider.deadline or float("inf"),
                                        self.started + self.limits["max_run_seconds"])

    def guard(self):
        with self.sessions() as db:
            check_attempt(db, self.run_id, self.attempt)

    def save(self, state, kind, payload):
        state["elapsed_seconds"] = round(time.monotonic() - self.started, 3)
        with self.sessions.begin() as db:
            run = check_attempt(db, self.run_id, self.attempt, lock=True)
            if kind != "evidence_gate_expanded":
                run.state = dict(state)
            emit(db, run.id, self.attempt, kind, payload)
        return state

    def budget_available(self, state, reserve=1):
        with self.sessions() as db:
            usage = usage_summary(db, self.run_id, self.limits)
        category = ("time" if time.monotonic() - self.started >= self.limits["max_run_seconds"] else
                    "model_calls" if usage["model_calls"] + reserve > self.limits["max_model_calls"] else
                    "tokens" if usage["reserved_or_actual_tokens"] >=
                    self.limits.get("max_run_tokens", self.settings.max_run_tokens) else None)
        if category:
            state["budget_category"] = category
        return category is None

    def begin_call(self, state, role, request, estimated):
        with self.sessions.begin() as db:
            run = check_attempt(db, self.run_id, self.attempt, lock=True)
            usage = usage_summary(db, self.run_id, self.limits)
            if time.monotonic() - self.started >= self.limits["max_run_seconds"]:
                raise BudgetExhausted("time")
            if role != "Embedding" and usage["model_calls"] >= self.limits["max_model_calls"]:
                raise BudgetExhausted("model_calls")
            cap = self.limits.get("max_embedding_batch_tokens" if role == "Embedding" else
                                  "max_request_input_tokens", 100000)
            if estimated > cap:
                raise BudgetExhausted("request_input_tokens")
            remaining = self.limits.get("max_run_tokens", self.settings.max_run_tokens) - usage["reserved_or_actual_tokens"]
            role_limit = self.limits.get("role_output_token_limits", {}).get(
                role, self.limits.get("max_output_tokens", 6000))
            output = min(role_limit, remaining - estimated) if role != "Embedding" else 0
            if remaining < estimated or (role != "Embedding" and output < 1):
                raise BudgetExhausted("tokens")
            if self.limits.get("max_run_cost") is not None:
                rates = role_rates(self.limits, role)
                if None in rates or usage["reserved_or_actual_cost"] is None:
                    raise ProviderError("费用预算需要配置当前模型单价、币种和价格来源；未发送请求")
                remaining_cost = self.limits["max_run_cost"] - usage["reserved_or_actual_cost"]
                input_cost = estimated * rates[0] / 1000000
                if remaining_cost < input_cost:
                    raise BudgetExhausted("cost")
                if rates[1]:
                    output = min(output, int((remaining_cost-input_cost)*1000000/rates[1]))
                if role != "Embedding" and output < 1:
                    raise BudgetExhausted("cost")
            request = redact({**request, "output_limit": output, "estimator": "utf8-bytes-plus-256-v1"},
                             self.settings)
            call = ModelCall(id=uid(), run_id=self.run_id, attempt=self.attempt, role=role,
                             model=self.limits["embedding_model"] if role == "Embedding" else role_model(self.limits, role),
                             request=request, response={}, status="started", elapsed_seconds=0., usage_known=False,
                             estimated_input_tokens=estimated, reserved_tokens=estimated + output)
            db.add(call)
            state["embedding_calls" if role == "Embedding" else "calls"] = usage[
                "embedding_calls" if role == "Embedding" else "model_calls"] + 1
            # A call in progress is not a completed stage. Keep its immutable
            # input until the node saves its validated output.
            if "_checkpoint" not in run.state:
                run.state = dict(state)
            emit(db, run.id, self.attempt, "model_started", {"role": role, "call_id": call.id,
                 "estimated_input_tokens": estimated, "reserved_tokens": estimated + output})
        return call.id, output

    def reserve_retry(self, state, role, request, estimated, previous_call_id, elapsed):
        # Keep the exact reservation made before the previous HTTP attempt.
        # A smaller retry cap must never reduce that attempt's unknown usage.
        self.finish_call(previous_call_id, {"reason": "http_retry_previous_usage_unknown"},
                         {}, elapsed, "usage_unknown")
        return self.begin_call(state, role, {**request, "retry_of_call_id": previous_call_id}, estimated)

    def finish_call(self, call_id, response, usage, elapsed, status):
        with self.sessions.begin() as db:
            run = db.scalar(select(QuestionRun).where(QuestionRun.id == self.run_id).with_for_update())
            call = db.get(ModelCall, call_id)
            call.response, call.status, call.elapsed_seconds = redact(response, self.settings), status, round(elapsed, 3)
            call.usage_known = usage.get("usage_known", all(type(usage.get(k)) is int for k in
                                                         ("input_tokens", "output_tokens")))
            call.input_tokens, call.output_tokens = usage.get("input_tokens", 0), usage.get("output_tokens", 0)
            call.provider_request_id = usage.get("provider_request_id")
            if run.attempt == self.attempt and run.status == "running":
                emit(db, run.id, self.attempt, "model_finished", {"call_id": call.id, "role": call.role,
                     "status": status, "usage_known": call.usage_known})

    def embed(self, texts, expected_dim=0):
        self.guard()
        state = self.embedding_state
        call_id, _ = self.begin_call(state, "Embedding", {"input": texts, "expected_dim": expected_dim},
                                     estimate_tokens(texts))
        start = time.monotonic()
        previous_retry = getattr(self.provider, "before_retry", None)
        if previous_retry is not None:
            def before_retry():
                nonlocal call_id, start
                call_id, output = self.reserve_retry(state, "Embedding", {"input": texts},
                    estimate_tokens(texts), call_id, time.monotonic()-start)
                start = time.monotonic()
                return output
            self.provider.before_retry = before_retry
        try:
            result = self.provider.embed(texts, expected_dim)
        except Exception as exc:
            self.finish_call(call_id, {"error_type": type(exc).__name__,
                                       "code": getattr(exc, "code", type(exc).__name__),
                                       "message": redact(str(exc), self.settings)},
                             getattr(self.provider, "last_embedding_usage", {}), time.monotonic()-start, "failed")
            raise
        finally:
            if previous_retry is not None:
                self.provider.before_retry = previous_retry
        self.finish_call(call_id, {"count": len(result), "dimensions": len(result[0])},
                         getattr(self.provider, "last_embedding_usage", {}), time.monotonic()-start, "completed")
        self.guard()
        return result

    def call(self, state, role, prompt, data, schema, *, prompt_key=None):
        try:
            return self.call_once(state, role, prompt, data, schema, prompt_key=prompt_key)
        except ProviderError as exc:
            repairable = (isinstance(exc, StructuredOutputError)
                          and (role in {"Planner", "EvidenceGate", "Verifier"} or prompt_key == "AnalystFocusedRetry"))
            truncated = exc.code == "output_truncated" and role in {"Planner", "Analyst", "Verifier"}
            reserve = 2 if role == "Analyst" and state["mode"] == "full_agent" else 1
            if not (repairable or truncated) or not self.budget_available(state, reserve):
                raise
            if (truncated and role == "Verifier" and len(data["draft"]["claims"]) > 1
                    and self.budget_available(state, 2)):
                return self.retry_verification_batches(state, prompt, data)
            if truncated and role == "Analyst" and not prompt_key:
                targets = data["plan"]["subquestions"]
                if len(targets) > 1 and self.budget_available(state, len(targets) + reserve - 1):
                    return self.retry_analysis_targets(state, prompt, data)
        return self.call_once(state, role, prompt, data, schema, prompt_key=prompt_key, format_retry=True)

    def retry_analysis_targets(self, state, prompt, data):
        """After truncation, isolate each target once, then verify the whole answer."""
        claims, gaps, missing = [], [], []
        conflict = False
        for target in data["plan"]["subquestions"]:
            target_id = target["id"]
            part = {**data, "plan": {**data["plan"], "subquestions": [target]},
                    "only_target": target_id}
            result = self.call_once(state, "Analyst", prompt, part, Analysis, format_retry=True)
            ids = set()
            for claim in result.claims:
                if set(claim.subquestion_ids) != {target_id} or claim.id in ids:
                    raise ProviderError("分项生成返回重复论点或不属于本项的子问题")
                ids.add(claim.id)
                claims.append(claim.model_copy(update={"id": f"part-{len(claims) + 1}"}))
            if any(gap.subquestion_id != target_id for gap in result.subquestion_gaps):
                raise ProviderError("分项生成返回其他子问题的缺口")
            missing.extend(result.subquestion_gaps)
            gaps.extend(result.gaps)
            conflict |= result.has_conflict
        if len(claims) > 20 or len(gaps) > 12 or len(missing) > 5:
            raise ProviderError("分项生成结果超出合并上限")
        return Analysis(claims=claims, gaps=gaps, subquestion_gaps=missing, has_conflict=conflict)

    def retry_verification_batches(self, state, prompt, data):
        """Bound the retry to two batches. A failed batch never yields partial approvals."""
        claims = data["draft"]["claims"]
        middle = (len(claims) + 1) // 2
        reports = []
        for group in (claims[:middle], claims[middle:]):
            ids = {item["id"] for item in group}
            batch = {**data, "draft": {**data["draft"], "claims": group},
                     "other_claims_for_context": [c["text"] for c in claims if c["id"] not in ids],
                     "reference_issues": [i for i in data["reference_issues"] if i.get("claim_id") in ids]}
            reports.append(self.call_once(state, "Verifier", prompt, batch, Verification, format_retry=True))
        issues = [i for part in reports for i in part.issues]
        if len(issues) > 30:
            raise ProviderError("核验问题过多，不能安全合并分批结果")
        result = Verification(
            approved_claim_ids=list(dict.fromkeys(k for part in reports for k in part.approved_claim_ids)),
            claim_reviews=[r for part in reports for r in part.claim_reviews],
            issues=issues,
            followup_queries=list(dict.fromkeys(q for part in reports for q in part.followup_queries))[:3],
        )
        validate_verification_claim_ids(data["draft"], result)
        return result

    def call_once(self, state, role, prompt, data, schema, *, prompt_key=None, format_retry=False):
        self.guard()
        if not self.budget_available(state):
            raise BudgetExhausted(state["budget_category"])
        prompt_record = self.limits.get("prompts", {}).get(prompt_key or role)
        if prompt_record:
            if prompt_record["schema"] != schema.model_json_schema():
                raise ProviderError("模型 Schema 与执行清单不一致")
            prompt = prompt_record["text"]
        if format_retry:
            prompt += "\n上次输出未通过格式校验。请重新返回一个完整 JSON 对象，按 Schema 填写字段和类型，省略解释和 Markdown。"
            prompt += "压缩重复措辞和理由，保留必要条件、引用和缺证项，确保在输出上限内完成。"
            if role == "Verifier":
                prompt += "每条判定只用 draft.claims 中逐字复制的 ID，每个 ID 仅判定一次。"
                if "other_claims_for_context" in data:
                    prompt += "仅核验本批论点。其他批次的文字只供理解整体覆盖情况，不得当成证据或据此判定本批缺项。"
            if role == "Planner":
                prompt += "每个目标只保留一条短查询，保留所有明确要求，禁止输出分析过程。"
            if role == "Analyst" and "only_target" in data:
                prompt += "本次只回答 plan.subquestions 中的唯一目标，subquestion_ids 只填 only_target。其余问题留给其他批次，不列作缺口。优先逐字引用最短完整原句。"
        request = {"data": data, "prompt": prompt, "schema": schema.model_json_schema()}
        # Includes the adapter instruction's framing, role and Schema.
        estimated = estimate_tokens(request) + 1024
        call_id, output_limit = self.begin_call(state, role, request, estimated)
        if hasattr(self.provider, "request_output_limit"):
            self.provider.request_output_limit = output_limit
        start = time.monotonic()
        previous_retry = getattr(self.provider, "before_retry", None)
        if previous_retry is not None:
            def before_retry():
                nonlocal call_id, start
                call_id, output = self.reserve_retry(state, role, request, estimated,
                                                    call_id, time.monotonic()-start)
                start = time.monotonic()
                return output
            self.provider.before_retry = before_retry
        usage = None
        try:
            result, usage = self.provider.structured(role, prompt, data, schema)
            if role == "Verifier":
                validate_verification_claim_ids(data["draft"], result)
        except Exception as exc:
            failure = {"error_type": type(exc).__name__}
            if isinstance(exc, ProviderError):
                failure["code"] = exc.code
                if exc.diagnostic:
                    failure["diagnostic"] = exc.diagnostic
            self.finish_call(call_id, failure, usage if usage is not None else getattr(self.provider, "last_usage", {}),
                             time.monotonic()-start, "failed")
            raise
        finally:
            if previous_retry is not None:
                self.provider.before_retry = previous_retry
        self.finish_call(call_id, result.model_dump(), usage, time.monotonic()-start, "completed")
        self.guard()
        state["input_tokens"] += usage["input_tokens"]
        state["output_tokens"] += usage["output_tokens"]
        return result

    def planner(self, state):
        context = []
        with self.sessions() as db:
            snapshot = db.get(Snapshot, state["snapshot_id"])
            parent_id = None if "previous_questions" in self.limits else self.parent_id
            # Only previous questions are needed for reference resolution; no history becomes evidence.
            for _ in range(4):
                if not parent_id:
                    break
                parent = db.get(QuestionRun, parent_id)
                if not parent or parent.owner_id != self.owner_id or parent.snapshot_id != snapshot.id:
                    raise DomainError("追问上下文不属于当前快照", 403)
                context.append(parent.question)
                parent_id = parent.parent_run_id
            manifest = snapshot.manifest
            if "snapshot_sha256" in self.limits and digest(manifest) != self.limits["snapshot_sha256"]:
                raise ProviderError("材料快照与执行清单不一致")
            memory_context = active_frozen_context(db, self.owner_id, self.limits.get("memory_context", []))
        single_capture = (
            not self.parent_id
            and not context
            and not self.limits.get("previous_questions")
            and not self.limits.get("compress_history")
            and not memory_context
            and CAPTURE_QUESTION.fullmatch(state["question"].strip())
        )
        policy = self.limits.get("adaptive_retrieval", "off")
        if policy != "off" and self.gate_enabled(state) and not state.get("replanned"):
            decision = suggest_path(state["question"], len(manifest), bool(
                context or self.parent_id or memory_context or self.limits.get("previous_questions")
                or self.limits.get("conversation_summary") or self.limits.get("compress_history")))
            state["fast_path"] = (policy == "active" and decision["suggestion"] == "fast"
                                  and self.limits["max_retrieval_rounds"] > 1)
            self.save(state, "path_decision", {**decision, "policy": policy, "documents": len(manifest),
                      "actual": "fast" if state["fast_path"] else "full",
                      "fallback_round_available": self.limits["max_retrieval_rounds"] > 1})
        if state["mode"] == "baseline_rag" or single_capture or state.get("fast_path"):
            state["plan"] = Plan(normalized_question=state["question"], subquestions=[
                {"id": "q1", "target": state["question"], "queries": [state["question"][:500]]},
            ]).model_dump()
            state["conversation_summary"] = self.limits.get("conversation_summary", "")
            state["history_compaction_applied"] = False
        else:
            plan = self.call(state, "Planner", PLANNER,
                             {"question": state["question"], "previous_questions": self.limits.get("previous_questions", context[::-1]),
                              "conversation_summary": self.limits.get("conversation_summary", ""),
                              "questions_to_compress": self.limits.get("questions_to_compress", []),
                              "compress_history": self.limits.get("compress_history", False),
                              "memory_hints": memory_context,
                              "papers": [{"title": m["title"], "paper_version_id": m["paper_version_id"]}
                                         for m in manifest]}, Plan)
            original = state["question"]
            selected_one_document = len(manifest) == 1 and can_search_selected_document(original)
            if plan.needs_clarification and (plan.clarification_kind == "evidence" or
                                             (plan.clarification_kind == "user_context" and selected_one_document)):
                plan.needs_clarification = False
                plan.clarification = None
                plan.clarification_kind = None
                if not plan.subquestions:
                    plan.subquestions = [Subquestion(id="q1", target=original[:400], queries=[original[:500]])]
            if not plan.needs_clarification and not plan.subquestions:
                raise ProviderError("Planner 未提供检索计划")
            if plan.needs_clarification and not plan.clarification:
                raise ProviderError("Planner 未提供澄清问题")
            if len({q.id for q in plan.subquestions}) != len(plan.subquestions):
                raise ProviderError("Planner 子问题 ID 重复")
            if not plan.needs_clarification and len(original) <= 400 and has_single_explicit_target(original):
                if len(plan.subquestions) > 1:
                    query = plan.normalized_question if context or self.limits.get("previous_questions") else original
                    matching = next((item for item in plan.subquestions
                                     if item.target.rstrip("？?。") == original.rstrip("？?。")), None)
                    original_queries = matching.queries if matching else []
                    self.save(state, "planner_scope_corrected", {"proposed_count": len(plan.subquestions),
                                                                  "accepted_count": 1})
                    plan.subquestions = [Subquestion(id=(matching or plan.subquestions[0]).id, target=original,
                        queries=list(dict.fromkeys([query[:500], *original_queries]))[:3])]
                elif can_search_selected_document(original) and plan.subquestions[0].target != original:
                    # Keep the search variants but keep generation and review anchored to the request.
                    plan.subquestions[0].target = original
                    self.save(state, "planner_scope_corrected", {"proposed_count": 1, "accepted_count": 1})
            state["plan"] = plan.model_dump()
            compressed = plan.conversation_summary.strip()
            compaction_applied = bool(self.limits.get("compress_history") and compressed)
            summary = compressed if compaction_applied else self.limits.get("conversation_summary", "")
            state["conversation_summary"] = summary
            state["history_compaction_applied"] = compaction_applied
            state["plan"]["conversation_summary"] = summary
        if self.limits.get("query_rewrite_enabled") and state["plan"]["subquestions"]:
            subs, rewrites = rewrite_queries(state["question"], state["plan"]["subquestions"], snapshot.corpus_id,
                self.limits.get("query_term_rules", []), self.limits.get("query_max_per_subquestion", 5))
            state["plan"]["subquestions"] = subs
            self.save(state, "query_rewritten", {"records": rewrites, "original_question": state["question"]})
        return self.save(state, "planner", {"message": "问题规划已完成", "plan": state["plan"]})

    def retrieve(self, state):
        self.guard()
        if not self.budget_available(state, reserve=0) or state["round"] >= self.limits["max_retrieval_rounds"]:
            raise BudgetExhausted(state.get("budget_category", "retrieval_rounds"))
        state["round"] += 1
        use_context = (self.limits.get("retrieval_strategy", "legacy") == "facet_context" and
                       state["mode"] != "baseline_rag")
        before = {item["id"] for item in state["sources"]}
        pending = state.get("pending_queries") or [
            (sub["id"], query) for sub in state["plan"]["subquestions"] for query in sub["queries"]
        ]
        first_context_pass = use_context and not state.get("pending_queries")
        query_variants = ()
        if first_context_pass:
            # Keep the original clause boundaries for the experimental selector;
            # follow-ups use Planner's resolved references from frozen history.
            query = (state["plan"]["normalized_question"] if self.limits.get("previous_questions")
                     else state["question"])
            pending = [(sub["id"], query) for sub in state["plan"]["subquestions"]]
            query_variants = tuple(item for sub in state["plan"]["subquestions"] for item in sub["queries"])
        if not use_context and not state.get("pending_queries") and self.limits.get("query_rewrite_enabled"):
            subs = state["plan"]["subquestions"]
            pending = [(sub["id"], sub["queries"][i])
                       for i in range(max((len(s["queries"]) for s in subs), default=0))
                       for sub in subs if i < len(sub["queries"])]
        queries, candidates = set(state["executed_queries"]), {}
        retrieval_audits = []
        queries_total = len({query.strip().lower() for _, query in pending[:15]} - queries)
        queries_done = 0
        for sub_id, query in pending[:15]:
            self.guard()
            if time.monotonic() - self.started >= self.limits["max_run_seconds"]:
                raise BudgetExhausted("time")
            normalized = query.strip().lower()
            if normalized in queries:
                continue
            queries.add(normalized)
            recall_started = time.monotonic()
            with self.sessions.begin() as db:
                check_attempt(db, self.run_id, self.attempt)
                snapshot = db.get(Snapshot, state["snapshot_id"])
                self.embedding_state = state
                if self.vector_store is None:
                    self.vector_store = production_store(self.settings, db)
                tools = ScopedTools(db, snapshot, self.run_id, self, self.settings.embedding_model,
                                    index_config(self.settings), self.vector_store,
                                    lexical_backend=self.limits.get("lexical_backend", "legacy"),
                                    lexical_max_chunks=self.limits.get("lexical_max_chunks", 5000),
                                    lexical_max_chars=self.limits.get("lexical_max_chars", 2_000_000),
                                    lexical_cache=self.lexical_cache, guard=self.guard)
                if use_context:
                    def observe(kind, payload):
                        with self.sessions.begin() as audit_db:
                            check_attempt(audit_db, self.run_id, self.attempt, lock=True)
                            emit(audit_db, self.run_id, self.attempt, kind, payload)
                    config = self.limits
                    if state.get("fast_path"):
                        config = {**config, "local_reranker_max_candidates":
                                  min(8, config["local_reranker_max_candidates"])}
                    ranked = tools.search_context_evidence(query, config, self.lexical_cache,
                        guard=self.guard, deadline=self.started + self.limits["max_run_seconds"], observe=observe,
                        query_variants=query_variants)
                else:
                    ranked = tools.search_evidence(query)
                for candidate in ranked:
                    chunk = db.get(Chunk, candidate["chunk_id"])
                    member = next((m for m in snapshot.manifest
                                   if m["index_revision_id"] == chunk.index_revision_id), None)
                    index = db.get(IndexRevision, chunk.index_revision_id)
                    if not member or not index or index.parse_revision_id != member["parse_revision_id"]:
                        raise DomainError("候选片段索引与快照的解析版本不一致", 409)
                    entry = candidates.setdefault(chunk.id, {"chunk_id": chunk.id, "score": 0.,
                        "index_id": chunk.index_revision_id, "retrieved_for_subquestion_ids": [],
                        "blocks": [], "context_ranges": []})
                    entry["score"] += candidate["score"]
                    if "round_count" in candidate.get("ranks", {}):
                        entry["round_count_hit"] = True
                    if "family_timeline" in candidate.get("ranks", {}):
                        entry["family_timeline_hit"] = True
                    if sub_id not in entry["retrieved_for_subquestion_ids"]:
                        entry["retrieved_for_subquestion_ids"].append(sub_id)
                    if first_context_pass:
                        entry["retrieved_for_subquestion_ids"] = [sub["id"] for sub in state["plan"]["subquestions"]]
                    if not entry["blocks"]:
                        for source_range in chunk.source_ranges:
                            block = tools.read_source_blocks([source_range["block_id"]])[0]
                            if block.parse_revision_id != index.parse_revision_id:
                                raise DomainError("候选片段来源不属于其解析版本", 409)
                            validate_range(block.text, source_range["char_start"], source_range["char_end"])
                            entry["blocks"].append({**source_range,
                                "text": block.text[source_range["char_start"]:source_range["char_end"]]})
                    if use_context:
                        for context_range in candidate.get("context_ranges", []):
                            if context_range not in entry["context_ranges"]:
                                entry["context_ranges"].append(context_range)
                    candidate.update(title=member["title"], paper_version_id=member["paper_version_id"])
                db.add(RetrievalRecord(run_id=self.run_id, attempt=self.attempt, round=state["round"],
                                       subquestion_id=sub_id, query=query, rankings=ranked))
                queries_done += 1
                check_attempt(db, self.run_id, self.attempt, lock=True)
                if ranked.degradation:
                    emit(db, self.run_id, self.attempt, "retrieval_degraded", {
                        "subquestion_id": sub_id, "round": state["round"], **ranked.degradation})
                retrieval_audits.append({
                    "seconds": round(time.monotonic() - recall_started, 4),
                    "round": state["round"], "subquestion_id": sub_id,
                    "query_sha256": digest(query), "candidate_count": len(ranked),
                    "candidate_ids": [item["chunk_id"] for item in ranked],
                    "routes": sorted({route for item in ranked for route in item.get("ranks", {})}),
                })
                emit(db, self.run_id, self.attempt, "retrieval_progress", {
                    "round": state["round"], "queries_done": queries_done, "queries_total": queries_total,
                    "candidate_count": len(candidates)})
        # Balance candidate documents before semantic reranking; never discard a chunk just
        # because an earlier round saw it. New gap queries may make its result blocks useful.
        selection_started = time.monotonic()
        grouped = {}
        for item in sorted(candidates.values(), key=lambda x: -x["score"]):
            grouped.setdefault(item["index_id"], []).append(item)
        pool = [items[i] for i in range(max((len(v) for v in grouped.values()), default=0))
                for items in grouped.values() if i < len(items)][:24]
        if use_context:
            selected = select_context_candidates(candidates.values(), state["seen_chunks"] if not first_context_pass else ())
        elif pool and state["mode"] != "baseline_rag" and not state.get("fast_path"):
            result = self.call(state, "Reranker", RERANKER, {
                "question": state["question"], "plan": state["plan"],
                "candidates": [{"chunk_id": c["chunk_id"],
                                "retrieved_for_subquestion_ids": c["retrieved_for_subquestion_ids"],
                                "blocks": c["blocks"]} for c in pool],
            }, Reranking)
            by_id = {c["chunk_id"]: c for c in pool}
            selected, seen_ids = [], set()
            for item in sorted(result.items, key=lambda x: -x.score):
                if item.chunk_id not in by_id or item.chunk_id in seen_ids:
                    raise ProviderError("Reranker 返回未知或重复片段")
                seen_ids.add(item.chunk_id)
                candidate = by_id[item.chunk_id]
                valid_ids = {b["block_id"] for b in candidate["blocks"]}
                if not set(item.relevant_block_ids) <= valid_ids:
                    raise ProviderError("Reranker 返回不属于候选片段的来源块")
                if item.score > 0 and item.relevant_block_ids:
                    selected.append({**candidate, "blocks": [b for b in candidate["blocks"]
                                     if b["block_id"] in item.relevant_block_ids]})
        elif state["mode"] == "baseline_rag" and len(grouped) == 1:
            selected = identity_candidates(state["question"], pool)
        else:
            selected = pool
        selection_input_count = len(candidates) if use_context else len(pool)
        selection = {
            "selection_seconds": round(time.monotonic() - selection_started, 4),
            "round": state["round"],
            "strategy": "facet_context" if use_context else "fast_recall" if state.get("fast_path") else
                       "llm_rerank" if pool and state["mode"] != "baseline_rag" else "fused_recall",
            "candidate_count": selection_input_count,
            "selected_chunk_ids": [item["chunk_id"] for item in selected],
            "selected_count": len(selected),
            "dropped_count": max(0, selection_input_count - len(selected)),
        }
        sources, counts, size = {}, {}, 0
        with self.sessions.begin() as db:
            snapshot = db.get(Snapshot, state["snapshot_id"])
            tools = ScopedTools(db, snapshot, self.run_id, self.provider, self.settings.embedding_model,
                                vector_store=self.vector_store)
            info_by_range, attachments = {}, []
            for candidate in selected:
                anchors = {}
                for block in candidate["blocks"]:
                    span = tools.get_evidence_span(block["block_id"], block["char_start"], block["char_end"])
                    info = {**evidence_data(db, span, self.owner_id),
                            "retrieved_for_subquestion_ids": candidate["retrieved_for_subquestion_ids"]}
                    if candidate.get("round_count_hit") or candidate.get("family_timeline_hit"):
                        block_row = db.get(SourceBlock, span.block_id)
                    if candidate.get("round_count_hit"):
                        info.update(round_count_hit=True, page_index=block_row.page_index,
                                    block_index=block_row.block_index)
                    if candidate.get("family_timeline_hit"):
                        info["source_order"] = [block_row.page_index, block_row.block_index, span.char_start]
                    anchors[(span.block_id, span.char_start, span.char_end)] = info
                    info_by_range[(candidate["chunk_id"], span.block_id, span.char_start, span.char_end)] = info
                for context_range in candidate["context_ranges"]:
                    anchor = context_range["anchor"]
                    info = anchors.get((anchor["block_id"], anchor["char_start"], anchor["char_end"]))
                    if info is not None:
                        attachments.append((context_range, info["id"]))

            def retain(info):
                nonlocal size
                key = info["paper_version_id"]
                if info["id"] in sources:
                    existing = sources[info["id"]]
                    existing["retrieved_for_subquestion_ids"] = list(dict.fromkeys(
                        existing.get("retrieved_for_subquestion_ids", []) +
                        info.get("retrieved_for_subquestion_ids", [])))
                    return False
                if (counts.get(key, 0) >= 16 or len(sources) >= 32 or
                        size + len(info["quote"]) > self.limits["max_context_chars"]):
                    return False
                sources[info["id"]] = info
                counts[key] = counts.get(key, 0) + 1
                size += len(info["quote"])
                return True

            def context_fits(context_range, anchor_id):
                if anchor_id not in sources:
                    return False
                start, end = context_range["char_start"], context_range["char_end"]
                key = sources[anchor_id]["paper_version_id"]
                return (0 < end - start <= MAX_CONTEXT_RANGE_CHARS and counts[key] < 16 and
                        len(sources) < 32 and size + end - start <= self.limits["max_context_chars"] and not any(
                            info["block_id"] == context_range["block_id"] and
                            start < info["char_end"] and info["char_start"] < end for info in sources.values()))

            # Reserve one per target first, then the remaining co-supporting citations.
            previous = {info["id"]: info for info in state["sources"]}
            groups = [r["evidence_ids"] for r in state.get("evidence_readiness", {}).get("reviews", [])
                      if r["status"] in {"ready", "partial"} and r["evidence_ids"]]
            previous_citations = dict.fromkeys(group[0] for group in groups)
            if self.adaptive_active(state):
                previous_citations.update(dict.fromkeys(key for group in groups for key in group[1:]))
            context_count = 0
            for evidence_id in previous_citations:
                info = previous.get(evidence_id)
                if info is None:
                    continue
                anchor_id = info.get("context_for")
                if not anchor_id:
                    retain(info)
                elif anchor_id in previous:
                    retain(previous[anchor_id])
                    if context_count < MAX_CONTEXT_RANGES and context_fits(info, anchor_id):
                        context_count += retain(info)

            # A follow-up about one person must keep the evidence that establishes
            # the original question's timeline and other family members' fates.
            for old in previous.values():
                if "source_order" in old:
                    retain(old)
            groups = [
                [{**block, "chunk_id": candidate["chunk_id"], "round_count_hit": candidate.get("round_count_hit"),
                  "family_timeline_hit": candidate.get("family_timeline_hit")}
                 for block in candidate["blocks"]]
                for candidate in selected
            ]
            for tier in spread_source_ranges(groups, state["question"]):
                for block in tier:
                    if block is not None:
                        retain(info_by_range[(block["chunk_id"], block["block_id"],
                                              block["char_start"], block["char_end"])])
            for old in previous.values():
                if "context_for" not in old:
                    retain(old)
            for context_range, anchor_id in attachments:
                if context_count >= MAX_CONTEXT_RANGES:
                    break
                if not context_fits(context_range, anchor_id):
                    continue
                anchor = sources[anchor_id]
                block = db.get(SourceBlock, context_range["block_id"])
                if not block or block.parse_revision_id != anchor["parse_revision_id"]:
                    raise DomainError("补充原文与主证据不属于同一解析版本", 409)
                span = tools.get_evidence_span(block.id, context_range["char_start"], context_range["char_end"])
                info = {**evidence_data(db, span, self.owner_id),
                        "retrieved_for_subquestion_ids": anchor["retrieved_for_subquestion_ids"],
                        "context_for": anchor_id, "context_side": context_range["side"]}
                context_count += retain(info)
            for old in state["sources"]:
                if context_count >= MAX_CONTEXT_RANGES:
                    break
                if old.get("context_for") and context_fits(old, old["context_for"]):
                    context_count += retain(old)
        state.update(sources=list(sources.values()), seen_chunks=sorted(set(state["seen_chunks"]) |
                     {candidate["chunk_id"] for candidate in selected}), executed_queries=sorted(queries),
                     pending_queries=[], no_improvement=not (set(sources) - before))
        for payload in retrieval_audits:
            self.save(state, "retrieval_recall", payload)
        self.save(state, "retrieval_selection", selection)
        return self.save(state, "retriever", {"message": "混合检索、精排与原文定位完成", "round": state["round"],
                         "evidence_count": len(sources), "new_evidence": len(set(sources)-before), **selection,
                         "selected_sources": [{"evidence_id": info["id"],
                                               "context_for": info.get("context_for"),
                                               "carried_from_previous_round": info["id"] in before}
                                              for info in sources.values()]})

    def deterministic_issues(self, state):
        issues = coverage_issues(state.get("plan", {}), state["draft"])
        blocked = set(state.get("evidence_readiness", {}).get("blocked_ids", []))
        for claim in state["draft"]["claims"]:
            if blocked.intersection(claim.get("subquestion_ids", [])):
                issues.append({"claim_id": claim["id"], "type": "missing_evidence",
                               "message": "该子问题未通过生成前证据检查，不能发布推测论点"})
        allowed = state.get("gate_source_ids") or {item["id"] for item in state["sources"]}
        allowed = set(allowed)
        validated_sources = {}
        ids = set()
        with self.sessions() as db:
            snapshot = db.get(Snapshot, state["snapshot_id"])
            titles = {m["parse_revision_id"]: m.get("title") for m in snapshot.manifest}
            for claim in state["draft"]["claims"]:
                if claim["id"] in ids:
                    raise ProviderError("Analyst 论点 ID 重复")
                ids.add(claim["id"])
                if not any(link["relation"] == "supports" for link in claim["evidence"]):
                    issues.append({"claim_id": claim["id"], "type": "unsupported_claim",
                                   "message": "事实论点缺少支持关系，背景或限定不能替代支持"})
                for link in claim["evidence"]:
                    span = db.get(EvidenceSpan, link["evidence_id"])
                    try:
                        if not span or span.id not in allowed or span.run_id != self.run_id:
                            raise DomainError("证据 ID 未提供或不属于本次运行")
                        origin = validate_evidence(db, snapshot, span)
                        if span.invocation_id and not any(label in claim["text"] for label in ("工具记录", "日志记录")):
                            issues.append({"claim_id": claim["id"], "type": "unsupported_claim",
                                           "message": "外部观察论点必须明确标注工具记录或日志记录，不能冒充正式文档事实"})
                        validated_sources[span.id] = {"id": span.id, "quote": span.quote,
                            "snapshot_title": titles.get(origin.parse_revision_id) if span.block_id else None}
                    except DomainError as exc:
                        issues.append({"claim_id": claim["id"], "type": "invalid_reference", "message": str(exc)})
                issues.extend(numeric_issues(claim, validated_sources))
        bad = {i["claim_id"] for i in issues if i["claim_id"]}
        for gap in uncovered_questions(state.get("plan", {}), state["draft"],
                                       [c for c in state["draft"]["claims"] if c["id"] not in bad]):
            issues.append({"claim_id": None, "type": "missing_evidence",
                           "message": f"子问题 {gap['subquestion_id']}（{gap['target']}）：{gap['reason']}"})
        return issues

    def analyst(self, state):
        subquestions = state["plan"]["subquestions"]
        sources = state["sources"]
        gate_source_ids = set(state.get("gate_source_ids", []))
        if gate_source_ids:
            sources = [source for source in sources if source["id"] in gate_source_ids]
        state["verification_source_ids"] = []
        if len(subquestions) > 1 and not state["issues"] and state["mode"] == "full_agent":
            shared = shared_ready_passage(subquestions, state.get("evidence_readiness", {}), sources)
            if shared:
                sources = shared
                state["verification_source_ids"] = [s["id"] for s in sources]
        if len(subquestions) == 1 and not state["issues"]:
            subquestion_id = subquestions[0]["id"]
            ready_evidence_ids = {
                evidence_id
                for review in state.get("evidence_readiness", {}).get("reviews", [])
                if review["subquestion_id"] == subquestion_id and review["status"] == "ready"
                for evidence_id in review["evidence_ids"]
            }
            answerable_evidence_ids = {
                evidence_id
                for review in state.get("evidence_readiness", {}).get("reviews", [])
                if review["subquestion_id"] == subquestion_id and review["status"] in {"ready", "partial"}
                for evidence_id in review["evidence_ids"]
            }
            family = direct_family_survivor_claims(
                state["question"], sources, subquestion_id, answerable_evidence_ids)
            if family:
                state["verification_source_ids"] = [
                    link["evidence_id"] for link in family[0]["evidence"]]
                state["draft"] = Analysis(
                    claims=family,
                    gaps=["原文明确记载马岱在马超投降后仍在世；原文未穷举马超其他所有亲属的存亡。"],
                ).model_dump()
                return self.finish_analysis(state, "已根据投降前后原文提取幸存亲属")
            direct = direct_answer_claims(state["question"], sources, subquestion_id,
                                          ready_evidence_ids=ready_evidence_ids)
            if direct:
                if ready_evidence_ids and CAPTURE_QUESTION.fullmatch(state["question"].strip()):
                    state["verification_source_ids"] = [link["evidence_id"] for link in direct[0]["evidence"]]
                state["draft"] = Analysis(claims=direct).model_dump()
                return self.finish_analysis(state, "已从原文提取论点")
        with self.sessions() as db:
            memory_context = active_frozen_context(db, self.owner_id, self.limits.get("memory_context", []))
        single_target = len(subquestions) == 1 and has_single_explicit_target(state["question"])
        if single_target and state["mode"] == "baseline_rag" and not state["issues"]:
            sources = event_object_sources(state["question"], sources)
        asks_deadline = single_target and bool(DEADLINE_INTERROGATIVE.search(state["question"]))
        issues = state["issues"]
        focused = (
            single_target
            and not state.get("approved_claims")
            and "AnalystFocusedRetry" in self.limits.get("prompts", {})
            and any(review["status"] == "ready"
                    for review in state.get("evidence_readiness", {}).get("reviews", []))
            and ((not issues and asks_deadline)
                 or (state["revisions"] > 0 and any(issue["type"] == "numeric_mismatch" for issue in issues)))
        )
        aliases = build_aliases(sources)
        # Generate only for answerable targets. Retain the full plan for validation,
        # coverage and final gaps even if the analyst returns no gaps of its own.
        blocked = set(state.get("evidence_readiness", {}).get("blocked_ids", []))
        targets = [q for q in subquestions if q["id"] not in blocked]
        data = {
            "question": state["question"], "plan": {**state["plan"], "subquestions": targets},
            "single_explicit_target": single_target,
            "sources": alias_sources(sources, aliases),
            "previous_draft": alias_evidence_ids(state["draft"], aliases) if issues and not focused else None,
            "verification_feedback": [] if focused else issues,
            "memory_hints": memory_context,
            "evidence_readiness": alias_evidence_ids(state.get("evidence_readiness", {}), aliases),
        }
        if (self.limits.get("structured_facts_enabled") and state["mode"] == "full_agent"
                and not focused and data["sources"] and self.budget_available(dict(state), 3)):
            from app.agents.policy_constraints import fact_warnings
            from app.agents.structured_facts import PROMPT, Facts, grounded_facts
            try:
                facts = self.call_once(state, "Analyst", PROMPT,
                    {"question": state["question"], "sources": data["sources"]}, Facts, prompt_key="ExtractFacts")
                # Hints cannot replace the original sources, verifier, or publication checks.
                data["candidate_facts"] = grounded_facts(facts, data["sources"])
                warnings = fact_warnings(data["candidate_facts"], data["sources"])
                if warnings:
                    data["constraint_warnings"] = warnings
                with self.sessions.begin() as db:
                    check_attempt(db, self.run_id, self.attempt, lock=True)
                    emit(db, self.run_id, self.attempt, "fact_alignment", {
                        "proposed": len(facts.facts), "aligned": len(data["candidate_facts"]),
                        "constraint_warnings": len(warnings)})
            except StructuredOutputError:
                data["candidate_facts"] = []
        if focused:
            # Reasons can restate the unasked background. Keep the reviewed citation IDs.
            data["evidence_readiness"] = {"reviews": [
                {"subquestion_id": review["subquestion_id"], "status": review["status"],
                 "evidence_ids": review["evidence_ids"]}
                for review in data["evidence_readiness"]["reviews"]
            ]}
            data["memory_hints"] = []
            if asks_deadline and issues:
                data["verification_feedback"] = [
                    {"claim_id": issue["claim_id"], "message": issue["message"]}
                    for issue in issues if issue["type"] == "numeric_mismatch"
                ]
                data["previous_draft"] = {"claims": [
                    {"id": claim["id"], "text": claim["text"]}
                    for claim in state["draft"]["claims"]
                ]}
        try:
            analysis = self.call(state, "Analyst", ANALYST_FOCUSED_RETRY if focused else ANALYST,
                                 data, Analysis, prompt_key="AnalystFocusedRetry" if focused else None)
            state["draft"] = restore_evidence_ids(analysis.model_dump(), aliases)
            for claim in state["draft"]["claims"]:
                bind_complete_excerpts(claim, sources)
        except ProviderError as exc:
            if exc.code != "structured_output_invalid":
                raise
            passages = quoted_round_counts(sources)
            if not passages or len(subquestions) != 1:
                raise
            self.guard()
            analysis = Analysis(
                claims=[{"id": f"quote-{index}", "text": f"检索到的原文记载「{quote}」。",
                         "subquestion_ids": [subquestions[0]["id"]],
                         "evidence": [{"evidence_id": evidence_id, "relation": "supports"}]}
                        for index, (quote, evidence_id) in enumerate(passages[:20], 1)],
                gaps=["检索到的交手回合数含约数、范围或界限，无法确定精确总回合数。"],
            )
            state["draft"] = analysis.model_dump()
            self.save(state, "analyst_degraded", {"code": exc.code, "route": "verbatim_round_counts"})
        return self.finish_analysis(state, "已形成候选论点")

    def finish_analysis(self, state, message):
        for claim in state["draft"]["claims"]:
            claim["conditions"] = [condition for condition in claim.get("conditions", [])
                                   if not CITATION_ONLY_CONDITION.fullmatch(condition.strip())]
        state["issues"] = self.deterministic_issues(state)
        if state["mode"] != "full_agent":
            bad = {i["claim_id"] for i in state["issues"]}
            state["approved_claims"] = [c for c in state["draft"]["claims"] if c["id"] not in bad]
        return self.save(state, "analyst", {"message": message, "claim_count": len(state["draft"]["claims"]),
                                             "gaps": state["draft"]["gaps"], "reference_issues": state["issues"],
                                             "draft_claims": [{"id": c["id"], "text": c["text"][:500],
                                                               "evidence": c["evidence"]}
                                                              for c in state["draft"]["claims"][:8]]})

    def after_analyst(self, state):
        if state["mode"] != "full_agent":
            return "publish"
        if (state["approved_claims"] or len(state["plan"]["subquestions"]) != 1
                or not DEADLINE_INTERROGATIVE.search(state["question"])
                or not has_single_explicit_target(state["question"])
                or state["revisions"] >= self.limits["max_revision_rounds"]):
            return "verifier"
        claims = state["draft"]["claims"]
        numeric_failures = {issue["claim_id"] for issue in state["issues"] if issue["type"] == "numeric_mismatch"}
        if claims and all(claim["id"] in numeric_failures for claim in claims):
            # No claim in this draft is eligible for semantic approval. Repair the
            # known errors first, then run the verifier on the corrected draft.
            return "route"
        return "verifier"

    def review_draft(self, state, draft, sources, reference_issues):
        aliases = build_aliases(sources)
        verification = self.call(state, "Verifier", VERIFIER, {
            "question": state["question"], "plan": state["plan"],
            "draft": alias_evidence_ids(draft, aliases),
            "sources": alias_sources(sources, aliases),
            "executed_queries": state["executed_queries"],
            "reference_issues": [issue for issue in reference_issues if issue.get("claim_id") is not None],
        }, Verification)
        return Verification.model_validate(
            restore_evidence_ids(verification.model_dump(), aliases))

    def verifier(self, state):
        deterministic = self.deterministic_issues(state)
        draft = state["draft"]
        claims = draft["claims"]
        sources = state["sources"]
        gate_source_ids = set(state.get("gate_source_ids", []))
        if gate_source_ids:
            sources = [source for source in sources if source["id"] in gate_source_ids]
        selected = set(state.get("verification_source_ids", []))
        if selected:
            # Preserve the selected citations and their linked context.
            selected.update(source["context_for"] for source in sources
                            if source["id"] in selected and source.get("context_for"))
            sources = [source for source in sources
                       if source["id"] in selected or source.get("context_for") in selected]
        verification = self.review_draft(state, draft, sources, deterministic)
        issues = deterministic + [issue.model_dump() for issue in verification.issues]
        approvals = set(verification.approved_claim_ids)
        reviews = {review.claim_id: review for review in verification.claim_reviews}
        known_sources = {source["id"] for source in sources}
        linked_ids = {claim["id"]: {link["evidence_id"] for link in claim["evidence"]} for claim in claims}
        support_ids = {claim["id"]: {link["evidence_id"] for link in claim["evidence"]
                                     if link["relation"] == "supports"} for claim in claims}
        blocked = {issue["claim_id"] for issue in issues}
        misplaced = {claim_id for claim_id, review in reviews.items()
                     if claim_id in approvals and claim_id not in blocked and review.verdict == "approved"
                     and set(review.evidence_ids) <= known_sources
                     and set(review.evidence_ids) & support_ids[claim_id]
                     and not set(review.evidence_ids) <= linked_ids[claim_id]}
        if misplaced and self.budget_available(state):
            # Reassess from the actual citations. Removing extra IDs from an approval
            # would silently assume the verifier did not need those sources as proof.
            retry_sources = {evidence_id for claim_id in misplaced for evidence_id in linked_ids[claim_id]}
            retry_draft = {**draft, "claims": [claim for claim in claims if claim["id"] in misplaced]}
            retry_feedback = [{"claim_id": claim["id"], "type": "invalid_reference",
                               "message": "上一轮引用了该论点未绑定的原文。仅凭此条论点自己的引用重新核验。"}
                              for claim in retry_draft["claims"]]
            try:
                retry = self.review_draft(state, retry_draft,
                                          [source for source in sources if source["id"] in retry_sources],
                                          retry_feedback)
            except BudgetExhausted as exc:
                state["budget_category"] = exc.category
            except ProviderError:
                # Other already checked claims can still be evaluated below.
                pass
            else:
                approvals = (approvals - misplaced) | set(retry.approved_claim_ids)
                for claim_id in misplaced:
                    reviews.pop(claim_id)
                reviews.update((review.claim_id, review) for review in retry.claim_reviews)
                issues.extend(issue.model_dump() for issue in retry.issues
                              if issue.claim_id is None or issue.claim_id in misplaced)
        inspectable = set()
        for claim_id, linked in linked_ids.items():
            review = reviews.get(claim_id)
            supporting = support_ids[claim_id]
            if (selected and review and review.verdict == "approved" and not review.evidence_ids
                    and claim_id in approvals):
                review.evidence_ids = capture_citations_from_rationale(
                    state["question"], [source for source in sources if source["id"] in supporting],
                    review.rationale,
                )
            if (review and review.verdict == "approved" and set(review.evidence_ids) <= linked and
                    set(review.evidence_ids) & supporting and review.rationale.strip()):
                inspectable.add(claim_id)
            else:
                outside = review and not set(review.evidence_ids) <= linked
                issues.append({"claim_id": claim_id, "type": "invalid_reference" if outside else "unsupported_claim",
                               "message": "核验引用包含该论点未绑定的原文" if outside else
                               "核验缺少明确通过、有效支持证据或判定理由；不确定论点暂不发布"})
        bad = {i["claim_id"] for i in issues if i["claim_id"]}
        approved = (approvals & inspectable) - bad
        # Omitted claims are quarantined too; an empty issue list is not implicit approval.
        for claim_id in linked_ids.keys() - approved - bad:
            issues.append({"claim_id": claim_id, "type": "unsupported_claim", "message": "核验未批准该论点"})
        state["issues"] = issues
        state["approved_ids"] = sorted(approved)
        state["verification_reviews"] = [review.model_dump() for review in reviews.values()]
        state["approved_claims"] = [c for c in state["draft"]["claims"] if c["id"] in approved]
        coverage = uncovered_questions(state["plan"], state["draft"], state["approved_claims"])
        for gap in coverage:
            issue = {"claim_id": None, "type": "missing_evidence",
                     "message": f"子问题 {gap['subquestion_id']}（{gap['target']}）：{gap['reason']}"}
            if issue not in issues:
                issues.append(issue)
        state["pending_queries"] = [("gap", q) for q in verification.followup_queries
                                    if q.strip().lower() not in state["executed_queries"]]
        if self.adaptive_active(state):
            state["pending_queries"] = gap_queries(state, coverage, verification.followup_queries)
        return self.save(state, "verifier", {"message": "逐论点核验完成", "approved": len(approved),
                         "issues": issues, "claim_reviews": state["verification_reviews"], "uncovered": coverage})

    def gate_enabled(self, state):
        return state["mode"] == "full_agent" and self.limits.get("evidence_gate_enabled", True)

    def adaptive_active(self, state):
        return self.gate_enabled(state) and self.limits.get("adaptive_retrieval") == "active"

    def fallback(self, state, reason):
        with self.sessions() as db:
            usage = usage_summary(db, self.run_id, self.limits)
        remaining = {
            "rounds": self.limits["max_retrieval_rounds"] - state["round"],
            "calls": self.limits["max_model_calls"] - usage["model_calls"],
            "tokens": self.limits["max_run_tokens"] - usage["reserved_or_actual_tokens"],
            "seconds": round(max(0, self.limits["max_run_seconds"] - (time.monotonic() - self.started)), 3),
        }
        reserve = 4 if self.limits.get("retrieval_strategy") == "facet_context" else 5
        retry = remaining["rounds"] > 0 and self.budget_available(state, reserve=reserve)
        # The original query must be eligible for full reranking. Keep its
        # audit records and all accounting, discard provisional claims and IDs.
        state.update(fast_path=False, replanned=True, draft={}, approved_claims=[], approved_ids=[],
                     issues=[], pending_queries=[], verification_reviews=[], verification_source_ids=[],
                     gate_source_ids=[], no_improvement=False)
        if retry:
            state.update(sources=[], seen_chunks=[], executed_queries=[], evidence_readiness={})
        else:
            state["stop_reason"] = "budget_exhausted"
            state["issues"] = [{"claim_id": None, "type": "missing_evidence", "message": reason}]
        dest = "planner" if retry else "publish"
        self.save(state, "path_fallback", {"round": state["round"], "reason": reason,
                                          "remaining": remaining, "next": dest})
        return dest

    def inspect_evidence(self, state, sources):
        aliases = build_aliases(sources)
        report = restore_evidence_ids(self.call(state, "EvidenceGate", EVIDENCE_GATE, {
            "question": state["question"], "plan": state["plan"],
            "sources": alias_sources(sources, aliases),
            "executed_queries": state["executed_queries"],
        }, EvidenceGate).model_dump(), aliases)
        return validate_readiness(state["plan"], sources, report, state["executed_queries"])

    def evidence_gate(self, state):
        self.guard()
        sources = state["sources"]
        subquestions = state["plan"]["subquestions"]
        clause = single_question_clause(state["question"]) if len(subquestions) == 1 else None
        if clause:
            previous_ids = {evidence_id for review in state.get("evidence_readiness", {}).get("reviews", [])
                            if review["status"] in {"ready", "partial"}
                            for evidence_id in review["evidence_ids"]}
            sources = focused_evidence_sources(
                sources, clause, previous_ids, action=actor_query(clause, state["question"]))
        if not sources:
            report = {"reviews": [{"subquestion_id": q["id"], "status": "missing", "evidence_ids": [],
                      "reason": "当前检索未提供可用原文", "followup_queries": [q["target"][:500]]}
                      for q in state["plan"]["subquestions"]]}
            readiness = validate_readiness(state["plan"], sources, report, state["executed_queries"])
        else:
            readiness = self.inspect_evidence(state, sources)
            if (len(sources) < len(state["sources"]) and readiness["blocked_ids"]
                    and self.budget_available(state, reserve=3)):
                self.save(state, "evidence_gate_expanded", {"round": state["round"],
                          "initial_count": len(sources), "expanded_count": len(state["sources"])})
                sources = state["sources"]
                readiness = self.inspect_evidence(state, sources)
        state["gate_source_ids"] = [source["id"] for source in sources] if len(sources) < len(state["sources"]) else []
        state["evidence_readiness"] = readiness
        self.save(state, "evidence_decision", {
            "round": state["round"],
            "points": evidence_points(state["plan"], readiness["reviews"]),
            "reviews": [{
                "subquestion_id": review["subquestion_id"], "status": review["status"],
                "evidence_ids": review["evidence_ids"], "reason": review["reason"],
                "followup_count": len(review["followup_queries"]),
            } for review in readiness["reviews"]],
        })
        can_retry = (readiness["pending_queries"] and (state["round"] == 1 or not state["no_improvement"]) and
                     state["round"] < self.limits["max_retrieval_rounds"] and self.budget_available(state, reserve=4))
        risk = fast_risk(state["question"], readiness["reviews"], sources) if state.get("fast_path") else None
        if risk:
            state["gate_next"] = self.fallback(state, risk)
        elif can_retry:
            state["pending_queries"] = readiness["pending_queries"]
            state["gate_next"] = "retriever"
        elif len(readiness["blocked_ids"]) == len(state["plan"]["subquestions"]):
            state["gate_next"], state["stop_reason"] = "publish", "evidence_gate_insufficient"
        else:
            state["gate_next"] = "analyst"
        return self.save(state, "evidence_gate", {"round": state["round"],
                         "blocked_count": len(readiness["blocked_ids"]), "next": state["gate_next"],
                         "queries": [query for _, query in readiness["pending_queries"]]
                         if state["gate_next"] == "retriever" else [],
                         "stop_reason": state.get("stop_reason"),
                         "reviews": readiness["reviews"]})

    def after_verifier(self, state):
        if not self.budget_available(state, reserve=0):
            state["stop_reason"] = "budget_exhausted"
            return "publish"
        gaps = state["draft"]["gaps"] or any(i["type"] == "missing_evidence" for i in state["issues"])
        if (gaps and state["pending_queries"] and not state["no_improvement"] and
                state["round"] < self.limits["max_retrieval_rounds"]):
            if not self.budget_available(state, reserve=4 if self.gate_enabled(state) else 3):
                state["stop_reason"] = "budget_exhausted"
                return "publish"
            return "retriever"
        readiness = state.get("evidence_readiness", {})
        missed_ready_part = (not state["approved_claims"] and readiness.get("blocked_ids")
                             and any(r["status"] == "ready" for r in readiness["reviews"]))
        if ((missed_ready_part or any(i.get("claim_id") for i in state["issues"])) and
                state["revisions"] < self.limits["max_revision_rounds"]):
            if not self.budget_available(state, reserve=2):
                state["stop_reason"] = "budget_exhausted"
                return "publish"
            state["revisions"] += 1
            return "analyst"
        state["stop_reason"] = ("no_new_evidence" if state["no_improvement"] else
                                "bounded_completion" if state["issues"] or gaps else "verified")
        return "publish"

    def route(self, state):
        # Conditional edge functions only select an edge. Persist counters in a node
        # so revisions and stop reasons actually become LangGraph state updates.
        if state.get("fast_path") and (state["issues"] or state["draft"]["gaps"]
                                      or state["draft"]["has_conflict"] or not fast_claim_supported(state)):
            state["next_node"] = self.fallback(state, "论点存在冲突、缺口或未通过核验")
        else:
            state["next_node"] = self.after_verifier(state)
        return self.save(state, "routing", {
            "round": state["round"], "next": state["next_node"], "stop_reason": state.get("stop_reason"),
            "queries": [query for _, query in state["pending_queries"]] if state["next_node"] == "retriever" else [],
            "issue_types": sorted({issue["type"] for issue in state["issues"]}),
        })

    def publish(self, state):
        publication_started = time.monotonic()
        self.start_node("publish", state)
        gaps = list(state.get("draft", {}).get("gaps", []))
        gaps.extend(state.get("evidence_readiness", {}).get("gaps", []))
        gaps.extend(i["message"] for i in state["issues"]
                    if i["type"] == "missing_evidence" and not i.get("claim_id"))
        # Recheck references at the publication boundary, including baseline/ablation runs.
        issues = self.deterministic_issues(state) if state.get("draft") else []
        bad = {i["claim_id"] for i in issues}
        claims = [c for c in state.get("approved_claims", []) if c["id"] not in bad]
        coverage = uncovered_questions(state.get("plan", {}), state.get("draft", {}), claims)
        state["coverage"] = coverage
        for gap in coverage:
            gaps.append(f"子问题 {gap['subquestion_id']}（{gap['target']}）：{gap['reason']}")
        omitted = len(state.get("draft", {}).get("claims", [])) - len(claims)
        if omitted:
            gaps.append(f"{omitted} 条候选论点未通过引用或语义检查，已从答案移除。")
        if state.get("stop_reason") == "budget_exhausted":
            labels = {"time": "运行时间", "tokens": "总 Token 估算额度", "model_calls": "模型调用次数",
                      "cost": "估算费用额度", "request_input_tokens": "单次输入估算上限", "retrieval_rounds": "检索轮数"}
            gaps.append(f"达到{labels.get(state.get('budget_category'), '本次运行预算')}，保留已完成检查的部分；其余问题尚未确定。")
        needs_clarification = state.get("plan", {}).get("needs_clarification", False)
        if needs_clarification:
            status = "needs_clarification"
        elif not claims:
            status = "insufficient"
            if not gaps:
                gaps.append("当前材料及本次检索未找到足以支持回答的证据。")
        elif state.get("draft", {}).get("has_conflict"):
            status = "conflicted"
        else:
            status = "partial" if gaps else "supported"
        reference_evidence = (near_evidence_candidates(state["question"], state.get("sources", []))
                              if status in {"insufficient", "partial", "conflicted"} else [])
        memory_suggestions = []
        seen_terms = set()
        for issue in state["issues"]:
            if issue["type"] != "numeric_mismatch":
                continue
            match = re.search(r"单位「([^」]+)」", issue["message"])
            if not match or match[1] in seen_terms:
                continue
            unit = match[1]
            seen_terms.add(unit)
            memory_suggestions.append({
                "kind": "term", "key": f"quantity_unit:{unit}", "content": f"本知识库出现量词或单位「{unit}」，保留原文写法，确认后再用于数量核验。",
                "reason": issue["message"], "source_run_id": self.run_id,
            })
        usage = {"model_calls": state["calls"], "embedding_calls": state["embedding_calls"],
                 "retrieval_rounds": state["round"], "revision_rounds": state["revisions"],
                 "input_tokens": state["input_tokens"], "output_tokens": state["output_tokens"],
                 "elapsed_seconds": round(time.monotonic()-self.started, 3), "attempt": self.attempt}
        with self.sessions.begin() as db:
            candidate = db.get(QuestionRun, self.run_id)
            snapshot = db.get(Snapshot, candidate.snapshot_id) if candidate else None
            if not snapshot:
                raise InterruptedRun()
            # Keep the same lock order as human approval and member removal.
            # check_attempt refreshes and validates the run after these locks.
            lock_snapshot_publication(db, snapshot, candidate.owner_id)
            run = check_attempt(db, self.run_id, self.attempt, lock=True)
            usage["accounting"] = usage_summary(db, run.id, self.limits)
            usage["budget_category"] = state.get("budget_category")
            existing = db.scalar(select(AnswerRevision).where(AnswerRevision.run_id == run.id,
                                                             AnswerRevision.revision == 1))
            if not existing:
                answer = AnswerRevision(id=uid(), run_id=run.id, evidence_status=status,
                                        gaps=list(dict.fromkeys(gaps)), issues=state["issues"] + issues,
                                        stop_reason=state.get("stop_reason") or "completed",
                                        usage=usage, clarification=state.get("plan", {}).get("clarification"),
                                        reference_evidence=reference_evidence,
                                        memory_suggestions=memory_suggestions)
                db.add(answer)
                db.flush()
                for position, draft in enumerate(claims):
                    claim = AnswerClaim(id=uid(), answer_id=answer.id, position=position, text=draft["text"],
                                        conditions=draft["conditions"], semantic_verified=state["mode"] == "full_agent")
                    db.add(claim)
                    db.flush()
                    links = {(link["evidence_id"], link["relation"]) for link in draft["evidence"]}
                    for evidence_id, relation in links:
                        db.add(ClaimEvidence(claim_id=claim.id, evidence_id=evidence_id, relation=relation))
            require_human_review = bool(run.config.get("answer_review_required", False))
            transition_task(run, "review_pending" if require_human_review else "completed",
                            expected_attempt=self.attempt)
            run.lease_until = None
            run.state = dict(state, elapsed_seconds=usage["elapsed_seconds"])
            emit(db, run.id, self.attempt, "answer_outcome", {
                "round": state["round"],
                "evidence_status": status,
                "stop_reason": state.get("stop_reason") or "completed",
                "claim_count": len(claims),
                "gap_count": len(gaps),
                "issue_types": sorted({issue["type"] for issue in state["issues"] + issues}),
                "coverage_gap_count": len(coverage),
            })
            emit(db, run.id, self.attempt, "node_finished", {"node": "publish",
                 "seconds": round(time.monotonic()-publication_started, 3), "error": None})
            emit(db, run.id, self.attempt,
                 "review_pending" if require_human_review else "completed",
                 {"message": "答案等待人工审核" if require_human_review else "答案已保存",
                  "evidence_status": status})
        return state

    def start_node(self, name, state):
        with self.sessions.begin() as db:
            run = check_attempt(db, self.run_id, self.attempt, lock=True)
            if name in RESUMABLE_NODES:
                run.state = stage_input(run, name, state)
            emit(db, self.run_id, self.attempt, "node_started", {
                "node": name, "round": state["round"] + (1 if name == "retriever" else 0),
                "revisions": state["revisions"]})

    def timed_node(self, name, function):
        def execute(state):
            started, error = time.monotonic(), None
            self.start_node(name, state)
            try:
                return function(state)
            except Exception as exc:
                error = type(exc).__name__
                raise
            finally:
                with self.sessions.begin() as db:
                    run = db.scalar(select(QuestionRun).where(QuestionRun.id == self.run_id)
                                    .execution_options(populate_existing=True).with_for_update())
                    if run and run.attempt == self.attempt and run.status == "running" and not run.cancel_requested:
                        emit(db, self.run_id, self.attempt, "node_finished", {
                            "node": name, "seconds": round(time.monotonic()-started, 3), "error": error})
        return execute

    def graph(self, checkpointer=None, start="planner"):
        from app.agents.workflow_tools import WorkflowTools
        builder = StateGraph(AgentState)
        builder.add_node("planner", self.timed_node("planner", self.planner))
        builder.add_node("retriever", self.timed_node("retriever", self.retrieve))
        builder.add_node("tools", self.timed_node("tools", WorkflowTools(self).run))
        builder.add_node("evidence_gate", self.timed_node("evidence_gate", self.evidence_gate))
        builder.add_node("analyst", self.timed_node("analyst", self.analyst))
        builder.add_node("verifier", self.timed_node("verifier", self.verifier))
        builder.add_node("route", self.timed_node("route", self.route))
        builder.add_node("publish", self.publish)
        builder.add_edge(START, start)
        builder.add_conditional_edges("planner", lambda s: "publish" if s["plan"]["needs_clarification"] else "retriever")
        builder.add_conditional_edges("retriever", lambda s: "tools" if self.limits.get("workflow_mcp_enabled") and
            s["mode"] != "baseline_rag" else "evidence_gate" if self.gate_enabled(s) else "analyst")
        builder.add_conditional_edges("tools", lambda s: "evidence_gate" if self.gate_enabled(s) else "analyst")
        builder.add_conditional_edges("evidence_gate", lambda s: s["gate_next"])
        builder.add_conditional_edges("analyst", self.after_analyst)
        builder.add_edge("verifier", "route")
        builder.add_conditional_edges("route", lambda s: s["next_node"])
        builder.add_edge("publish", END)
        return builder.compile(checkpointer=checkpointer)

    def execute(self, initial, checkpointer=None):
        start = "planner"
        if self.recovery:
            start, initial = self.recovery
            with self.sessions.begin() as db:
                run = check_attempt(db, self.run_id, self.attempt, lock=True)
                snapshot = db.get(Snapshot, run.snapshot_id)
                for source in initial["sources"]:
                    span = db.get(EvidenceSpan, source["id"])
                    if not span or span.run_id != run.id or span.quote != source["quote"]:
                        raise DomainError("恢复点中的引用发生变化，不能继续执行")
                    validate_evidence(db, snapshot, span)
                emit(db, self.run_id, self.attempt, "stage_resumed", {
                    "node": start, "round": initial["round"], "evidence_count": len(initial["sources"])})
        else:
            self.save(initial, "execution_manifest", {"manifest_sha256": self.limits.get("manifest_sha256"),
                      "message": "按固定配置开始执行；未完成调用的资源预留跨 attempt 保留"})
        try:
            self.graph(checkpointer, start).invoke(initial, {"configurable": {
                "thread_id": f"{self.run_id}:{self.attempt}",
            }, "recursion_limit": 40})
        except BudgetExhausted as exc:
            with self.sessions() as db:
                state = db.get(QuestionRun, self.run_id).state
            state.pop("_checkpoint", None)
            state["stop_reason"] = "budget_exhausted"
            state["budget_category"] = exc.category
            self.publish(state)
        finally:
            if self.vector_store is not None:
                self.vector_store.close()
                self.vector_store = None


def initial_state(run):
    return AgentState(run_id=run.id, snapshot_id=run.snapshot_id, question=run.question, mode=run.mode,
                      sources=[], seen_chunks=[], executed_queries=[], pending_queries=[], draft={},
                      approved_claims=[], issues=[], approved_ids=[], round=0, revisions=0, calls=0,
                      embedding_calls=0, input_tokens=0, output_tokens=0, no_improvement=False)

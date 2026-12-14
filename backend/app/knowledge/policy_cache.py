"""Closed-vocabulary semantic cache. Redis holds opaque answer pointers only."""
import logging
import re
from datetime import timedelta

import redis
from sqlalchemy import inspect, select

from app.agents.governance import digest
from app.agents.policy_constraints import CITY, ROLE, TOPIC
from app.core.errors import DomainError
from app.core.models import (
    AcceptedAnswerExperience,
    AnswerRevision,
    PolicyOutbox,
    QuestionRun,
    Snapshot,
    now,
)
from app.integrations.provider_quota import client_for
from app.knowledge.publications import today

INTENT = re.compile(
    rf"(?P<role>{ROLE})?(?:的)?(?P<topic>{TOPIC})(?:费用|费)?(?:的)?"
    r"(?:上限(?:是|为)?多少元?|最高(?:可以|能|可)?(?:报销|报)?多少元?|最多(?:可以|能|可)?(?:报销|报)?多少元?)[？?]?"
)
log = logging.getLogger(__name__)


def intent(question):
    m = INTENT.fullmatch(re.sub(r"\s+", "", question))
    if m:
        return m["topic"], m["role"] or ""
    return None


def bucket(settings, cid, paper_id):
    return settings.provider_quota_namespace+":approved:"+digest([cid, paper_id])


def queue_invalidation(db, paper, event_id):
    if inspect(db.connection()).has_table("policy_outbox"):
        db.add(PolicyOutbox(corpus_id=paper.corpus_id, paper_id=paper.id, event_id=event_id))


def drain(sessions, settings):
    if not settings.policy_cache_enabled:
        return
    try:
        with sessions.begin() as db:
            if not inspect(db.connection()).has_table("policy_outbox"):
                return
            items = list(db.scalars(select(PolicyOutbox).where(PolicyOutbox.status == "queued",
                PolicyOutbox.retry_at <= now()).order_by(PolicyOutbox.created_at).limit(16)
                .with_for_update(skip_locked=True)))
            if not items:
                return
            try:
                client = client_for(settings.provider_quota_redis_url)
                with client.pipeline(transaction=False) as pipe:
                    for item in items:
                        pipe.delete(bucket(settings, item.corpus_id, item.paper_id))
                    pipe.execute()
            except (redis.RedisError, ValueError):
                for item in items:
                    item.attempts += 1
                    item.retry_at = now() + timedelta(seconds=min(300, 2**min(item.attempts, 9)))
                return
            for item in items:
                item.status = "sent"
    except Exception as exc:
        log.warning("缓存失效任务稍后重试 %s", type(exc).__name__)


def lookup(db, settings, cid, owner, question, docs, local, ci):
    from app.jobs.services import published_answer_data

    semantic = intent(question)
    if (not settings.policy_cache_enabled or not semantic or local["status"] != "supported" or
            local.get("inferred") or ci["truncated"] or ci["unparsed"] or ci["witnesses"]):
        return None
    topic, role = semantic
    matching = [r for r in ci["rules"] if r["topic"] == topic]
    if (not matching or any(r["city"] or r["bound"] != "max" or r["period"] != "未指定" or
                            r["measure"] != "费用" for r in matching)):
        return None
    evidence = local["evidence"]
    if len(evidence) != 1 or evidence[0]["block_id"] not in {r["block_id"] for r in matching}:
        return None
    relevant = [d for d in docs if any(topic in b["text"] for b in d["blocks"])]
    # Unknown modifiers and extra scope make reuse unsafe even for equal numbers.
    if any(re.search(CITY+"|例外|除外|不适用|另行|作废|废止|特殊", b["text"])
           for d in docs for b in d["blocks"]):
        return None
    scope = {(d["id"], d["parse"]) for d in relevant}
    key = bucket(settings, cid, evidence[0]["paper_id"])
    field = digest(["v1", owner, topic, role, today(), sorted(scope), matching])
    try:
        cache = client_for(settings.provider_quota_redis_url)
        pointer = cache.hget(key, field)
    except (redis.RedisError, ValueError):
        return None
    query = (select(QuestionRun, AnswerRevision, Snapshot).select_from(AcceptedAnswerExperience)
             .join(QuestionRun, QuestionRun.id == AcceptedAnswerExperience.run_id)
             .join(AnswerRevision, AnswerRevision.id == AcceptedAnswerExperience.answer_id)
             .join(Snapshot, Snapshot.id == QuestionRun.snapshot_id)
             .where(AcceptedAnswerExperience.corpus_id == cid, Snapshot.corpus_id == cid,
                    QuestionRun.owner_id == owner, QuestionRun.status == "completed", QuestionRun.parent_run_id.is_(None),
                    QuestionRun.review_case_id.is_(None), AnswerRevision.run_id == QuestionRun.id,
                    AnswerRevision.evidence_status == "supported"))
    if pointer:
        query = query.where(AnswerRevision.id == pointer)
    for run, answer, snap in db.execute(query.order_by(QuestionRun.created_at.desc()).limit(40)):
        if (intent(run.question) != semantic or not run.config.get("answer_review_required")
                or run.config.get("memory_context") or run.config.get("personal_model_revision")
                or not scope.issubset({(m["paper_version_id"], m["parse_revision_id"]) for m in snap.manifest})):
            continue
        try:
            data = published_answer_data(db, answer, owner)
        except DomainError:
            continue
        if (len(data["claims"]) != 1 or len(data["evidence"]) != 1 or data["gaps"] or
                data["evidence"][0].get("block_id") != evidence[0]["block_id"] or
                evidence[0]["quote"] not in data["evidence"][0]["quote"] or
                data["claims"][0]["text"].strip("。；; ") != evidence[0]["quote"].strip("。；; ")):
            continue
        if not pointer:
            try:
                with cache.pipeline() as pipe:
                    pipe.hset(key, field, answer.id)
                    pipe.expire(key, settings.policy_cache_ttl)
                    pipe.execute()
            except redis.RedisError:
                return None
        return dict(answer_id=answer.id, text=data["claims"][0]["text"], source=evidence[0],
                    hit=bool(pointer), question=run.question)
    return None

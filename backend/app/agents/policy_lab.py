"""Offline, extractive policy review. Candidates are always grounded in a single source block."""
from collections import defaultdict
from decimal import Decimal

from app.agents.governance import digest
from app.agents.policy_change import CLAUSE, EXPENSES, ROLE, duration_rule, rules, topics

ROLES = ("实习生", "正式员工", "试用期员工", "外包人员")


def extract(documents):
    rows = []
    for doc in documents:
        for block in doc["blocks"]:
            for match in CLAUSE.finditer(block["text"]):
                text = match.group().strip()
                parsed = rules(text)
                rule = parsed[0] if parsed else duration_rule(text)
                if not rule:
                    continue
                offset = match.start() + len(match.group()) - len(match.group().lstrip())
                rows.append(dict(**rule, paper_id=doc["paper_id"], title=doc["title"], version_id=doc["id"],
                                 block_id=block["id"], clause_id=digest([doc["id"], block["id"], offset, text]),
                                 page=block["page"], section=block["section"],
                                 quote=text, start=offset, end=offset + len(text)))
    return rows


def value_key(row):
    value = row["value"].replace(" ", "")
    if value.endswith("元"):
        return Decimal(value.removesuffix("元").removesuffix("万")) * (10000 if value.endswith("万元") else 1)
    return value


def decisive(rows, day):
    """A specific condition overrides a default. Equally specific competing sources stay visible."""
    valid = [r for r in rows if not r["effective_from"] or r["effective_from"] <= day]
    # A later start only supersedes earlier clauses in the SAME document.
    by_doc = defaultdict(list)
    for row in valid:
        by_doc[row["paper_id"]].append(row)
    chosen = []
    for group in by_doc.values():
        latest = max(r["effective_from"] or "" for r in group)
        chosen.extend(r for r in group if (r["effective_from"] or "") == latest)
    return chosen


def query(rows, question, day):
    wanted = topics(question).intersection(EXPENSES)
    subjects = set(ROLE.findall(question))
    selected = [r for r in rows if r["topic"] in wanted or
                (r["topic"] not in EXPENSES and r["topic"] in question)]
    defaults = [r for r in selected if not r["subject"]]
    specific = [r for r in selected if r["subject"] and r["subject"] in subjects]
    if len(subjects) > 1 or len({r["topic"] for r in selected}) > 1:
        return dict(status="clarify", message="请分别指定一个对象和一项规定", evidence=[])
    if not subjects and any(r["subject"] for r in decisive(selected, day)):
        return dict(status="clarify", message="存在不同身份的标准，请指定人员身份", evidence=[])
    sources = decisive(specific, day) or decisive(defaults, day)
    if not sources:
        return dict(status="missing", message="在指定范围内未找到可直接核验的条款", evidence=[])
    if len({value_key(r) for r in sources}) > 1:
        return dict(status="conflict", message="同一条件下存在不同标准，请人工裁决", evidence=sources)
    assumption = bool(subjects and not sources[0]["subject"])
    return dict(status="supported", message=sources[0]["value"] + ("（通用标准，需确认身份适用）" if assumption else ""),
                value=sources[0]["value"], inferred=assumption, evidence=sources)


def investigate(rows, day):
    """Collect evidence, find counterexamples, check dates, then adjudicate or escalate."""
    groups = defaultdict(list)
    for row in rows:
        groups[row["topic"], row["subject"]].append(row)
    findings, probes = [], []
    for (topic, subject), evidence in groups.items():
        relevant = decisive(evidence, day)
        if not relevant:
            continue
        issue = len({value_key(row) for row in relevant}) > 1
        label = f"{subject or '通用'} · {topic}"
        question = f"{topic}是多少天？" if topic.endswith("借用期") else f"{topic}保留多久？"
        if topic in EXPENSES:
            question = f"{subject or ''}的{topic}上限是多少元？"
        answer = query(rows, question, day)
        probes.append(dict(question=question, status=answer["status"], answer=answer["message"]))
        if len(evidence) > 1:
            findings.append(dict(id=digest(evidence), label=label, kind="conflict" if issue else "resolved",
                                 evidence=evidence, eligible=[r["clause_id"] for r in relevant],
                                 steps=[f"取证 · 找到 {len(evidence)} 条同条件原文",
                                        f"反证 · 共 {len({value_key(r) for r in evidence})} 种取值",
                                        f"时效 · 截至 {day} 有 {len(relevant)} 条适用",
                                        "裁决 · 同条件冲突，转人工" if issue else "裁决 · 适用原文的数值一致"]))
    for topic in EXPENSES:
        specific = {r["subject"] for r in rows if r["topic"] == topic and
                    (not r["effective_from"] or r["effective_from"] <= day)}
        if not specific or None in specific or "员工" in specific:
            continue
        for role in ROLES:
            if role not in specific:
                question = f"{role}的{topic}上限是多少元？"
                findings.append(dict(id=digest(question), label=question, kind="gap", evidence=[], eligible=[],
                                     steps=["在当前条款中没有找到该身份或通用标准，请确认是否需要补充。"]))
                probes.append(dict(question=question, status="missing", answer="待确认是否覆盖"))
    return dict(findings=findings, probes=probes, rules=len(rows), day=day)

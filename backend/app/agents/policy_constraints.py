"""Finite, auditable subset of Chinese expense rules. Never execute model-supplied code."""
import re
from datetime import date
from decimal import Decimal
from itertools import product

from app.agents.governance import digest
from app.agents.policy_change import ARTICLE, CLAUSE, EXPENSES
from app.agents.policy_lab import ROLES
from app.agents.structured_facts import align

CITIES = ("北京", "上海", "广州", "深圳", "杭州", "南京", "成都", "武汉")
ROLE = "|".join(ROLES)
CITY = "|".join(CITIES)
TOPIC = "|".join(EXPENSES)
BOUND = re.compile(
    rf"(?:自(?P<y>\d{{4}})年(?P<m>\d{{1,2}})月(?P<d>\d{{1,2}})日起[，,]?)?"
    rf"(?:在?(?P<city>{CITY})市?(?:出差的?)?)?"
    rf"(?P<role>{ROLE}|所有员工|员工|人员)?(?:在(?P<place>{CITY})市?)?(?:出差)?的?"
    rf"(?P<topic>{TOPIC})(?:费用|费|补贴)?(?:每日|每天)?"
    r"(?P<op>上限|最高|不得超过|不超过|下限|最低|不得低于|不少于)(?:为|是)?"
    r"(?P<amount>\d{1,9}(?:\.\d{1,2})?)(?P<unit>万元|元)"
)
LIMIT = re.compile("上限|最高|不得超过|不超过|下限|最低|不得低于|不少于|限额|至多|至少")
LOWER = {"下限", "最低", "不得低于", "不少于"}
MAX_RULES = 128
MAX_PAIRS = 512


def parse(text):
    clean = ARTICLE.sub("", re.sub(r"\s+", "", text))
    match = BOUND.fullmatch(clean)
    if not match or match["city"] and match["place"]:
        return None
    try:
        start = date(*[int(match[x]) for x in ("y", "m", "d")]).isoformat() if match["y"] else ""
    except ValueError:
        return None
    return dict(topic=match["topic"], role=match["role"] if match["role"] in ROLES else "",
                city=match["city"] or match["place"] or "", effective=start,
                measure="补贴" if "补贴" in clean else "费用",
                period="日" if "每日" in clean or "每天" in clean else "未指定",
                bound="min" if match["op"] in LOWER else "max",
                cents=int(Decimal(match["amount"])*(1000000 if match["unit"] == "万元" else 100)))


def extract_bounds(docs, day):
    rows, unparsed = [], []
    for doc in docs:
        for block in doc["blocks"]:
            text = block["text"]
            for clause in CLAUSE.finditer(text):
                quote = clause.group().strip()
                if not LIMIT.search(quote) or not any(t in quote for t in EXPENSES):
                    continue
                if len(rows)+len(unparsed) >= MAX_RULES:
                    return rows, unparsed, True
                offset = clause.start()+len(clause.group())-len(clause.group().lstrip())
                source = dict(title=doc["title"], version_id=doc["id"], block_id=block["id"], page=block["page"],
                              start=offset, end=offset+len(quote), quote=quote[:300])
                rule = parse(quote) if len(quote) <= 300 else None
                if not rule:
                    unparsed.append(source)
                elif rule["effective"] <= day:
                    # Align inside a single clause so repeated lines retain their original offsets.
                    if not align(clause.group(), quote, "policy_bound") or text[offset:source["end"]] != quote:
                        unparsed.append(source)
                    else:
                        rows.append(dict(**rule, **source))
    return rows, unparsed, False


def conflicts(rows):
    import z3

    found, checked = [], 0
    lows = [r for r in rows if r["bound"] == "min"]
    highs = [r for r in rows if r["bound"] == "max"]
    if not lows or not highs:
        return [], False
    ctx = z3.Context()
    solver = z3.Solver(ctx=ctx)
    solver.set(timeout=100)
    role, city, lower, upper = z3.Ints("role city lower upper", ctx=ctx)
    solver.add(role >= 0, role <= len(ROLES), city >= 0, city <= len(CITIES), lower > upper)
    for low, high in product(lows, highs):
        if low["topic"] != high["topic"]:
            continue
        if checked >= MAX_PAIRS or len(found) >= 32:
            return found, True
        checked += 1
        solver.push()
        solver.add(lower == low["cents"], upper == high["cents"])
        for item in (low, high):
            if item["role"]:
                solver.add(role == ROLES.index(item["role"])+1)
            if item["city"]:
                solver.add(city == CITIES.index(item["city"])+1)
        status = solver.check()
        if status == z3.unknown:
            return found, True
        if status == z3.sat:
            witness = solver.model()
            same = low["measure"] == high["measure"] and low["period"] == high["period"]
            found.append(dict(id=digest([low, high]), topic=low["topic"], kind="conflict" if same else "verify",
                role=(("",)+ROLES)[witness[role].as_long()] if low["role"] or high["role"] else "任意身份",
                city=(("",)+CITIES)[witness[city].as_long()] if low["city"] or high["city"] else "任意地区",
                low=low, high=high, reason="同一条件下最低值超过最高值" if same else "补贴、费用或周期口径不同，需确认是否可比"))
        solver.pop()
    return found, False


def check(docs, day, report):
    rows, skipped, truncated = extract_bounds(docs, day)
    witnesses, partial = conflicts(rows)
    blocked = any(w["kind"] == "conflict" for w in witnesses)
    pending = (witnesses or skipped or not rows or any(f["kind"] != "resolved" for f in report["findings"])
               or report["stale_quotes"] or any(c["status"] != "same" for c in report.get("changes", [])))
    return dict(engine="z3-v1", rules=rows, unparsed=skipped, witnesses=witnesses, truncated=truncated or partial,
                status="blocked" if blocked else "review" if pending or truncated or partial else "pass",
                scope="费用上下限、身份、地区和生效日。未识别的条件及例外须人工核实。")


def fact_warnings(facts, sources):
    """Feed only complete, exact, undated clauses back to the analyst as review hints."""
    quotes = {s["id"]: s["quote"] for s in sources}
    rows = []
    for fact in facts:
        quote = fact["quote"].strip("。；; \n")
        source = quotes[fact["evidence_id"]]
        if not any(m.group().strip() == quote for m in CLAUSE.finditer(source)):
            continue
        rule = parse(quote)
        if rule and not rule["effective"]:
            rows.append(dict(**rule, evidence_id=fact["evidence_id"]))
    witnesses, _ = conflicts(rows)
    return [dict(role=w["role"], city=w["city"], topic=w["topic"], reason=w["reason"],
                 evidence_ids=[w["low"]["evidence_id"], w["high"]["evidence_id"]]) for w in witnesses[:4]]

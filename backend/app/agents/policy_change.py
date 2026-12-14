"""Conservative policy candidates. A rule comparison never publishes an answer."""
import re
from datetime import date

AMOUNT = re.compile(r"\d+(?:\.\d+)?\s*(?:元|天|日|小时|个月|%|万元)")
TIME = re.compile(r"\d{4}[-年/.]\d{1,2}(?:[-月/.]\d{1,2}日?)?|即日起|生效后")
ROLE = re.compile(r"实习生|正式员工|试用期员工|外包人员|员工")
EXPENSES = ("住宿", "交通", "餐饮", "快递", "打印", "市内通勤", "停车", "通信", "书籍", "会务")
ARTICLE = re.compile(r"^第[一二三四五六七八九十百\d]+条\s*")
PERIOD = re.compile(r"([\u4e00-\u9fffA-Za-z0-9]{2,45}?)(保留期限|保留期|保留|留存|保存|最长借用期)"
                    r"(?:为|是)?\s*(\d+)\s*(天|个月|年)")
TOPICS = (*EXPENSES, "差旅", "日志", "备份", "报销")
EXCEPTIONS = ("除外", "例外", "但", "仅限", "不适用", "另行", "不得", "不超过")
LIMIT = ("上限", "最高", "不超过")
CLAUSE = re.compile(r"[^。；;\n]+")
START = re.compile(r"(?:自|从)?(\d{4})[-年/.](\d{1,2})[-月/.](\d{1,2})日?(?:起|开始|生效)")


def facts(text):
    return {"subjects": list(dict.fromkeys(ROLE.findall(text))), "times": TIME.findall(text),
            "values": AMOUNT.findall(TIME.sub(" ", text)), "exceptions": [s for s in EXCEPTIONS if s in text]}


def topics(text):
    text = text.replace("餐费", "餐饮")
    specific = {name for name in EXPENSES if name in text}
    return specific or {name for name in TOPICS if name in text}


def clauses(texts):
    return [re.sub(r"\s+", "", m.group()) for text in texts for m in CLAUSE.finditer(text) if m.group().strip()]


def analyze_change(quotes, current, old=(), question=""):
    cited = clauses(quotes)
    if not cited:
        return "待核实"
    new = clauses(current)
    scope = set().union(*(topics(q) for q in cited))
    prior = set(clauses(old))
    relevant = [s for s in new if scope & topics(s)]
    if not all(any(q in s for s in new) for q in cited):
        if any(facts(s)["values"] for s in relevant):
            return "条款或数值变化"
        return "未定位原条款，需人工核对"
    roles = set(ROLE.findall(question))
    for s in relevant:
        if s in prior or any(s in q for q in cited):
            continue
        rule = _rule(s)
        if rule and other_role(rule, roles):
            continue
        if facts(s)["subjects"] or any(word in s for word in EXCEPTIONS):
            return "原文保留，可能新增例外"
        if rule:
            return "条款或数值变化"
    if any(scope & topics(s) and (not (rule := _rule(s)) or not other_role(rule, roles))
           for s in prior.difference(new)):
        return "相关条款已移除，需核对适用范围"
    if (question and prior and set(new) != prior and any(_simple_rule(q) for q in cited)
            and not unrelated_edit(question, cited, new, prior)):
        return "引文保留，变更的适用范围需核对"
    return "引文保留"


def _rule(text):
    """One explicit expense, at most one role, one monetary ceiling and an optional start."""
    scope = topics(text)
    if len(scope) != 1 or not scope.intersection(EXPENSES) or not any(w in text for w in LIMIT):
        return None
    fields = facts(text)
    values, roles = fields["values"], fields["subjects"]
    if (len(text) > 1000 or len(values) != 1 or not values[0].endswith("元") or len(roles) > 1
            or re.search(r"\d[,，]\d", text)
            or any(w in text for w in ("除", "不适用", "另行", "特殊", "取消", "不含", "仅限", "不得享受",
                                        "截至", "截止", "以下地区", "不享受", "作废", "废止"))):
        return None
    effective = None
    if fields["times"]:
        match = START.search(text)
        if len(fields["times"]) != 1 or not match:
            return None
        try:
            effective = date(*map(int, match.groups())).isoformat()
        except ValueError:
            return None
    # Only infer a general ceiling for a plain, unqualified expense clause.
    # A city name, an unfamiliar job title or a second qualifier is not a default.
    body = ARTICLE.sub("", text.strip()).replace("餐费", "餐饮")
    body = START.sub("", body).strip(" ，,：:")
    if roles:
        body = body.removeprefix(roles[0]).lstrip(" 的")
    if not body.startswith(tuple(scope)):
        return None
    return dict(subject=roles[0] if roles else None, topic=next(iter(scope)), value=values[0],
                effective_from=effective)


def rules(text):
    return [rule for clause in CLAUSE.finditer(text) if (rule := _rule(clause.group()))]


def duration_rule(text):
    match = PERIOD.fullmatch(ARTICLE.sub("", text.strip()))
    if not match or TIME.search(text) or ROLE.search(text) or any(s in text for s in EXCEPTIONS):
        return None
    name, kind, amount, unit = match.groups()
    if kind == "最长借用期":
        name += kind
    return dict(topic=name, subject=None, value=amount + unit, effective_from=None)


def other_role(rule, roles):
    """Only distinct, specific identities can exclude each other."""
    return (len(roles) == 1 and "员工" not in roles and rule["subject"] not in (None, "员工")
            and rule["subject"] not in roles)


def _simple_rule(text):
    """Folding requires a fully recognized sentence, not just an amount in context."""
    rule = _rule(text)
    if not rule:
        return duration_rule(text)
    prefix = (rule["subject"] + "的?" if rule["subject"] else "") + rule["topic"]
    body = ARTICLE.sub("", text).replace("餐费", "餐饮")
    if re.fullmatch(prefix + r"(?:费用|费)?(?:上限|最高|不超过)(?:为|是)?\d+(?:\.\d+)?万?元", body):
        return rule
    return None


def unrelated_edit(question, quotes, current, old):
    """Fold only proven unrelated rule edits. Unknown scope stays in the review queue."""
    cited = clauses(quotes)
    if len(cited) != 1 or not (base := _simple_rule(cited[0])):
        return False
    topic = base["topic"]
    roles = set(ROLE.findall(question))
    if (topic not in question.replace("餐费", "餐饮") or len(roles) > 1 or other_role(base, roles)
            or topics(question).intersection(EXPENSES) - {topic}):
        return False
    prior, new = set(clauses(old)), set(clauses(current))
    delta = prior ^ new
    if not delta or cited[0] not in prior or cited[0] not in new:
        return False
    for text in delta:
        if (not ROLE.search(text) and not any(word in text for word in EXCEPTIONS)
                and re.fullmatch(r"[\u4e00-\u9fff]{2,20}(?:管理办法|制度|细则)[（(](?:排版|格式)修订[）)]", text)):
            continue
        rule = _simple_rule(text)
        if not rule or any(word in text for word in ("所有", "全部", "各类", "其余", "统一", "其他")):
            return False
        if other_role(rule, roles):
            continue
        if (topic in rule["topic"] or rule["topic"] in topic or rule["topic"] in question
                or topic in text.replace("餐费", "餐饮")):
            return False
    return True


def supplement_matches(question, cited, candidates):
    """Match an explicit exception to a cited general rule, never just the document title."""
    roles = set(ROLE.findall(question))
    scope = topics(question).intersection(EXPENSES)
    return any(alt["subject"] not in (None, "员工", "正式员工")
               and (not roles or alt["subject"] in roles)
               and (not scope or alt["topic"] in scope)
               and base["topic"] == alt["topic"] and base["subject"] is None
               and base["value"].replace(" ", "") != alt["value"].replace(" ", "")
               for base in cited for alt in candidates)


def boundary_questions(blocks, scope=None, subject=None):
    """A pair changes one identity only. Ambiguous conditions require human review."""
    candidates = []
    for block in blocks:
        for clause in CLAUSE.finditer(block.text):
            text = clause.group()
            if scope and not topics(text).intersection(scope):
                continue
            rule = _rule(text)
            if rule:
                candidates.append(dict(**rule, block_id=block.id, quote=text, char_start=clause.start(),
                                       char_end=clause.end(), section=block.section))
            elif topics(text).intersection(EXPENSES) and any(w in text for w in LIMIT):
                return []
    # A topic needs its own baseline. An unrelated ceiling cannot supply one
    # and must not suppress a valid pair elsewhere in the same block.
    eligible = {r["topic"] for r in candidates if r["subject"] in (None, "正式员工")}
    eligible &= {r["topic"] for r in candidates if r["subject"] not in (None, "正式员工", "员工")}
    if len(eligible) != 1:
        return []
    candidates = [r for r in candidates if r["topic"] in eligible]
    special = [r for r in candidates if r["subject"] not in (None, "员工", "正式员工")
               and (not subject or r["subject"] == subject)]
    base = [r for r in candidates if r["subject"] in (None, "正式员工")]
    if len(special) != 1 or len(base) != 1:
        return []
    dates = {r["effective_from"] for r in (special[0], base[0]) if r["effective_from"]}
    if len(dates) > 1:
        return []
    prefix = f"在{next(iter(dates))}，" if dates else ""
    pair = []
    for rule in (special[0], base[0]):
        role = rule["subject"] or "正式员工"
        topic = rule["topic"]
        expense = topic if topic.endswith("费") else topic + "费用"
        pair.append({**rule, "subject": role, "inferred": not rule["subject"],
                     "question": f"{prefix}{role}的{expense}上限是多少元？"})
    return pair


def counterfactual(pair):
    """A rule-level what-if, separate from results of the two approved runs."""
    if len(pair) != 2:
        return None
    exception, baseline = pair
    observed = None
    if all(q.get("result", {}).get("status") == "completed" for q in pair):
        def supported(item):
            result = item["result"]
            amounts = {v.replace(" ", "") for c in result["claims"] for v in facts(c)["values"]}
            roles = {s for c in result["claims"] for s in facts(c)["subjects"]}
            scope = topics(" ".join(result["claims"])).intersection(EXPENSES)
            return (amounts == {item["value"].replace(" ", "")}
                    and result.get("condition_supported") and roles <= {item["subject"]}
                    and scope == {item["topic"]}
                    and result["conclusion"] != "依据不足")
        observed = ("两题结果与条款对照一致" if all(supported(q) for q in pair)
                    else "结果或引文未能验证对照，请人工核对")
    return {"topic": exception["topic"], "subject": exception["subject"], "exception": exception["value"],
            "effective_from": exception["effective_from"] or baseline["effective_from"],
            "without_exception": baseline["value"] if baseline["inferred"] else None,
            "baseline": baseline["value"], "observed": observed}

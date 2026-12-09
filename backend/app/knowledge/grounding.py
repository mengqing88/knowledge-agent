"""Conservative numeric and coverage guards, independent of the Verifier model.

This checks literal bindings and arithmetic, not the truth of a source or arbitrary
natural-language entailment. Ambiguous tables, unsupported units and formulas are
withheld for revision instead of silently receiving a numeric pass.
"""
import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from difflib import SequenceMatcher
from typing import NamedTuple

NUMBER = re.compile(r"(?<![A-Za-z0-9_.])-?\d+(?:\.\d+)?")
CHINESE_NUMERAL = r"[负零〇一二三四五六七八九十百千万亿两]+"
CHINESE_DECIMAL = rf"{CHINESE_NUMERAL}点[零〇一二三四五六七八九]+"
CHINESE_NUMBER = re.compile(rf"{CHINESE_DECIMAL}|{CHINESE_NUMERAL}")
LOCATOR_NUMBER = rf"(?:\d+(?:[.-]\d+)*|{CHINESE_NUMERAL})"
CITATION_ONLY_CONDITION = re.compile(
    rf"(?:参见|见于|见|出自|载于)\s*(?:《[^《》\n]+》\s*)?"
    rf"第\s*{LOCATOR_NUMBER}\s*(?:章|节|条|款|卷|页|篇|册|单元|小节|回)"
    r"\s*(?:《[^《》\n]+》)?\s*[。.]?"
)
LOCATORS = (
    re.compile(rf"第\s*(?P<number>{LOCATOR_NUMBER})\s*(?:章|节|条|款|卷|页|篇|册|单元|小节)"
               r"(?=$|[\s中内载规定见，。；：、）”」》]|(?:的)?(?:规定|内容|要求|标题))"),
    re.compile(rf"(?:《[^《》\n]+》\s*(?:[“‘「'\"][^”’」'\"\n]+[”’」'\"]\s*)?|"
               rf"(?:回目|参见|见于|出自|载于)\s*[为：:]?\s*)第?\s*(?P<number>{LOCATOR_NUMBER})\s*回(?!合)"),
    re.compile(r"(?:参见|见|如|根据|^)\s*[表图]\s*(?P<number>\d+(?:[.-]\d+)*)"
               r"(?=$|[\s中所，。；：、）])"),
    re.compile(r"(?<![\w])(?:chapter|section|article|clause|table|figure|page|appendix)"
               r"\s+(?P<number>\d+(?:[.-]\d+)*)(?!\d|[.-]\d)", re.I),
)
CLAUSE = re.compile(r"\band\b|\bbut\b|\bwhereas\b|\bwhile\b|[;；。\n]|\.(?!\d)", re.I)
COUNT_CLASSIFIERS = (
    "个", "只", "艘", "台", "份", "张", "件", "名", "人", "条", "本", "册", "套", "枚", "辆", "支", "枝",
)
UNITS = {
    "number": ("number", Decimal(1), ("number", "score", "分")),
    "%": ("ratio", Decimal(".01"), ("%", "％", "percent", "百分比")),
    "pp": ("ratio_delta", Decimal(".01"), ("percentage points", "percentage point", "pp", "个百分点")),
    "ms": ("time", Decimal(".001"), ("milliseconds", "millisecond", "ms", "毫秒")),
    "s": ("time", Decimal(1), ("seconds", "second", "sec", "s", "秒")),
    "us": ("time", Decimal(".000001"), ("microseconds", "us", "μs", "微秒")),
    "B": ("memory", Decimal(1), ("bytes", "byte", "B", "字节")),
    "MB": ("memory", Decimal(1000000), ("MB",)),
    "GB": ("memory", Decimal(1000000000), ("GB",)),
    "MiB": ("memory", Decimal(1048576), ("MiB",)),
    "GiB": ("memory", Decimal(1073741824), ("GiB",)),
    "斤": ("jin", Decimal(1), ("斤",)),
    "日": ("days", Decimal(1), ("日", "天")),
    "count": ("number", Decimal(1), ("count", "次", "回", "回合", "番", "合")),
    **{unit: (unit, Decimal(1), (unit,)) for unit in COUNT_CLASSIFIERS},
}
COUNT_UNITS = frozenset((*COUNT_CLASSIFIERS, "count"))
CHINESE_QUANTITY_UNITS = COUNT_UNITS | {"斤", "日"}
UNIT_ALIASES = sorted(
    ((alias.casefold(), key) for key, (_, _, aliases) in UNITS.items() if key != "number" for alias in aliases),
    key=lambda pair: -len(pair[0]),
)
COUNT_INFIX = re.compile(r"[余餘多来]\s*")
COUNT_PREFIX = re.compile(
    r"(?:大约|约莫|大概|约有|约为|将近|接近|不到|不满|不足|不超过|不低于|不迟于|"
    r"不得少于|不得多于|不得超过|不少于|不多于|超过|高于|低于|少于|多于|"
    r"至少|至多|最多|最少|逾|(?<![最附靠就临邻])近|(?<![合公预签契邀续毁违订履解省简相租条])约)\s*$"
)
COUNT_SUFFIX = re.compile(
    r"\s*(?:(?:左右|上下)(?!各|两[边侧])|以上(?!传)|以下|以内|以外|有余|"
    r"[\u3400-\u9fff]{1,8}?(?:左右|上下|以上|以下|以内|以外|有余)(?=$|[，。；、！？\s的]))"
)
DAY_BOUND_SUFFIX = re.compile(r"\s*(?:之内|之外|内(?!部|容)|外(?!部))")
RANGE_PREFIX = re.compile(rf"(?:\d|{CHINESE_NUMERAL})\s*(?:至|到|[-–—~～])\s*$")
NAMED_PHRASE = re.compile(
    r"""(?:称[为作做]|俗称|又称|简称|名为|叫作)\s*["'“‘「『《]?"""
    r"""(?P<quote>[^"'“”‘’「」『』《》，,。！？!?；;（）()\n]{1,120})"""
)
LATIN_UNIT = re.compile(r"\s*[A-Za-zµμ%％°]+(?:[²³]|\^\d+)?(?:/[A-Za-zµμ]+(?:[²³]|\^\d+)?)?")
SYMBOLIC_BOUND = re.compile(r"(?:[<>]=?|[≤≥≈~～])\s*$")
NONZERO_CHINESE_DIGIT = r"[一二三四五六七八九两]"
AMBIGUOUS_COUNT = re.compile(
    rf"(?:{NONZERO_CHINESE_DIGIT}{{2}}[十百千万亿]?|{CHINESE_NUMERAL}[百千万亿]{NONZERO_CHINESE_DIGIT})"
)
CHINESE_QUANTITY_ALIASES = "|".join(
    re.escape(alias) for alias, unit in UNIT_ALIASES if unit in CHINESE_QUANTITY_UNITS
)
UNSUPPORTED_NUMBER = re.compile(
    r"(?<![A-Za-z0-9_])\d+(?:\.\d+)?[eE][+-]?\d+|\d{1,3}(?:,\d{3})+(?:\.\d+)?|"
    rf"(?<![A-Za-z0-9_个])(?:{CHINESE_DECIMAL}|{CHINESE_NUMERAL})\s*"
    r"(?:个百分点|毫秒|秒|字节|分|GB|MB|ms)(?![率点之比])|"
    rf"{CHINESE_DECIMAL}\s*(?:{COUNT_INFIX.pattern})?(?:{CHINESE_QUANTITY_ALIASES})"
)
METRICS = (
    ("f1 score", "f1", "f1分数", "f1得分"),
    ("accuracy", "准确率", "正确率"),
    ("average inference latency", "inference latency", "average latency", "latency",
     "平均推理延迟", "推理延迟", "平均延迟", "延迟"),
    ("gpu memory", "memory", "显存", "内存"),
)


class Quantity(NamedTuple):
    value: Decimal
    unit: str
    match: re.Match[str]
    qualified_text: str


class VerbatimQuantity(NamedTuple):
    quote: str
    value: Decimal
    positions: frozenset[tuple[int, int]]


def normalized(value):
    return re.sub(r"\s+", "", value).casefold()


def contains(text, label):
    # Identifier boundaries keep M from matching measured/method and F1 from F10.
    return bool(re.search(r"(?<![A-Za-z0-9_])" + re.escape(label.strip()) +
                          r"(?![A-Za-z0-9_])", text, re.I))


def metric_present(text, metric):
    if normalized(metric) in {"重", "重量", "weight"}:
        return any(contains(text, label) for label in ("重量", "weight")) or bool(
            re.search(rf"重(?:达|为|是)?\s*(?=-?\d|{CHINESE_NUMERAL})", text)
        )
    aliases = next((group for group in METRICS if normalized(metric) in map(normalized, group)), (metric,))
    return any(contains(text, alias) for alias in aliases)


def condition_present(text, condition):
    if not condition.strip():
        return False
    condition = condition.strip()
    # Ignore spacing inside a condition but do not match part of an ASCII
    # identifier: "setting A" must not be supported by "setting AB".
    parts = re.split(r"\s+", condition)
    pattern = r"\s*".join(re.escape(part) for part in parts)
    if re.match(r"[A-Za-z0-9_]", condition):
        pattern = r"(?<![A-Za-z0-9_])(?<![A-Za-z0-9_][.-])" + pattern
    if re.search(r"[A-Za-z0-9_]$", condition):
        pattern += r"(?![A-Za-z0-9_]|[.-][A-Za-z0-9_])"
    if re.search(pattern, text, re.I):
        return True
    dataset = re.fullmatch(r"(?:dataset|数据集)\s*([A-Za-z0-9_-]+)", condition.strip(), re.I)
    return bool(dataset and normalized(dataset[1]) in dataset_labels(text))


def canonical_unit(label):
    return next((key for key, (_, _, aliases) in UNITS.items()
                 if label.casefold().strip() in (a.casefold() for a in aliases)), None)


def adjacent_unit(text, match):
    tail = text[match.end():]
    unit_start = len(text) - len(tail.lstrip())
    tail = tail.lstrip().casefold()
    infix = COUNT_INFIX.match(tail)
    if infix:
        unit_start += infix.end()
        tail = tail[infix.end():]
    for alias, unit in UNIT_ALIASES:
        if not tail.startswith(alias) or (infix and unit not in CHINESE_QUANTITY_UNITS):
            continue
        rest = tail[len(alias):]
        if alias[-1].isascii() and alias[-1].isalpha() and rest and rest[0].isascii() and rest[0].isalpha():
            continue
        if unit in CHINESE_QUANTITY_UNITS:
            prefix = COUNT_PREFIX.search(text, 0, match.start())
            suffix = COUNT_SUFFIX.match(rest)
            if unit == "日" and not suffix:
                suffix = DAY_BOUND_SUFFIX.match(rest)
            if prefix or infix or suffix or AMBIGUOUS_COUNT.fullmatch(match.group()):
                start = prefix.start() if prefix else match.start()
                end = unit_start + len(alias) + (suffix.end() if suffix else 0)
                return unit, text[start:end]
        return unit, ""
    return "number", ""


def chinese_integer(value):
    digits = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3,
              "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    small_units = {"十": 10, "百": 100, "千": 1000}
    large_units = {"万": 10000, "亿": 100000000}
    if value and all(char in digits for char in value):
        result = 0
        for char in value:
            result = result * 10 + digits[char]
        return result

    negative = value.startswith("负")
    if negative:
        value = value[1:]
    total = section = current = 0
    for char in value:
        if char in digits:
            current = digits[char]
        elif char in small_units:
            unit = small_units[char]
            if current == 0:
                current = 1
            section += current * unit
            current = 0
        elif char in large_units:
            section += current
            if char == "亿":
                total = (total + section) * large_units[char]
            else:
                total += max(section, 1) * large_units[char]
            section = current = 0
        else:
            raise ValueError("中文数词格式无法核对")
    result = total + section + current
    return -result if negative else result


def numeric_value(value):
    text = str(value).strip()
    if re.fullmatch(CHINESE_NUMERAL, text):
        return Decimal(chinese_integer(text))
    return Decimal(text)


def number_mentions(text):
    locator_spans = [match.span("number") for pattern in LOCATORS for match in pattern.finditer(text)]
    matches = sorted((*NUMBER.finditer(text), *CHINESE_NUMBER.finditer(text)), key=lambda match: match.start())
    return [match for match in matches if not any(start <= match.start() < end for start, end in locator_spans)]


def quantities(text):
    results = []
    for match in number_mentions(text):
        unit, qualified_text = adjacent_unit(text, match)
        numeral = match.group()
        if match.re is CHINESE_NUMBER:
            if unit not in CHINESE_QUANTITY_UNITS or "点" in numeral:
                continue
            # The noun 零件 is common next to real counts and must not be counted itself.
            if numeral == "零" and unit == "件" and text.startswith("件", match.end()):
                continue
        results.append(Quantity(numeric_value(numeral), unit, match, qualified_text))
    return results


def verbatim_positions(text, quote, number):
    positions = set()
    mentions = {item.span(): item for item in number_mentions(text)}
    for found in re.finditer(re.escape(quote), text):
        span = found.start() + number.start(), found.start() + number.end()
        item = mentions.get(span)
        if item is None or RANGE_PREFIX.search(text, 0, item.start() + item.group().startswith("-")):
            continue
        prefix = COUNT_PREFIX.search(text, 0, item.start()) or SYMBOLIC_BOUND.search(text, 0, item.start())
        tail = text[item.end():]
        latin_unit = LATIN_UNIT.match(tail)
        suffix = COUNT_SUFFIX.match(tail, latin_unit.end() if latin_unit else 0)
        _, qualified = adjacent_unit(text, item)
        if ((prefix and prefix.start() < found.start()) or
                (suffix and item.end() + suffix.end() > found.end()) or
                (latin_unit and item.end() + latin_unit.end() > found.end()) or
                (qualified and qualified not in quote)):
            continue
        positions.add(span)
    return frozenset(positions)


def check_verbatim_number(quote, text, source_quotes):
    mentions = number_mentions(quote)
    if len(mentions) != 1:
        raise ValueError("逐字数值摘录需要包含一个可定位的数词")
    number = mentions[0]
    word = number.group()
    if ("点" in word or word == "负" or AMBIGUOUS_COUNT.fullmatch(word) or
            not re.match(r"\s*[\u3400-\u9fffA-Za-zµμ%％°]", quote[number.end():])):
        raise ValueError("逐字数值摘录需要保留完整称法、单位或数量限定")
    positions = verbatim_positions(text, quote, number)
    if not positions or not any(verbatim_positions(source, quote, number) for source in source_quotes):
        raise ValueError("逐字数值须在论点和本论点的支持原文中保持一致，含单位、称法及限定")
    return VerbatimQuantity(quote, numeric_value(word), positions)


def shared_numeric_phrase(text, excerpt):
    """Find the single numeric phrase shared by the answer and a longer cited excerpt."""
    mentions = number_mentions(excerpt)
    phrases = {
        excerpt[block.b:block.b + block.size].strip()
        for block in SequenceMatcher(None, text, excerpt, autojunk=False).get_matching_blocks()
        if sum(block.b <= number.start() and number.end() <= block.b + block.size for number in mentions) == 1
    }
    return phrases.pop() if len(phrases) == 1 else None


def verbatim_number_checks(claim, supports):
    text = claim["text"]
    names = [match["quote"].strip() for match in NAMED_PHRASE.finditer(text)]
    records = [check_verbatim_number(name, text, supports.values()) for name in names if number_mentions(name)]
    verified_names = bool(records)
    for binding in claim.get("verbatim_numbers", []):
        source = supports.get(binding["evidence_id"])
        if source is None:
            raise ValueError("逐字数值只能绑定本论点的 supports 证据")
        excerpt = binding["quote"]
        if excerpt not in source:
            raise ValueError("逐字数值的引文须来自指定的支持证据")
        quote = excerpt if excerpt in text else shared_numeric_phrase(text, excerpt)
        if not quote and verified_names:
            # An extra excerpt describing the surrounding narrative provides
            # no value for the named answer already bound to a real citation.
            continue
        records.append(check_verbatim_number(quote or excerpt, text, (source,)))
    return records


def check_verbatim_report(check, claim, supports, records):
    """Recover a literal report when the typed parser cannot represent its original unit."""
    if check["operation"] != "reported" or not records:
        return False
    candidates = [record for record in records if record.quote in check["statement"] or
                  any(record.quote in fact["quote"] for fact in check["facts"])]
    if len({record.positions for record in candidates}) != 1:
        return False
    record = candidates[0]
    parsed = quantities(record.quote)
    if parsed and not parsed[0].qualified_text and parsed[0].unit != "number":
        return False
    if any(numeric_value(item["value"]) != record.value for item in (check, *check["facts"])):
        raise ValueError("逐字摘录与结构化数值的数词不一致")
    declared = " ".join([claim["text"], *claim.get("conditions", [])])
    number = number_mentions(record.quote)[0]
    for fact in check["facts"]:
        quote = supports.get(fact["evidence_id"], "")
        if (record.quote not in fact["quote"] or fact["quote"] not in quote or
                not verbatim_positions(quote, record.quote, number) or
                not all(condition_present(quote, condition) and condition_present(declared, condition)
                        for condition in fact["conditions"])):
            return False
    return True


def local_clause(text, match):
    start, end = 0, len(text)
    for boundary in CLAUSE.finditer(text):
        if boundary.group().casefold() == "and" and not NUMBER.search(text[start:boundary.start()]):
            continue
        if boundary.end() <= match.start():
            start = boundary.end()
        elif boundary.start() >= match.end():
            end = boundary.start()
            break
    return text[start:end]


def fact_value(fact, sources, support_ids):
    source = sources.get(fact["evidence_id"])
    if not source or fact["evidence_id"] not in support_ids:
        raise ValueError("数值只能绑定本论点的 supports 证据")
    quote, full = fact["quote"], source["quote"]
    if quote not in full:
        raise ValueError("数值定位不是证据的逐字摘录")
    unit = canonical_unit(fact["unit"])
    if unit is None:
        raise ValueError(f"数值单位「{fact['unit']}」尚不支持程序校验")
    value = numeric_value(fact["value"])
    quote_content = quote.strip().rstrip(".。;；\r\n")
    if not quote_content or not any(item.value == value for item in quantities(quote)):
        raise ValueError("数值摘录必须包含所绑定的原值")
    # Locate in the full supplied span, so trimming '%' off the small quote cannot
    # relabel a percentage as a unitless score. Every occurrence must be unambiguous.
    bindings = []
    for item in quantities(full):
        if item.value != value or item.unit != unit or item.qualified_text:
            continue
        clause = local_clause(full, item.match)
        if (quote_content not in clause or not contains(clause, fact["subject"]) or
                not metric_present(clause, fact["metric"])):
            continue
        if len(quantities(clause)) != 1:
            continue
        if not all(condition_present(clause, condition) or (
                re.fullmatch(r"(?:dataset|数据集)\s*[A-Za-z0-9_-]+", condition.strip(), re.I) and
                len(dataset_labels(full)) == 1 and condition_present(full, condition))
                for condition in fact["conditions"]):
            continue
        bindings.append((value * UNITS[unit][1], UNITS[unit][0]))
    if len(bindings) != 1:
        raise ValueError("原文中的对象、指标、数值或单位无法唯一配对；需提供更清晰的原文")
    return bindings[0]


def comparable(facts, sources):
    conditions = [{normalized(c) for c in f["conditions"]} for f in facts]
    if not conditions[0] or conditions[0] != conditions[1]:
        raise ValueError("比较必须逐项绑定相同且非空的实验条件")
    # Independently catch a common cross-dataset mistake even if the model omitted
    # dataset names from its structured conditions. Other settings remain semantic review.
    datasets = []
    for fact in facts:
        quote = sources[fact["evidence_id"]]["quote"]
        names = {normalized(m) for m in re.findall(r"(?:dataset|数据集)\s*([A-Za-z0-9_-]+)", quote, re.I)}
        datasets.append(names)
    if datasets[0] != datasets[1] or any(len(names) > 1 for names in datasets):
        raise ValueError("原文的数据集条件不同或不明确，不能直接比较")
    first_metric = next((i for i, group in enumerate(METRICS)
                         if normalized(facts[0]["metric"]) in map(normalized, group)), None)
    second_metric = next((i for i, group in enumerate(METRICS)
                          if normalized(facts[1]["metric"]) in map(normalized, group)), None)
    if (first_metric != second_metric or
            (first_metric is None and normalized(facts[0]["metric"]) != normalized(facts[1]["metric"]))):
        raise ValueError("不同指标不能直接比较")


def dataset_labels(text):
    return {normalized(m) for m in re.findall(r"(?:dataset|数据集)\s*([A-Za-z0-9_-]+)", text, re.I)}


def operand_bound(statement, fact):
    # Derived statements keep each raw value next to its own subject and metric;
    # the presence of both entities and both numbers anywhere is not sufficient.
    parts = re.split(r"\band\b|\bversus\b|\bvs\.?\b|[与和对，,；;。\n]|\.(?!\d)", statement, flags=re.I)
    value, unit = numeric_value(fact["value"]), canonical_unit(fact["unit"])
    for part in parts:
        items = quantities(part)
        if (len(items) == 1 and items[0].value == value and items[0].unit == unit and not items[0].qualified_text
                and contains(part, fact["subject"]) and metric_present(part, fact["metric"])):
            return True
    return False


def check_numeric(check, claim, sources, support_ids):
    statement = check["statement"]
    operation = check["operation"]
    unit = canonical_unit(check["unit"])
    actual = numeric_value(check["value"])
    if statement not in claim["text"]:
        # A direct report only needs one unambiguous quantity in the answer.
        # Derivations still require the model to identify its complete formula.
        reported = quantities(claim["text"]) if operation == "reported" else []
        if (len(reported) != 1 or reported[0].value != actual or
                reported[0].unit != unit or reported[0].qualified_text):
            raise ValueError("数值检查的 statement 必须逐字出现在论点中")
        statement = local_clause(claim["text"], reported[0].match)
    if unit is None:
        raise ValueError(f"输出单位「{check['unit']}」尚不支持程序校验")
    facts = check["facts"]
    values = [fact_value(fact, sources, support_ids) for fact in facts]
    for fact in facts:
        if not contains(statement, fact["subject"]) or not metric_present(statement, fact["metric"]):
            raise ValueError("论点中的对象或指标未与原文数值绑定；对象保留原文名称")
        declared_text = " ".join([statement, *claim.get("conditions", [])])
        if any(not condition_present(declared_text, condition) for condition in fact["conditions"]):
            raise ValueError("论点必须保留数值所适用的原文条件")
        declared = dataset_labels(declared_text)
        original = dataset_labels(sources[fact["evidence_id"]]["quote"])
        if declared and original and declared != original:
            raise ValueError("论点中的数据集条件与数值原文不一致")
    dimension, scale, _ = UNITS[unit]
    items = quantities(statement)
    if operation == "reported":
        if len(values) != 1 or values[0][1] != dimension or len(items) != 1:
            raise ValueError("原值与输出的数量或单位类型不符")
        expected = values[0][0] / scale
    else:
        if len(values) != 2 or values[0][1] != values[1][1]:
            raise ValueError("比较需要两个同类指标值")
        comparable(facts, sources)
        if operation == "difference":
            expected_dim = "ratio_delta" if values[0][1] == "ratio" else values[0][1]
            if dimension != expected_dim:
                raise ValueError("差值单位不符：百分比之差必须使用百分点")
            expected = (values[0][0] - values[1][0]) / scale
        else:
            if unit != "%" or not values[1][0]:
                raise ValueError("相对变化必须用百分比，且基准值不能为零")
            expected = (values[0][0] - values[1][0]) / abs(values[1][0]) * 100
        # Keep operands visible to a reader; server determines arithmetic, never eval().
        if any(not operand_bound(statement, f) for f in facts):
            raise ValueError("推导论点必须逐个绑定对象、指标和原值，并显示差值/相对变化关系")
        marker = r"差|相减|减去|difference|minus|−| - " if operation == "difference" else r"相对|relative|%|％"
        if not re.search(marker, statement, re.I):
            raise ValueError("推导论点缺少运算关系")
    rounded = (expected.quantize(Decimal(1).scaleb(actual.as_tuple().exponent), rounding=ROUND_HALF_UP)
               if operation == "relative_change" else expected)
    if rounded != actual:
        raise ValueError("数值与单位换算或程序计算结果不一致")
    matches = [item.match for item in items
               if item.value == actual and item.unit == unit and not item.qualified_text]
    if not matches:
        raise ValueError("声明的结果数值及单位没有逐字出现在论点中")
    if unit in CHINESE_QUANTITY_UNITS:
        # Inspect the complete claim as well as the statement so an excerpt cannot hide qualifiers.
        exact_positions = {item.match.span() for item in quantities(claim["text"])
                           if item.value == actual and item.unit == unit and not item.qualified_text}
        if not any((occurrence.start() + match.start(), occurrence.start() + match.end()) in exact_positions
                   for occurrence in re.finditer(re.escape(statement), claim["text"]) for match in matches):
            raise ValueError("论点中的数量带有限定，无法按精确数值核对")
    return statement


def numeric_issues(claim, sources):
    issues, checked_statements, checked_conditions = [], [], set()
    if UNSUPPORTED_NUMBER.search(" ".join([claim["text"], *claim.get("conditions", [])])):
        issues.append({"claim_id": claim["id"], "type": "numeric_mismatch",
                       "message": "该数值记法尚不支持程序核对，请改用明确十进制数值或标记缺口"})
    support_ids = {e["evidence_id"] for e in claim["evidence"] if e["relation"] == "supports"}
    supports = {evidence_id: sources[evidence_id]["quote"] for evidence_id in support_ids & sources.keys()}
    try:
        verbatim = verbatim_number_checks(claim, supports)
    except (ValueError, InvalidOperation) as exc:
        verbatim = []
        issues.append({"claim_id": claim["id"], "type": "numeric_mismatch", "message": str(exc)})
    covered_positions = {position for record in verbatim for position in record.positions}
    for check in claim.get("numeric_checks", []):
        try:
            with localcontext() as context:
                context.prec = 80
                statement = check_numeric(check, claim, sources, support_ids)
            # A check covers its declared result and bound operands only, not every
            # number in an arbitrarily large statement.
            allowed = {(numeric_value(check["value"]), canonical_unit(check["unit"]))}
            allowed.update((numeric_value(f["value"]), canonical_unit(f["unit"])) for f in check["facts"])
            checked_statements.append((statement, allowed))
            checked_conditions.update(normalized(condition) for fact in check["facts"]
                                      for condition in fact["conditions"])
        except (ValueError, InvalidOperation, ZeroDivisionError) as exc:
            message = str(exc)
            try:
                if check_verbatim_report(check, claim, supports, verbatim):
                    continue
            except (ValueError, InvalidOperation) as mismatch:
                message = str(mismatch)
            issues.append({"claim_id": claim["id"], "type": "comparison_mismatch" if
                           check["operation"] != "reported" else "numeric_mismatch", "message": message})
    for value, unit, match, qualified_text in quantities(claim["text"]):
        if match.span() in covered_positions:
            continue
        if qualified_text:
            # The prompt already requires qualified counts to quote the source as written.
            if not any(qualified_text == item.qualified_text for evidence_id in support_ids & sources.keys()
                       for item in quantities(sources[evidence_id]["quote"])):
                issues.append({"claim_id": claim["id"], "type": "numeric_mismatch",
                               "message": f"带限定的数值「{qualified_text}」需要逐字对应本论点的支持原文"})
        elif not any((value, unit) in allowed and any(
                occurrence.start() <= match.start() and match.end() <= occurrence.end()
                for occurrence in re.finditer(re.escape(statement), claim["text"]))
                for statement, allowed in checked_statements):
            issues.append({"claim_id": claim["id"], "type": "numeric_mismatch",
                           "message": f"数值 {value}（{unit}）缺少已通过的原文绑定和程序校验"})
    for condition in claim.get("conditions", []):
        for value, unit, _, qualified in quantities(condition):
            if (qualified or normalized(condition) not in checked_conditions or
                    not any((value, unit) in allowed for _, allowed in checked_statements)):
                issues.append({"claim_id": claim["id"], "type": "numeric_mismatch",
                               "message": "条件中的数值没有绑定到已校验原文"})
    return issues


def coverage_issues(plan, draft):
    expected = {q["id"] for q in plan.get("subquestions", [])}
    issues = []
    for claim in draft["claims"]:
        labels = claim.get("subquestion_ids", [])
        if not labels or not set(labels) <= expected:
            issues.append({"claim_id": claim["id"], "type": "unsupported_claim",
                           "message": "论点必须关联本次计划中有效的子问题 ID"})
    for gap in draft.get("subquestion_gaps", []):
        if gap["subquestion_id"] not in expected:
            issues.append({"claim_id": None, "type": "missing_evidence", "message": "缺口引用了未知子问题 ID"})
    return issues


def uncovered_questions(plan, draft, claims):
    expected = {q["id"] for q in plan.get("subquestions", [])}
    covered = {qid for claim in claims for qid in claim.get("subquestion_ids", []) if qid in expected}
    reasons = {gap["subquestion_id"]: gap["reason"] for gap in draft.get("subquestion_gaps", [])
               if gap["subquestion_id"] in expected}
    return [{"subquestion_id": q["id"], "target": q["target"],
             "reason": reasons.get(q["id"], "当前材料及本次检索未形成通过检查的回答。")}
            for q in plan.get("subquestions", []) if q["id"] not in covered or q["id"] in reasons]

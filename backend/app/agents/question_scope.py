"""Conservative checks for a question that explicitly requests one answer."""
import re

INTERROGATIVE = re.compile(
    r"哪(?:一?[个家位种天年月日条项名份段篇步])?|什么|怎样|怎么|如何|为何|为什么|谁|"
    r"多少|几(?:[个天日年代年次回岁月条项份支步位])?|何(?:人|时|处|地|事|物)|是否|能否|"
    r"\b(?:who|what|when|where|why|how(?:\s+(?:many|much|long))?|which)\b", re.I,
)
DEADLINE_INTERROGATIVE = re.compile(r"(?:几|多少)(?:个|工作)?[日天](?:之|以)?内|限期(?:是|为)?(?:多少|多久|几天|几日)")
ACTOR_LEAD = re.compile(r"^(?:是)?(?:谁|何人)(?:(?:把|将|给)[他她它其])?")
ACTOR_END = re.compile(r"(?:了)?(?:(?:出|进|回)[来去]|起来)?了?$")
MULTIPLE_TARGETS = re.compile(
    r"[；;\n]|分别|各自|各(?:有|是|为|需|占|用|要|付|多少|几)|以及|差异|区别|对比|比较|顺便|此外|另外|"
    r"(?:并|再)(?:列出|给出|说明|解释|告诉|回答|分析|总结)|"
    r"\b(?:respectively|compare|contrasts?|differences?|as well as|also|both)\b", re.I,
)
COORDINATED_ITEMS = re.compile(r"、(?!并)|(?:与|和)(?=[^，,。！？?]{0,12}的)|\b(?:and|or)\b", re.I)
UNRESOLVED_REFERENCE = re.compile(r"^[这那它他她]|(?:上述|前者|后者|该(?:项|条|规定|人|方法))|"
                                  r"^(?:it|this|that|they|he|she)\b", re.I)


def has_single_explicit_target(question):
    if (MULTIPLE_TARGETS.search(question) or COORDINATED_ITEMS.search(question)
            or sum(question.count(mark) for mark in "？?") > 1):
        return False
    return len(INTERROGATIVE.findall(question)) == 1


def can_search_selected_document(question):
    return len(question) <= 400 and not UNRESOLVED_REFERENCE.search(question) and has_single_explicit_target(question)


def single_question_clause(question):
    """Separate a simple setup from its question without reducing an event sequence."""
    if not has_single_explicit_target(question):
        return None
    clauses = re.split(r"[，,]", question)
    if len(clauses) == 2 and INTERROGATIVE.search(clauses[-1]):
        return clauses[-1].strip()
    return None


def actor_query(clause, question=""):
    """Combine an actor question's action with its named object from the setup clause."""
    lead = ACTOR_LEAD.match(clause)
    if not lead:
        return None
    action = ACTOR_END.sub("", clause[lead.end():].rstrip("？?。").strip())
    if not action:
        return None
    setup = question[:question.rfind(clause)] if clause in question else ""
    subject = re.search(
        r"(?:^|中|在|于|后|时|[，,])(?P<subject>[\u4e00-\u9fff]{2,4})被",
        setup,
    )
    return f"{subject['subject']}{action}" if subject else action

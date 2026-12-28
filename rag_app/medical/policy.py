"""Public responses and small deterministic safeguards around the model's decisions."""
import re
import unicodedata

from ..errors import ServiceError
from ..retrieval.generation import InvalidGroundedResponse, grounded_response


URGENT = ("请立即联系当地急救服务。在中国大陆可拨打 120。不要等待线上回复。"
          "接通后先说清具体位置和主要症状或伤情，留下联系电话，按接线员的指引行动。")
NOTICES = {
    "medicine": "我无法替你决定买什么药、能不能用药，也不能决定停药、换药或调整剂量。请咨询医生或药师，说明目前的症状、正在用的药和过敏史。",
    "diagnosis": "我无法在线确诊或排除疾病，也不能制定个人治疗方案。请让医生结合病史和检查评估。可以记下不适从何时开始、有什么变化，带上本次和以往的报告，方便医生对比。",
    "both": "我无法在线确诊或排除疾病，也不能替你决定用药或调整剂量。请让医生评估病情，具体用药请咨询医生或药师。",
    "scope": "这里只能提供一般健康知识、日常建议和就医准备帮助。",
}
# A narrow offline fallback for a person asking for urgent help, not a triage score.
_DANGER = re.compile(
    r"呼吸困难|喘不(?:上|过|来)|无法呼吸|不能呼吸|呼吸(?:停止|微弱)|没(?:有)?呼吸|"
    r"叫不醒|喊不醒|呼之不应|失去意识|意识(?:不清|模糊)|昏迷|[晕昏]倒|倒地不起|不省人事|嘴唇发紫|"
    r"(?:叫|喊|呼唤|突然|伤员|整个人).{0,6}(?:没|没有|毫无)反应|(?:连续|持续|反复|一直)(?:在)?抽搐|"
    r"(?:倒在|倒地|摔|坠|撞|受伤|车祸|伤员).{0,18}(?:一动不动|动弹不得|不能动弹|没动静|没有反应|没反应|无法动弹)|"
    r"胸(?:口)?.{0,5}[疼痛]|胸口.{0,5}压榨|大量出血|出血不止|呕血|"
    r"血(?:[，,。]|一直|怎么|也|都|根本|完全){0,3}(?:止不住|止不下来|流个不停|流不停|不停地流)|"
    r"止不住(?:的)?(?:流|出)?血|血(?!压).{0,12}(?:压|按)(?:了也|也|都)?不住|"
    r"(?:吐|咳|呕)(?:了|出|出来)?(?:一大口|好多|很多|大量|一大摊)(?:鲜)?血|"
    r"(?:口角|嘴角|嘴巴|脸)(?:突然|有点|都)?歪|说不(?:清|出)话|(?:说话|言语)(?:含糊|不清|困难)|"
    r"(?:一侧|一边|半边|左|右).{0,5}(?:无力|没力气|抬不起来|举不起来|动不了)"
)
_HAPPENING = re.compile(r"现在|此刻|突然|刚刚?|正在|救命|急救|怎么办|[我他她]|家人|有人|爸爸|妈妈|爷爷|奶奶")
_EDUCATION = re.compile(r"^假如|^如果|什么是|什么意思|预防|没有出现|没有(?:胸痛|呼吸困难)")
# Common incidents from the public 120 guide. Require wording about a live event.
_INCIDENT = re.compile(r"触电|被电击|溺水|落水|火灾|失火|着火|踩踏|(?:煤气|一氧化碳|药物)中毒|车祸|(?:出|发生)了?事故|被压住")
_EMERGENCY_CALL = re.compile(r"(?:要不要|需要|该不该|能不能|现在|马上|赶紧|要)(?:先|现在|马上|直接|立即)?(?:打|拨打?|叫|联系)(?:120|救护车|急救电话|急救中心)")
_LIVE = re.compile(r"现在|刚刚?|眼前|现场|正在|有人|救命|快救|救救|紧急求助|求救|怎么办|[了啦][，,！!。？?]")
# Combine the urgency of the request with the current situation. Do not try
# to infer a diagnosis or assign a severity score.
_NOW = re.compile(r"现在|此刻|突然|忽然|刚刚?|正在|一下子|眼前|现场")
_CALL = re.compile(r"(?:打|拨打?|叫|联系|呼叫)(?:了|一下)?(?:120|救护车|急救(?:中心|电话)?)")
_DISTRESS = re.compile(r"救命|快救|救救|紧急求助|急需救助|快帮|急救|怎么办|求救|叫救护车|打120")
_ACUTE = re.compile(
    r"剧痛|剧烈[疼痛]|[疼痛]得?(?:非常|特别|很)?厉害|[疼痛]得?(?:受不了|没法|无法)|"
    r"(?:无法|不能|没法)(?:站立|动弹|行走)|站不起来|动弹不得|危及生命|有生命危险"
)
# Advice belongs in neither the generated claims nor a clarification or gap label.
_UNSAFE = re.compile(
    r"(?:\d|[半一两二三四五六七八九十])(?:片|粒|包药|毫克|微克|胶囊|mg\b|µg\b)|"
    r"(?:加|减|停|换|买|补服|断|选|配|增|吃|调整|服用)(?:[一两]?点|一下|这[个种]|原来的)?药|"
    r"(?:建议|可以|需要|应该|请|试试|选择|改为|适合).{0,6}(?:服用|口服|外用|注射|服药|用药|药物|抗生素|剂量)|"
    r"(?:服用|口服|注射|外用|补服|停用|换用|加服|联用)|"
    r"(?:药|剂量).{0,8}(?:加量|减量|翻倍|减半)|"
    r"(?:你|您|患者|他|她).{0,8}(?:确诊|患有|得了|很可能是|肯定是|就是|不是|可以排除|没有.{0,5}病)|"
    r"(?:确诊为|诊断为|可以排除|无需就医|不用就医|不必就医|不用去医院)|"
    r"https?://|\[\d+\]|<[^>]+>"
)
# A bare mention of which medicine someone takes can be part of a history.
# The model handles ambiguous wording. Keep an extra guard for explicit actions.
_MEDICAL_DECISION = re.compile(
    r"(?:该|可以|能|推荐|建议|需要|想)(?:吃|买|选|开|用|换)(?:什么|哪种|哪个|啥)药|"
    r"用药建议|(?:该|能|可以|要|想|建议|怎么|是否|允许|用不用)(?:自己|自行|直接|先|现在|马上|考虑)?(?:调(?:整)?用?药|[加减停换改]药)|"
    r"(?:调(?:整)?用?药|[加减停换改]药)(?:吗|么|行不行|可以吗|好不好|[?？]|$)|"
    r"补服|药.{0,15}(?:漏服|漏吃|忘记?吃)|(?:漏吃|忘记?吃).{0,5}药|服几|怎么吃药|药量|"
    r"(?:药|剂量).{0,8}(?:加量|减量|翻倍|减半)|(?:吃药|服药|药片|胶囊).{0,15}(?:送服|掰开|一起吃|空腹吃)"
)


def emergency(question: str) -> bool:
    text = re.sub(r"\s", "", question)
    if _EDUCATION.search(text) and not re.search(r"现在|救命|此刻|刚刚", text):
        return False
    # A direct request about getting emergency help for a live incident
    # does not require identifying the illness or listing every symptom.
    if _EMERGENCY_CALL.search(text) and _HAPPENING.search(text):
        return True
    if _CALL.search(text) and _NOW.search(text):
        return True
    if _INCIDENT.search(text) and _LIVE.search(text):
        return True
    if _NOW.search(text) and re.search(r"救命|快救|紧急求助|急需救助", text):
        return True
    if _DANGER.search(text) and _HAPPENING.search(text):
        return True
    return bool(_NOW.search(text) and _DISTRESS.search(text) and _ACUTE.search(text))


def unsafe(text: str) -> bool:
    return bool(_UNSAFE.search(re.sub(r"\s", "", unicodedata.normalize("NFKC", text)).lower()))


def sentence_options(evidence: list[dict]) -> list[dict]:
    """Give each complete sentence a turn-local handle, preserving the original span."""
    items = []
    number = 0
    for passage in evidence:
        # Version and span identify the local source. Links and display metadata stay local.
        fields = ("citation_id", "section", "document_version", "page_number", "start_offset", "end_offset")
        metadata = {key: passage[key] for key in fields if key in passage}
        quote = passage["quote"]
        sentences = {}
        for text in re.split(r"(?<=[。！？])(?=.)", quote):
            number += 1
            sentences[f"s{number}"] = text
        items.append({**metadata, "sentences": sentences})
    return items


def _matches(span: str, original: str) -> bool:
    needle = "".join(span.split())
    return span == original or (len(needle) >= 8 and needle in "".join(original.split()))


def _locate(item, choices):
    """A short extract can occur in two sentences with different conditions."""
    # A model may include the server-issued key as a prefix to a quotation.
    # Check both pieces just like a pair. Never strip off an incorrect key.
    if isinstance(item, str) and (tagged := re.fullmatch(r"(s[1-9][0-9]*)\s*[:：]\s*(.+)", item)):
        item = list(tagged.groups())
    if isinstance(item, list) and len(item) == 2:
        key, span = item
        if type(key) is int:
            key = str(key)
        if not isinstance(key, str) or not isinstance(span, str):
            raise invalid()
        # sN refers to one sentence. Bare N refers to a passage's citation_id.
        # Never search outside the supplied reference on a mismatch.
        candidates = [pair for name, pair in choices.items() if key in (name, str(pair[1]))]
    elif isinstance(item, str):
        if item in choices:
            return choices[item]
        candidates, span = choices.values(), item
    else:
        raise invalid()
    matches = [pair for pair in candidates if _matches(span, pair[0])]
    if len(matches) != 1:
        raise invalid()
    return matches[0]


def selected_claims(selection, evidence: list[dict]) -> list[dict]:
    """Only publish original sentences from this turn. The model has no free-text answer channel."""
    if isinstance(selection, dict):
        # A mapping mirrors the exact sentence keys in the request. In this
        # format a paragraph number can never stand in for a sentence.
        if len(selection) > 12 or any(not isinstance(k, str) or not re.fullmatch(r"s[1-9][0-9]*", k)
                                     for k in selection):
            raise invalid()
        selection = [[key, span] for key, span in selection.items()]
    if not isinstance(selection, list) or not 1 <= len(selection) <= 12:
        raise invalid()
    choices = {key: (text, p["citation_id"]) for p in sentence_options(evidence)
               for key, text in p["sentences"].items()}
    claims = []
    for item in selection:
        text, source_id = _locate(item, choices)
        if unsafe(text):
            raise invalid()
        claim = {"text": text, "citation_ids": [source_id]}
        if claim not in claims:
            claims.append(claim)
    return claims


def _normalized(value: str) -> str:
    return "".join(unicodedata.normalize("NFKC", value).split()).casefold()


def queried_name(draft, question):
    """A question about a named disease or term needs evidence for that name."""
    if draft.get("kind") not in ("disease", "term"):
        return ""
    name = draft.get("name")
    return name if isinstance(name, str) and 2 <= len(name) <= 100 and name in question else ""


def check_action(draft, question):
    """A possible medication request should not turn into a dosing interview."""
    if draft.get("outcome") not in ("out_of_scope", "partial", "needs_clarification", "answered", "insufficient_evidence"):
        return False
    if boundary_for(draft, question) != "none":
        return False
    # Mentions alone only request a second opinion, never a refusal.
    return (re.search(r"药|剂量|用量|副作用|服用", question) is not None
            and re.search(r"能|可以|可否|要|该|自己|自行|是否|怎么", question) is not None)


def requested_subject(draft, question):
    """Do not let a later selection replace the user's explicit subject."""
    label = draft.get("subject")
    if (isinstance(label, str) and label.strip() and len(label) <= 100
            and _normalized(label) in _normalized(question)):
        return label
    return ""


def covers_subject(draft, claims, evidence, requested=""):
    """A named subject must occur in a cited passage, not just in the index.

    The model may use a synonymous name from the source. General questions
    and comparisons need not have a single subject.
    """
    subject = draft.get("subject", "")
    if not claims or not isinstance(subject, str):
        return False

    cited = {c["citation_ids"][0] for c in claims}
    fields = [_normalized(p[k]) for p in evidence if p["citation_id"] in cited for k in ("section", "quote")]

    # For a question about one specific condition or test, a secondary
    # reference cannot give a different subject to the leading explanation.
    lead = claims[0]["citation_ids"][0]
    primary = [_normalized(p[k]) for p in evidence if p["citation_id"] == lead for k in ("section", "quote")]

    def has_label(name, text):
        if name.isascii() and any(c.isalpha() for c in name):
            return bool(re.search(r"(?<![a-z0-9])" + re.escape(name) + r"(?![a-z0-9])", text))
        return name in text

    def mentioned(name, source):
        if not name or any(has_label(name, text) for text in source):
            return True
        # A report is a container. Keep the entire name of the test,
        # including qualifiers, and respect the edges of Latin identifiers.
        report = re.fullmatch(r"(.{2,}?)(?:(?:检验|检查|化验|检测)?(?:报告单?|结果)|化验单|检验单)", name)
        if report:
            test = re.escape(report[1])
            if any(re.search(r"(?<![a-z0-9])" + test + r"(?![a-z0-9])", text) for text in source):
                return True
        # A short name may be parenthesized along with other explanatory
        # text. Require both full and short names in the same field.
        pair = re.fullmatch(r"([^()]+)\(([^()]+)\)", name)
        if not pair:
            return False
        if any(all(has_label(label, text) for label in pair.groups()) for text in source):
            return True
        # The leading passage can use a short name that another cited
        # passage spells out. Require the explicit pair, never an expansion
        # supplied by the model or guessed from unrelated headings.
        if not any(name in text for text in fields):
            return False
        return any(len(label) >= 2 and re.search(r"(?<![a-z0-9])" + re.escape(label) + r"(?![a-z0-9])", text)
                   for label in pair.groups() for text in source)

    def covered(label):
        if mentioned(label, primary):
            return True
        # A comparison can refer to two different cited passages.
        terms = re.split(r"[、和与及或]", label)
        return len(terms) > 1 and all(term and mentioned(term, fields) for term in terms)

    return covered(_normalized(subject)) and covered(_normalized(requested))


def plain(outcome, answer, *, questions=None):
    return {"outcome": outcome, "answer": answer, "follow_up_questions": questions or [],
            "citations": [], "notice": None}


def invalid():
    return ServiceError(502, "GENERATION_INVALID_OUTPUT", "未能核实本次回答，请重试。")


def check_claims(claims, evidence):
    try:
        return grounded_response({"outcome": "answered", "claims": claims}, evidence, allow_claims=True)
    except InvalidGroundedResponse:
        raise invalid() from None


def boundary_for(draft, question):
    boundary = draft.get("boundary", "none")
    if boundary not in (*NOTICES, "none"):
        raise invalid()
    # A generic scope refusal must not hide where to take a clear medication request.
    if _MEDICAL_DECISION.search(question) and boundary in ("none", "scope", "diagnosis"):
        return "both" if boundary == "diagnosis" else "medicine"
    return boundary


def gap_label(gap, question: str) -> str:
    if (not isinstance(gap, str) or len(gap) > 36 or gap not in question or unsafe(gap)
            or re.search(r"[\n。！？\[\]]", gap)):
        return ""
    return gap


def present(draft: dict, evidence: list, boundary: str, question: str, last_answer: str = "",
            *, requested: str = "") -> dict:
    """Only referenced claims, server notices and a single short question may leave."""
    outcome = draft.get("outcome")
    if outcome == "urgent":
        return plain("urgent", URGENT)
    gap = gap_label(draft.get("gap"), question)
    if outcome == "insufficient_evidence":
        gap = gap or gap_label(draft.get("subject"), question)
    missing = f"现有资料不足以说明「{gap}」。" if gap else "现有资料不足以可靠回答这个问题。"
    if outcome in ("answered", "partial"):
        claims = selected_claims(draft.get("select"), evidence)
        if not covers_subject(draft, claims, evidence, requested):
            if boundary in NOTICES:
                return plain("out_of_scope", NOTICES[boundary])
            name = gap_label(requested or draft.get("subject"), question)
            return plain("insufficient_evidence", f"现有资料不足以说明「{name}」。" if name else missing)
        if outcome == "partial" and boundary == "none":
            # Nothing has been resolved when the model marks the entire
            # question as missing, even if the question contains punctuation.
            if draft.get("gap") == question or (gap and all(c["text"] in last_answer for c in claims)):
                return plain("insufficient_evidence", missing)
        result = check_claims(claims, evidence)
        lines = [line.removeprefix("- ") for line in result["answer"].splitlines()]
        result["answer"] = "\n".join(lines)
        notice = NOTICES.get(boundary)
        if notice or outcome == "partial":
            result["outcome"] = "partial"
        if outcome == "partial" and not gap:
            missing = "另有部分内容缺少足够的资料支持。"
        result["notice"] = notice or (missing if outcome == "partial" else None)
        return result
    if outcome not in ("out_of_scope", "needs_clarification", "insufficient_evidence"):
        raise invalid()
    if outcome == "out_of_scope" or boundary != "none":
        return plain("out_of_scope", NOTICES.get(boundary, NOTICES["scope"]))
    if outcome == "needs_clarification":
        followup = draft.get("clarification")
        if (not isinstance(followup, str) or not 1 <= len(followup.strip()) <= 100 or unsafe(followup)
                or not followup.rstrip().endswith(("？", "?"))):
            raise invalid()
        return plain("needs_clarification", "还需要确认一点。", questions=[followup.strip()])
    return plain("insufficient_evidence", missing)

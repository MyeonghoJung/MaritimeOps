"""로컬 규정 검색의 주제와 질문 항목을 찾는 용어."""

import re
from pathlib import Path


# Scope hints for selection only. The wording of the applicable clause controls applicability.
VESSEL_SCOPES = (
    ("WIG선", re.compile(r"(?<![A-Za-z])WIG(?:\s*(?:선|craft))?(?![A-Za-z])|수면\s*비행\s*선박|wing.in.ground", re.I)),
    ("대형요트", re.compile(r"대형\s*요트|large\s+yachts?", re.I)),
    ("고속선", re.compile(r"고속\s*(?:경구조\s*)?선|high.speed\s+craft", re.I)),
    ("해양굴착구조물", re.compile(r"(?:이동식\s*)?해양\s*굴착\s*구조물|mobile\s+offshore\s+drilling|\bMODU\b", re.I)),
    ("해양레저선박", re.compile(r"해양\s*레저\s*선박|recreational\s+craft", re.I)),
    ("소형선박", re.compile(r"소형\s*선박|small\s+(?:ships?|vessels?)", re.I)),
    ("여객선", re.compile(r"여객선|크루즈선|passenger\s+(?:ships?|vessels?)|cruise\s+ships?", re.I)),
    ("화물선", re.compile(r"화물선|cargo\s+(?:ships?|vessels?)", re.I)),
    ("컨테이너선", re.compile(r"컨테이너(?:\s*운반)?선|container\s+(?:ships?|vessels?)", re.I)),
    ("산적화물선", re.compile(r"산적\s*화물선|벌크선|bulk\s+carriers?", re.I)),
    ("유조선", re.compile(r"유조선|oil\s+tankers?", re.I)),
    ("가스운반선", re.compile(r"(?:액화)?가스\s*운반선|(?:gas|LNG|LPG)\s+carriers?", re.I)),
    ("케미컬탱커", re.compile(r"화학\s*제품\s*운반선|케미컬\s*탱커|chemical\s+tankers?", re.I)),
    ("로로선", re.compile(r"로\s*로\s*(?:여객|화물)?선|ro[ -]?ro(?:\s+(?:ships?|vessels?))?", re.I)),
    ("예인선", re.compile(r"예인선|\btug(?:boats?|s)?\b", re.I)),
    ("어선", re.compile(r"(?<![가-힣])어선|fishing\s+(?:ships?|vessels?)", re.I)),
)
GENERAL_RULE = re.compile(r"선급\s*및\s*강선\s*규칙|rules\s+for\s+the\s+classification\s+of\s+steel\s+ships", re.I)
NUMBERED_PART = re.compile(r"\d{1,2}\s*편[\s_\-]+\d{4}$")
GENERAL_VESSEL_QUERY = re.compile(r"일반\s*선박|general\s+(?:ship|vessel)\s+rules", re.I)
VESSEL_COMPARISON = re.compile(
    r"선종\s*별|(?:모든|여러)\s*선종|(?:선종|선박(?:\s*종류)?)(?:\s*이나\s*구역)?"
    r"\s*(?:에\s*따[라른].{0,70}|이\s*)?(?:다[르른를]|달라|차이|구분|비교|나눠)"
    r"|\b(?:by|across|between)\s+(?:different\s+)?(?:ship|vessel)\s+types\b", re.I | re.S)
NARROW_VESSEL_SCOPES = frozenset({"WIG선", "대형요트", "고속선", "해양굴착구조물", "해양레저선박", "소형선박", "로로선"})
CARGO_SUBTYPES = frozenset({"컨테이너선", "산적화물선", "유조선", "가스운반선", "케미컬탱커"})
EMERGENCY_POWER = re.compile(r"비상\s*(?:발전기|전원|전력원|전기설비)|emergency\s+(?:generator|power|source of electrical power)", re.I)
POWER_SUPPLY = re.compile(r"급\s*전|공급|부하|\bsupply|\bloads?\b", re.I)

QUERY_STOPWORDS = frozenset({
    "알려줘", "알려주세요", "설명해줘", "설명해주세요", "무엇", "무엇인가요", "뭐야", "뭔가요",
    "어떻게", "어디", "언제", "누가", "어떤", "대해", "대해서", "관련", "경우", "조건", "기준",
    "규정", "규칙", "내용", "항목", "사항", "필요", "선박", "본선", "우리", "있어", "있나요",
    "해야", "하나요", "되는", "경우에", "따라", "위한", "대한", "정리해줘", "요약해줘",
    "what", "which", "when", "where", "how", "does", "must", "should", "about", "please",
    "tell", "explain", "rule", "rules", "requirement", "requirements", "ship", "vessel",
})
_KO_PARTICLE = re.compile(r"(?:에서|으로|까지|부터|이나|에는|에도|과는|와는|[은는이가을를에의로와과도만])$")


_GENERIC_VESSEL_MASK = re.compile(
    r"산적\s*화물선|로\s*로\s*(?:여객|화물)선|ro[ -]?ro\s+(?:passenger|cargo)\s+(?:ships?|vessels?)",
    re.I,
)


def vessel_scopes(text):
    raw = text or ""
    if not raw:
        return set()
    masked = _GENERIC_VESSEL_MASK.sub(" ", raw)
    found = set()
    for label, pattern in VESSEL_SCOPES:
        source = masked if label in {"화물선", "여객선"} else raw
        if pattern.search(source):
            found.add(label)
    return found


def compares_vessel_types(query):
    return bool(VESSEL_COMPARISON.search(query))


def selected_rule_ship_type(query, vessel):
    """An explicit comparison, vessel class or named reference takes precedence over the UI selection."""
    if (not isinstance(vessel, dict) or vessel_scopes(query) or GENERAL_VESSEL_QUERY.search(query)
            or VESSEL_COMPARISON.search(query)
            or requested_resolutions(query) or re.search(r"\.pdf\b", query, re.I)):
        return None
    ship_type = vessel.get("ship_type")
    return ship_type.strip()[:100] if isinstance(ship_type, str) and ship_type.strip() else None


def vessel_scope_matches(target, document):
    narrow = document & NARROW_VESSEL_SCOPES
    if narrow:
        return bool(target & narrow)
    return bool(target & document or ("화물선" in document and target & CARGO_SUBTYPES))


def without_vessel_labels(query):
    for _, pattern in VESSEL_SCOPES:
        query = pattern.sub(" ", query)
    return query


def document_scope_hint(source, title):
    stem = Path(source).stem
    names = f"{stem} {title or ''}"
    scoped = vessel_scopes(names)
    if scoped:
        return "specialized", ", ".join(sorted(scoped))
    if GENERAL_RULE.search(names) or NUMBERED_PART.fullmatch(stem):
        return ("guidance" if re.search(r"지침|guidance", names, re.I) else "general"), ""
    return "unknown", ""


RESOLUTION_NUMBER = re.compile(r"(?<![A-Za-z0-9])(?:MEPC|MSC)\s*[.\-_]?\s*\d{1,4}\s*\(\s*\d{1,4}\s*\)", re.I)
EXACT_QUOTE = re.compile(r"원문.{0,45}(?:인용|그대로|발췌)|직접\s*인용|\b(?:quote|verbatim)\b", re.I | re.S)


def resolution_numbers(text):
    return tuple(dict.fromkeys(re.sub(r"[\s.\-_]", "", match.group()).upper()
                               for match in RESOLUTION_NUMBER.finditer(text or "")))


def requested_resolutions(query):
    if re.search(r"(?:인용|참조|언급)\s*(?:한|하는|하고\s*있는)|\b(?:citing|referencing)\b", query, re.I):
        return ()
    return resolution_numbers(query)


NDT_TOPIC = re.compile(r"비\s*파\s*괴\s*(?:검\s*사|시\s*험)|\b(?:NDT|NDE|non[- ]?destructive\s+(?:testing|examination))\b", re.I)
NDT_TERMS = "비파괴검사 비파괴 검사 비파괴시험 NDT NDE nondestructive testing examination"
REPORT = r"보\s*고\s*서|성적서|\breport\w*"
REPORT_DETAILS = r"포함|기재|수록|항목|내용|include|contain|contents?"
SIGNATURE = r"서\s*명|날인|sign(?:ed|ature|atory|ing)"
QUALIFICATION = r"자\s*격|인증|승인|\bqualif\w*|\bcertif\w*|\bauthori[sz]\w*|\blevel\b|레벨"
FACETS = (
    (re.compile(REPORT, re.I), re.compile(REPORT_DETAILS, re.I), "보고서 성적서 기재 포함 항목 보고서 작성 report contents"),
    (re.compile(SIGNATURE, re.I), re.compile(QUALIFICATION, re.I), "서명 서명자 자격 인증 signatory qualification signed"),
)
FACET_QUESTIONS = (
    re.compile(r"뭘\s*적|무엇을\s*적|어떤\s*걸\s*적|뭐(?:를)?\s*써|what\s+(?:to\s+)?(?:write|put)", re.I),
    re.compile(r"누가|어떤\s*사람|who\s+(?:may|can|must|should)", re.I),
)
FACET_LABELS = (("report_contents", "보고서 기재사항"), ("signer_qualification", "서명자 자격"))
FACET_LABELS_EN = (("report_contents", "Report Contents"), ("signer_qualification", "Signatory Qualification"))
POWER_EQUIPMENT = re.compile(r"설비|장치|기기|조명|등화|통신|경보|\b(?:equipment|services?|loads?|lighting)\b", re.I)
POWER_DURATION_REQUEST = re.compile(
    r"(?:급\s*전|공\s*급|작동|지속)\s*(?:지속\s*)?(?:시간|기간)|얼마나\s*오래|몇\s*(?:시간|분)|\b(?:duration|how long)\b", re.I)
POWER_DURATION = re.compile(
    r"\d+(?:[.,]\d+)?\s*(?:시간|분(?!당)|초(?!과)|hours?\b|minutes?\b|seconds?\b|hrs?\b|mins?\b|[hs]\b)", re.I)
POWER_FACETS = (
    (POWER_SUPPLY, POWER_EQUIPMENT, "비상전원 급전 대상 설비 장치 부하 emergency supply services loads"),
    (POWER_DURATION, re.compile(r"동안|이상|최소|급전|공급|\b(?:supply|for|at least|period)\b", re.I),
     "비상전원 급전시간 공급시간 지속시간 시간 hours minutes emergency supply period duration"),
)
POWER_FACET_LABELS = (("power_equipment", "비상전원 공급 대상"), ("power_duration", "급전시간과 적용 조건"))
POWER_FACET_LABELS_EN = (("power_equipment", "Emergency Power Loads"), ("power_duration", "Supply Duration and Conditions"))
OUTPUT_REQUEST = re.compile(r"[.!?。]\s*(?:근거\s*조항|출처|(?:PDF\s*)?페이지).*$", re.I | re.S)


def search_subject(query):
    return OUTPUT_REQUEST.sub("", query).strip() or query


def _report_facets(query):
    return tuple(facet for facet, wording in zip(FACETS, FACET_QUESTIONS)
                 if facet[0].search(query) and (facet[1].search(query) or wording.search(query)))


def _is_english_query(query):
    text = (query or "").strip()
    if not text or re.search(r"[가-힣ㄱ-ㅎㅏ-ㅣ]", text):
        return False
    return len(re.findall(r"[A-Za-z]{2,}", text)) >= 2


def requested_answer_items(query):
    english = _is_english_query(query)
    if len(_report_facets(query)) == len(FACETS):
        labels = FACET_LABELS_EN if english else FACET_LABELS
        return {key: (title, facet) for (key, title), facet in zip(labels, FACETS)}
    if EMERGENCY_POWER.search(query) and POWER_EQUIPMENT.search(query) and POWER_DURATION_REQUEST.search(query):
        labels = POWER_FACET_LABELS_EN if english else POWER_FACET_LABELS
        return {key: (title, facet) for (key, title), facet in zip(labels, POWER_FACETS)}
    return {}


def requested_facets(query):
    return tuple(facet for _, facet in requested_answer_items(query).values()) or _report_facets(query)


def facet_matches(content, facet):
    """Start offsets where both facet concepts occur close enough to explain a requirement."""
    first, second, _ = facet
    locations = []
    for match in first.finditer(content):
        nearby = second.search(content, max(0, match.start() - 95), min(len(content), match.end() + 95))
        if nearby:
            locations.append(min(match.start(), nearby.start()))
    return locations


def _query_terms(query):
    raw = re.findall(r"[A-Za-z0-9가-힣]{2,}", search_subject(query).lower())
    terms = []
    for token in raw:
        if token in QUERY_STOPWORDS:
            continue
        terms.append(token)
        if re.fullmatch(r"[가-힣]{3,}", token):
            stem = _KO_PARTICLE.sub("", token)
            if len(stem) >= 2 and stem != token and stem not in QUERY_STOPWORDS:
                terms.append(stem)
    return list(dict.fromkeys(terms))


def focused_excerpt(content, query, limit):
    """Select a verbatim passage where rare query terms and facets cluster most densely."""
    if len(content) <= limit:
        return content.strip(), 0
    lower = content.lower()
    hits = []  # (offset, key, weight)
    for facet_idx, facet in enumerate(requested_facets(query)):
        for loc in facet_matches(content, facet):
            hits.append((loc, f"__facet_{facet_idx}", 6.0))
    for term in _query_terms(query):
        positions = []
        cursor = 0
        while len(positions) < 12:
            found = lower.find(term, cursor)
            if found < 0:
                break
            positions.append(found)
            cursor = found + len(term)
        if positions:
            weight = min(4.0, (1.5 + len(term) * 0.15) / (1.0 + len(positions) * 0.25))
            for pos in positions:
                hits.append((pos, term, weight))
    if not hits:
        focus = 0
    else:
        hits.sort(key=lambda item: item[0])
        best_score, best_focus = -1.0, hits[0][0]
        for idx, (anchor, _, _) in enumerate(hits):
            window_end = anchor + int(limit * 0.85)
            seen = {}
            for pos, key, weight in hits[idx:]:
                if pos > window_end:
                    break
                if key not in seen or weight > seen[key]:
                    seen[key] = weight
            score = sum(seen.values())
            if score > best_score:
                best_score = score
                best_focus = anchor
        focus = best_focus

    preceding = list(re.finditer(r"\n\n+|[.!?。]\s+", content[:focus]))
    start = preceding[-1].end() if preceding else 0
    if focus - start > min(110, limit // 3):
        start = max(0, focus - min(70, limit // 4))
        space = content.find(" ", start, focus)
        start = space + 1 if space >= 0 else start
    excerpt = content[start:start + limit]
    if start + limit < len(content):
        ends = list(re.finditer(r"\n\n+|[.!?。](?=\s)", excerpt))
        if ends and ends[-1].end() > max(focus - start + 40, len(excerpt) // 2):
            excerpt = excerpt[:ends[-1].end()]
        elif excerpt.rfind(" ") > len(excerpt) // 2:
            excerpt = excerpt[:excerpt.rfind(" ")]
    return excerpt.strip(), start


CII_TOPIC = re.compile(
    r"(?<![A-Za-z0-9_])CII(?![A-Za-z0-9_])|\bcarbon\s+intensity\s+indicators?\b|"
    r"탄소\s*집약(?:도|성)|탄소\s*강도\s*(?:지표|지수)", re.I
)
CII_SEARCH_TERMS = "CII operational carbon intensity indicator 탄소집약도 탄소집약성 탄소강도 지표"
CII_CALC_TERMS = "계산 산정 산식 배출량 수송작업량 calculation formula emissions transport work"
CII_CALC_CLAUSE = re.compile(r"계산|산정|산식|산출|수송\s*작업량|calculat\w*|formula|transport\s+work", re.I)
CII_CALC_INPUT = re.compile(r"CO[₂2]|배출량|환산계수|항해\s*거리|\b(?:emissions|fuel|distance|capacity)\b", re.I)
# 인접 지표나 특정 적용 판정에 일반 산식을 답으로 대신하지 않는다.
OTHER_CII_SCOPE = re.compile(
    r"등급|감축|보정|예외|유예|면제|적합|준수|적용\s*(?:대상|범위|선박|시점)|"
    r"계수\s*(?:값|표)|기준\s*선|요구\s*CII|한국선급|선급\s*(?:규칙|규정)|"
    r"(?<![A-Za-z0-9_])(?:KR|DNV|ABS|LR|SOLAS|EEXI|EEOI|ETS|MRV)(?![A-Za-z0-9_])|"
    r"\bMEPC[.\s]+\d|"
    r"\b(?:rating|reduction|correction|exemption|threshold|applicability|reference line|required CII)\b",
    re.I,
)
METHOD = re.compile(
    r"산식|공식|정의|무엇|뭐야|어떻게|(?:산정|산출|계산).{0,25}(?:규정|규칙|기준|지침|방법|원리)|"
    r"\b(?:formula|method|what is|how to calculate)\b", re.I
)
LOCAL_RESULT = re.compile(r"(?:본선|우리\s*선박|선택\s*(?:한|기간)|운항\s*기록).{0,40}(?:계산|산출|결과|얼마)")


def is_cii_method_query(query):
    return bool(CII_TOPIC.search(query) and METHOD.search(query) and
                not OTHER_CII_SCOPE.search(query) and not LOCAL_RESULT.search(query))
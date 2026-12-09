"""Resolve explicit operating periods against the selected vessel's display calendar."""

from datetime import datetime, timedelta, timezone
import re

EN_MONTHS = {
    "january": 1, "jan": 1,
    "february": 2, "feb": 2,
    "march": 3, "mar": 3,
    "april": 4, "apr": 4,
    "may": 5,
    "june": 6, "jun": 6,
    "july": 7, "jul": 7,
    "august": 8, "aug": 8,
    "september": 9, "sept": 9, "sep": 9,
    "october": 10, "oct": 10,
    "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}

KO_MONTH = re.compile(r"(?<!\d)(?:(\d{4})\s*년\s*)?(\d{1,2})\s*월")
MONTH = KO_MONTH
EN_MONTH = re.compile(
    r"\b(january|jan|february|feb|march|mar|april|apr|may|june|jun|july|jul|august|aug|september|sept|sep|october|oct|november|nov|december|dec)\.?"
    r"(?:\s*,?\s*(\d{4}))?\b",
    re.I,
)
_MAY_MODAL_AFTER = re.compile(
    r"^\s+(?:be|have|apply|need|use|burn|exceed|not|require|affect|reduce|increase|vary|differ|depend|include|cause|help|still|also|contain|operate|sail|run)\b",
    re.I,
)
PREVIOUS = re.compile(r"지난\s*달|저번\s*달|전월|전\s*달|\b(?:last|previous|prior)\s+month\b", re.I)
RECENT_WINDOW = re.compile(
    r"(?:최근|지난)\s*(\d+)\s*(시간|일|주)"
    r"|\b(?:last|past|recent)\s+(\d+)\s+(hours?|hrs?|days?|weeks?|wks?)\b"
    r"|\b(last)\s+(week)\b",
    re.I,
)
PREV_WINDOW = re.compile(
    r"(?:이전|직전|그\s*전|앞선)\s*(?:(\d+)\s*(시간|일|주)|기간)"
    r"|\b(?:previous|prior|preceding)\s+(?:(\d+)\s+(hours?|hrs?|days?|weeks?|wks?)|period|week)\b",
    re.I,
)
MEASURE = re.compile(
    r"연료|사용량|소비|소모|운항|항해|거리|배출|CII|CO[₂2]|GHG|EEOI|EEXI|ETS|속력|선속|출력|회전수|침로|위도|경도|선위|위치|풍속|파고|기온|온도|연비"
    r"|\b(?:fuel|consumption|voyage|distance|emissions?|co2|ghg|eeoi|eexi|ets|allowance|speed|sog|stw|power|rpm|heading|course|latitude|longitude|position|coordinates?|wind|wave|temp(?:erature)?|efficiency|telemetry|performance)\b",
    re.I,
)
FOLLOW = re.compile(
    r"^(?:그렇다면|그럼|그러면|그중|그\s*중|거기|그거|그걸|그건|이건|"
    r"그\s*(?:내용|규정|조건|결과|근거|이유|항목|값)|방금|앞서|아까|위에서|직전|"
    r"앞에서|처음에|이전에|다시 말해|이어서|우리(?:가)? 나눈|좀\s*더|더\s*(?:쉽게|자세히)|"
    r"왜[?요 ]|다시\s*설명|"
    r"(?:then|so|and|what\s+about|how\s+about|for\s+that|from\s+that|previous\s+one|same\s+for|more\s+details?|why|explain\s+again)\b)",
    re.I,
)
SHORT_ELLIPSIS = re.compile(r"(?:은|는|라면|면|도)\s*[?？]\s*$")
QUESTION_SUBJECT = re.compile(
    r"조건|기준|요건|방법|위치|시간|주기|비율|규정|규칙|절차|설치|대상|계산"
    r"|\b(?:condition|criteria|requirement|method|location|time|interval|ratio|regulation|rule|procedure|installation|scope|calculation)\b",
    re.I,
)
REPORT_ACTION = re.compile(
    r"(?:보고서|초안|docx|문서)(?:로|를|을)?\s*(?:다시\s*)?(?:만들|생성|작성해|저장해|출력해|내보내)|(?:생성|작성|만들)어?\s*줘.{0,12}(?:보고서|초안|docx)"
    r"|\b(?:please\s+)?(?:generate|create|make|draft|export|build)\b.{0,30}\b(?:report|draft|docx|document)\b"
    r"|^\s*(?:please\s+)?write\b.{0,30}\b(?:report|draft|docx|document)\b",
    re.I,
)
REPORT_INFO_QUESTION = re.compile(
    r"^\s*(?:what|which|who|where|when|why|how\s+(?:do|does|should|must|can|to|is|are))\b"
    r"|(?:무엇|뭐|어떻게|어떤|누가|기재\s*사항|포함.{0,12}항목|서명자|자격|요건|규정|기준|차이|작성\s*방법)"
    r"(?!.*(?:생성해|만들어|출력해|내보내|\b(?:generate|create|export|build)\b))",
    re.I,
)


def report_requested(query):
    text = (query or "").strip()
    if not text or REPORT_INFO_QUESTION.search(text):
        return False
    return bool(REPORT_ACTION.search(text))
REG_ONLY = re.compile(
    r"규정|조항|결의|협약|요건|설치|공식|지침|산식|산정\s*방법|개정|판본|시행|발효|"
    r"적용\s*(?:비율|대상|범위|시점)|점검\s*주기|검사\s*주기|정기\s*검사|면제|"
    r"\b(?:SOLAS|MARPOL|IMO|MEPC|MSC|KR|DNV|ABS|LR)\b|"
    r"\b(?:regulations?|clauses?|resolutions?|conventions?|requirements?|installation|formulas?|guidelines?|calculation\s+methods?|amendments?|editions?|entry\s+into\s+force|effective\s+date|applicability|inspection\s+interval|survey\s+interval|exemptions?)\b",
    re.I,
)
OPS_REQUEST = re.compile(
    r"실적|사용량|소비량|소모량|배출량|운항\s*거리|평균\s*(?:속력|출력|회전수)|최신\s*(?:계측|위치|선위|속력)|"
    r"계산해|산출해|집계해|본선|우리\s*선박|"
    r"\b(?:actual|performance|consumption|emissions?|distance|average\s+(?:speed|sog|stw|power|rpm)|calculate|compute|aggregate|total|our\s+ship|this\s+vessel|selected\s+(?:ship|vessel|period)|latest\s+(?:telemetry|position|speed|rpm|power)|current\s+(?:position|speed|heading|rpm|power))\b",
    re.I,
)
REG_DATE_SUFFIX = re.compile(
    r"^\s*(?:부터\s*)?(?:시행|발효|개정|채택|적용|edition|amendments?|revision|entry\s+into\s+force|effective)",
    re.I,
)
ISO_TS_TOKEN = r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})?"
ISO_TS_RANGE = re.compile(
    rf"({ISO_TS_TOKEN})\s*(?:[~～]|부터|\bto\b|\bthrough\b|\buntil\b|-)\s*({ISO_TS_TOKEN})(?:\s*까지)?",
    re.I,
)
ISO_DATE_TOKEN = r"\d{4}-\d{2}-\d{2}(?![T ]\d{2}:|\d)"
ISO_DATE_RANGE = re.compile(
    rf"({ISO_DATE_TOKEN})\s*(?:[~～]|부터|\bto\b|\bthrough\b|\buntil\b)\s*({ISO_DATE_TOKEN})(?:\s*까지)?",
    re.I,
)
ISO_SINGLE_DATE = re.compile(rf"(?<![\d\-])({ISO_DATE_TOKEN})")
KO_FULL_DATE = re.compile(r"(?<!\d)(\d{4})\s*년\s*(\d{1,2})\s*월\s*(\d{1,2})\s*일")
KO_SHORTHAND_DAY_RANGE = re.compile(
    r"\d{1,2}\s*일\s*(?:부터|[~～])\s*\d{1,2}\s*일|\d{1,2}\s*월\s*(?:부터|까지|[~～])",
    re.I,
)
QUARTER_KO = re.compile(r"(?<!\d)(?:(\d{4})\s*년\s*)?([1-4])\s*분기")
QUARTER_Q = re.compile(
    r"(?<![A-Za-z0-9])(?:(\d{4})\s*(?:년\s*)?[-/]?\s*Q([1-4])|Q([1-4])(?:\s*,?\s*(?:of\s+)?(\d{4}))?)\b",
    re.I,
)
SLASH_DATE = re.compile(r"\b\d{4}/\d{1,2}(?:/\d{1,2})?\b|\b\d{1,2}/\d{1,2}\b")
AMBIGUOUS_SUBMONTH = re.compile(
    r"(?<!\d)\d{1,2}\s*월\s*\d{1,2}\s*일"
    r"|주차|상순|중순|하순|초순|말일"
    r"|\b(?:january|jan|february|feb|march|mar|april|apr|may|june|jun|july|jul|august|aug|september|sept|sep|october|oct|november|nov|december|dec)\.?\s+\d{1,2}\b"
    r"|\bquarter\b",
    re.I,
)
EXPLICIT_SUBMONTH = AMBIGUOUS_SUBMONTH
STANDALONE_TOPIC = re.compile(
    r"비상|발전기|전원|화재|탐지|발신기|축전지|환기|소화|구명|항해|조타|기관|배관|용접|"
    r"비파괴|NDT|SOLAS|MARPOL|IMO|MEPC|MSC|KR|DNV|ABS|LR|CII|EEXI|EEOI|ETS|MRV|"
    r"CO[₂2]|이산화탄소|배출|거리|운항|"
    r"연료|속력|출력|회전수|침로|위도|경도|선위|규정|조항|규칙|지침|선박|여객선|화물선|탱커|"
    r"\b(?:emergency|generator|power|fire|detection|battery|ventilation|extinguishing|lifeboat|navigation|steering|machinery|piping|welding|fuel|speed|sog|stw|rpm|heading|latitude|longitude|position|regulation|clause|rule|guideline|ship|vessel|passenger|cargo|tanker)\b",
    re.I,
)
MONTH_ONLY = re.compile(
    r"^(?:그럼|그러면)?\s*(?:(?:\d{4}년\s*)?(?:\d{1,2}월|[1-4]분기|Q[1-4])|지난\s*달|전월|이\s*기간|"
    r"(?:최근|지난|이전|직전)\s*\d+\s*(?:시간|일|주)|(?:이전|직전)\s*기간)(?:은|는|도|에는|이면)?\s*[?？.!]*$"
    r"|^(?:then\s+|what\s+about\s+|how\s+about\s+)?(?:(?:january|jan|february|feb|march|mar|april|apr|may|june|jun|july|jul|august|aug|september|sept|sep|october|oct|november|nov|december|dec)\.?(?:\s*,?\s*\d{4})?|Q[1-4](?:\s*,?\s*\d{4})?|\d{4}\s*Q[1-4]|(?:last|previous|prior)\s+month|(?:last|past|recent|previous|prior)\s+\d+\s+(?:hours?|hrs?|days?|weeks?|wks?)|last\s+week|(?:previous|prior)\s+period)\s*[?？.!]*$",
    re.I,
)
COMPARE = re.compile(r"비교|대비|차이|증감|변화|\b(?:compare|comparison|versus|vs\.?|difference|change)\b", re.I)
FMT = "%Y-%m-%d %H:%M:%S"


def is_english_query(text):
    """Return True when the query is primarily written in English (contains no Hangul)."""
    s = (text or "").strip()
    if not s or re.search(r"[가-힣ㄱ-ㅎㅏ-ㅣ]", s):
        return False
    words = re.findall(r"[A-Za-z]{2,}", s)
    return len(words) >= 2 or bool(
        re.search(
            r"\b(?:hi|hello|thanks|help|what|how|show|calculate|compute|compare|generate|create|report|explain|status)\b",
            s,
            re.I,
        )
    )


def _extract_month_matches(query):
    found = []
    for match in KO_MONTH.finditer(query):
        if not REG_DATE_SUFFIX.match(query[match.end() : match.end() + 24]):
            year = int(match.group(1)) if match.group(1) else None
            found.append((match.start(), match.end(), year, int(match.group(2))))
    for match in EN_MONTH.finditer(query):
        token = match.group(1)
        year = int(match.group(2)) if match.group(2) else None
        after = query[match.end() : match.end() + 24]
        if REG_DATE_SUFFIX.match(after):
            continue
        # Guard against lowercase English modal verb "may" (e.g., "how much fuel may this ship burn")
        if token.lower() == "may" and year is None:
            if _MAY_MODAL_AFTER.match(after):
                continue
            before = query[max(0, match.start() - 16) : match.start()]
            if token == "may" and not re.search(r"(?:in|for|during|of|from|vs\.?|versus|and|between|compare)\s+$", before, re.I):
                continue
        found.append((match.start(), match.end(), year, EN_MONTHS[token.lower()]))
    found.sort(key=lambda item: item[0])
    return found


def is_followup_query(query):
    """명시적 지시어가 있거나 단독 주제가 없는 짧은 후속 질의일 때만 True."""
    text = (query or "").strip()
    if not text:
        return False
    if FOLLOW.search(text) or MONTH_ONLY.fullmatch(text):
        return True
    if is_english_query(text):
        return len(text.split()) <= 4 and not STANDALONE_TOPIC.search(text)
    if (
        SHORT_ELLIPSIS.search(text)
        and len(text) <= 12
        and len(text.split()) <= 2
        and not QUESTION_SUBJECT.search(text)
    ):
        return True
    return len(text) <= 24 and not STANDALONE_TOPIC.search(text)


def quarter_range(year, quarter):
    if not 1 <= quarter <= 4:
        raise ValueError("분기는 1분기부터 4분기까지 입력해 주세요.")
    start_month = (quarter - 1) * 3 + 1
    first = datetime(year, start_month, 1)
    end = datetime(year + 1, 1, 1) if quarter == 4 else datetime(year, start_month + 3, 1)
    return first.strftime(FMT), end.strftime(FMT)


def _parse_utc_timestamp(value):
    stamp = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    if stamp.tzinfo is not None:
        stamp = stamp.astimezone(timezone.utc).replace(tzinfo=None)
    return stamp


def _extract_quarter_matches(query):
    found = []
    used = []
    for match in QUARTER_KO.finditer(query):
        if REG_DATE_SUFFIX.match(query[match.end() : match.end() + 24]):
            continue
        year = int(match.group(1)) if match.group(1) else None
        found.append((match.start(), match.end(), year, int(match.group(2))))
        used.append((match.start(), match.end()))
    for match in QUARTER_Q.finditer(query):
        if any(not (match.end() <= s or match.start() >= e) for s, e in used):
            continue
        if REG_DATE_SUFFIX.match(query[match.end() : match.end() + 24]):
            continue
        if match.group(2):
            year = int(match.group(1)) if match.group(1) else None
            q = int(match.group(2))
        else:
            q = int(match.group(3))
            year = int(match.group(4)) if match.group(4) else None
        found.append((match.start(), match.end(), year, q))
    found.sort(key=lambda item: item[0])
    return found


def month_range(year, month):
    if not 1 <= month <= 12:
        raise ValueError("월은 1월부터 12월까지 입력해 주세요.")
    first = datetime(year, month, 1)
    following = (first + timedelta(days=32)).replace(day=1)
    return first.strftime(FMT), following.strftime(FMT)


def _window_delta(count_text, unit):
    count = int(count_text)
    if count <= 0:
        raise ValueError("상대 기간은 1 이상의 숫자로 입력해 주세요.")
    u = str(unit).lower()
    if u in {"시간", "hour", "hours", "hr", "hrs"}:
        return timedelta(hours=count)
    if u in {"일", "day", "days"}:
        return timedelta(days=count)
    if u in {"주", "week", "weeks", "wk", "wks"}:
        return timedelta(weeks=count)
    raise ValueError("지원하지 않는 기간 단위입니다.")


def _parse_dt(value):
    return datetime.fromisoformat(str(value).strip().replace("Z", "+00:00")).replace(tzinfo=None)


def _clean_period_text(text):
    cleaned = text
    for pat in (
        ISO_TS_RANGE,
        ISO_DATE_RANGE,
        KO_FULL_DATE,
        ISO_SINGLE_DATE,
        QUARTER_KO,
        QUARTER_Q,
        PREV_WINDOW,
        RECENT_WINDOW,
        PREVIOUS,
        EN_MONTH,
        KO_MONTH,
    ):
        cleaned = pat.sub(" ", cleaned)
    cleaned = re.sub(r"\b(?:하루|당일|동안)\b", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = re.sub(r"^(?:과|와|을|를|은|는|에서|의|에|and|with|for|of|in|on|during|from|to|vs\.?|versus)\s+", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\s+(?:과|와|and|with|vs\.?|versus)\s+(?=(?:비교|대비|차이|증감|변화|compare|comparison|difference|change))", " ", cleaned, flags=re.I)
    return re.sub(r"\s+", " ", cleaned).strip()


def describe_resolved_period(query, base_context, primary, comparison=None):
    """Build a transparent note when a relative period was resolved against the UI window."""
    if not isinstance(base_context, dict) or not isinstance(primary, dict):
        return ""
    base_s, base_e = base_context.get("start_time"), base_context.get("end_time")
    prim_s, prim_e = primary.get("start_time"), primary.get("end_time")
    comp_s = comparison.get("start_time") if isinstance(comparison, dict) else None
    comp_e = comparison.get("end_time") if isinstance(comparison, dict) else None
    if (base_s, base_e) == (prim_s, prim_e) and not comparison:
        return ""
    if is_english_query(query):
        note = f"Resolved relative period (anchored to selected end {base_e} UTC): {prim_s} to {prim_e} UTC"
        if comparison:
            note += f" (comparison window: {comp_s} to {comp_e} UTC)"
        return note
    note = f"상대 기간 해석 기준: 화면 선택 종료 시각({base_e} UTC) 기준 → {prim_s} ~ {prim_e} UTC"
    if comparison:
        note += f" (비교 구간: {comp_s} ~ {comp_e} UTC)"
    return note


def apply_period(query, context, *, previous_query="", mode="자동 분류"):
    """Return primary and optional comparison scope plus the unambiguous routing text."""
    primary = dict(context)
    en = is_english_query(query)
    if mode == "규정 검색" or (REG_ONLY.search(query) and not OPS_REQUEST.search(query)):
        return primary, None, query
    follow_month = MONTH_ONLY.fullmatch(query.strip())
    if not (
        MEASURE.search(query)
        or report_requested(query)
        or COMPARE.search(query)
        or (follow_month and previous_query)
    ):
        return primary, None, query
    operating_query = query
    if follow_month and previous_query:
        operating_query = previous_query
    if SLASH_DATE.search(query) or KO_SHORTHAND_DAY_RANGE.search(query):
        raise ValueError(
            "Use ISO dates (YYYY-MM-DD) or set custom ranges in the top period selector."
            if en else
            "날짜는 YYYY-MM-DD 또는 'YYYY년 M월 D일' 형식으로 입력하거나 상단 조회 기간에서 지정해 주세요."
        )
    ts_ranges = list(ISO_TS_RANGE.finditer(query))
    date_ranges = [] if ts_ranges else list(ISO_DATE_RANGE.finditer(query))
    ko_dates = [] if (ts_ranges or date_ranges) else list(KO_FULL_DATE.finditer(query))
    iso_dates = [] if (ts_ranges or date_ranges or ko_dates) else list(ISO_SINGLE_DATE.finditer(query))
    stripped_for_submonth = KO_FULL_DATE.sub(" ", ISO_TS_RANGE.sub(" ", ISO_DATE_RANGE.sub(" ", query)))
    if AMBIGUOUS_SUBMONTH.search(stripped_for_submonth):
        raise ValueError(
            "Specify exact sub-month dates with a 4-digit year or set custom ranges in the top period selector."
            if en else
            "월 안의 특정 날짜나 연속 구간은 연도를 포함해 입력하거나 상단 조회 기간에서 시작·종료를 지정해 주세요."
        )
    quarters = _extract_quarter_matches(stripped_for_submonth)
    stripped_for_months = QUARTER_Q.sub(" ", QUARTER_KO.sub(" ", stripped_for_submonth))
    found = _extract_month_matches(stripped_for_months)
    relative = PREVIOUS.search(query)
    recent_wins = list(RECENT_WINDOW.finditer(query))
    prev_wins = list(PREV_WINDOW.finditer(query))
    has_window = bool(recent_wins or prev_wins)
    has_explicit_dates = bool(ts_ranges or date_ranges or ko_dates or iso_dates)
    if not context.get("start_time") or not context.get("end_time") or not (
        has_explicit_dates or quarters or found or relative or has_window
    ):
        return primary, None, operating_query
    active_kinds = sum(map(bool, (has_explicit_dates, quarters, found or relative, has_window)))
    if active_kinds > 1:
        raise ValueError(
            "Do not mix different period granularities (dates, months, quarters, relative windows) in the same comparison."
            if en else
            "날짜·월·분기·상대 기간 단위를 서로 섞어 비교할 수 없습니다. 같은 단위로 입력해 주세요."
        )

    start = _parse_dt(context["start_time"])
    end = _parse_dt(context["end_time"])
    if start >= end:
        raise ValueError(
            "The end time of the top query window must be later than the start time."
            if en else
            "상단 조회 기간의 종료 시각이 시작 시각보다 뒤여야 합니다."
        )

    periods = []
    if ts_ranges:
        for m in ts_ranges:
            a_dt, b_dt = _parse_utc_timestamp(m.group(1)), _parse_utc_timestamp(m.group(2))
            if a_dt >= b_dt:
                raise ValueError("종료 시각은 시작 시각보다 뒤여야 합니다.")
            periods.append((a_dt.strftime(FMT), b_dt.strftime(FMT)))
    elif date_ranges:
        for m in date_ranges:
            a_dt = datetime.fromisoformat(m.group(1))
            b_dt = datetime.fromisoformat(m.group(2)) + timedelta(days=1)
            if a_dt >= b_dt:
                raise ValueError("종료 날짜는 시작 날짜 이후여야 합니다.")
            periods.append((a_dt.strftime(FMT), b_dt.strftime(FMT)))
    elif ko_dates:
        for m in ko_dates:
            a_dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            periods.append((a_dt.strftime(FMT), (a_dt + timedelta(days=1)).strftime(FMT)))
    elif iso_dates:
        for m in iso_dates:
            a_dt = datetime.fromisoformat(m.group(1))
            periods.append((a_dt.strftime(FMT), (a_dt + timedelta(days=1)).strftime(FMT)))
    elif quarters:
        for _, _, explicit_year, q_num in quarters:
            if explicit_year is None and (end - start).days > 366:
                raise ValueError(
                    "The selected window spans multiple years. Please specify the year alongside the quarter."
                    if en else
                    "조회 기간이 여러 해에 걸쳐 있습니다. 몇 년 몇 분기인지 함께 입력해 주세요."
                )
            year = explicit_year if explicit_year is not None else start.year
            q_start_month = (q_num - 1) * 3 + 1
            if explicit_year is None and start.year != end.year and q_start_month < start.month:
                year = end.year
            periods.append(quarter_range(year, q_num))
    elif has_window:
        if len(recent_wins) > 2 or len(prev_wins) > 1 or (len(recent_wins) + len(prev_wins) > 2):
            raise ValueError(
                "At most two relative windows can be compared at once (e.g., compare last 7 days and previous 7 days)."
                if en else
                "상대 기간은 최대 두 개까지 비교할 수 있습니다. 예: 최근 7일과 이전 7일 연료 사용량을 비교해 줘."
            )
        base_delta = None
        for match in recent_wins:
            if match.group(1) and match.group(2):
                delta = _window_delta(match.group(1), match.group(2))
            elif match.group(3) and match.group(4):
                delta = _window_delta(match.group(3), match.group(4))
            else:
                delta = _window_delta("1", "week")
            base_delta = delta
            periods.append(((end - delta).strftime(FMT), end.strftime(FMT)))
        if prev_wins:
            pm = prev_wins[0]
            if pm.group(1) and pm.group(2):
                p_delta = _window_delta(pm.group(1), pm.group(2))
            elif pm.group(3) and pm.group(4):
                p_delta = _window_delta(pm.group(3), pm.group(4))
            elif base_delta is not None:
                p_delta = base_delta
            elif "week" in pm.group(0).lower():
                p_delta = timedelta(weeks=1)
            else:
                p_delta = end - start
            if periods:
                anchor = _parse_dt(periods[0][0])
            else:
                anchor = start
                if COMPARE.search(query):
                    periods.append((start.strftime(FMT), end.strftime(FMT)))
            periods.append(((anchor - p_delta).strftime(FMT), anchor.strftime(FMT)))
    else:
        for _, _, explicit_year, month in found:
            if explicit_year is None and (end - start).days > 366:
                raise ValueError(
                    "The selected window spans multiple years. Please specify the year alongside the month."
                    if en else
                    "조회 기간이 여러 해에 걸쳐 있습니다. 몇 년 몇 월인지 함께 입력해 주세요."
                )
            year = explicit_year if explicit_year is not None else start.year
            if explicit_year is None and start.year != end.year and month < start.month:
                year = end.year
            periods.append(month_range(year, month))
        if relative:
            anchor = _parse_dt(periods[0][0]) if periods else start
            if not periods and (end - start).days > 32:
                raise ValueError(
                    "Specify the reference month when comparing with the previous month (e.g., compare July fuel with previous month)."
                    if en else
                    "전월의 기준이 될 월을 지정해 주세요. 예: 7월 연료 사용량을 전월과 비교해 줘."
                )
            last = anchor.replace(day=1) - timedelta(days=1)
            if not periods and COMPARE.search(query):
                periods.append((primary["start_time"], primary["end_time"]))
            periods.append(month_range(last.year, last.month))

    if len(periods) > 2 or (len(periods) == 2 and not COMPARE.search(query)):
        raise ValueError(
            "To compare two periods, phrase it like 'Compare July and June' or 'Compare last 7 days and previous 7 days'."
            if en else
            "기간 두 개를 비교할 때는 ‘7월과 6월을 비교해 줘’ 또는 ‘최근 7일과 이전 7일을 비교해 줘’처럼 입력해 주세요."
        )
    if not periods:
        return primary, None, operating_query
    selections = [{**context, "start_time": a, "end_time": b} for a, b in periods]
    if (COMPARE.search(query) and not MEASURE.search(query)) and previous_query:
        operating_query = previous_query + (" period comparison" if en else " 기간 비교")
    cleaned = _clean_period_text(operating_query)
    if not cleaned:
        if en:
            cleaned = "operational performance comparison" if len(selections) == 2 else "operational performance"
        else:
            cleaned = "운항 실적 비교" if len(selections) == 2 else "운항 실적"
    return (
        selections[0],
        selections[1] if len(selections) == 2 else None,
        ("For the selected period, " + cleaned) if en else ("선택한 기간 " + cleaned),
    )


def compare_rows(a, b, *, english=False):
    if english:
        fields = [
            ("Total Fuel", "total_fuel_mt", "t"),
            ("Distance", "total_distance_nm", "nm"),
            ("CO₂ Emissions", "co2_emissions_mt", "tCO₂"),
            ("Period CII", "attained_cii", a.get("cii_unit") or ""),
            ("Average SOG", "average_sog_kn", "kn"),
            ("Average STW", "average_stw_kn", "kn"),
            ("Average RPM", "average_rpm", "rpm"),
            ("Average Power", "average_power_kw", "kW"),
            ("ETS Reference Allowance", "eu_ets_allowance_eua", "EUA"),
            ("ETS Reference Cost", "eu_ets_cost_eur", "EUR"),
            ("EEOI", "eeoi", a.get("eeoi_unit") or ""),
        ]
    else:
        fields = [
            ("총연료", "total_fuel_mt", "t"),
            ("운항 거리", "total_distance_nm", "nm"),
            ("CO₂ 배출량", "co2_emissions_mt", "tCO₂"),
            ("기간 CII", "attained_cii", a.get("cii_unit") or ""),
            ("평균 대지속력", "average_sog_kn", "kn"),
            ("평균 대수속력", "average_stw_kn", "kn"),
            ("평균 회전수", "average_rpm", "rpm"),
            ("평균 출력", "average_power_kw", "kW"),
            ("ETS 참고량", "eu_ets_allowance_eua", "EUA"),
            ("ETS 참고 비용", "eu_ets_cost_eur", "EUR"),
            ("EEOI", "eeoi", a.get("eeoi_unit") or ""),
        ]
    if "total_fuel_mt" not in a:
        fields[:1] = [
            (name, key, "t")
            for name, key in (
                ("VLSFO", "total_vlsfo_mt"),
                ("LSMGO", "total_lsmgo_mt"),
                ("LNG", "total_lng_mt"),
            )
        ]
    unit_keys = {"attained_cii": "cii_unit", "eeoi": "eeoi_unit"}
    rows = []
    for title, key, unit in fields:
        left, right = a.get(key), b.get(key)
        if left is None and right is None:
            continue

        def display(v):
            return ("Not calculated" if english else "미산출") if v is None else f"{float(v):,.4f}"

        u_field = unit_keys.get(key)
        u_left = (a.get(u_field) or "") if u_field else unit
        u_right = (b.get(u_field) or "") if u_field else unit
        if u_field and u_left and u_right and u_left != u_right:
            left_text = display(left) if left is None else f"{display(left)} ({u_left})"
            right_text = display(right) if right is None else f"{display(right)} ({u_right})"
            incomparable = "Incomparable (unit mismatch)" if english else "단위 불일치 (비교 불가)"
            rows.append([title, left_text, right_text, incomparable, f"{u_left} vs {u_right}"])
            continue

        effective_unit = u_left or u_right or unit
        delta = (
            float(left) - float(right)
            if left is not None and right is not None
            else None
        )
        rows.append([title, display(left), display(right), display(delta), effective_unit])
    return rows

"""MaritimeOps local application. Start with python app.py."""
from __future__ import annotations

import hashlib
import html
import importlib
import inspect
import ipaddress
import json
import logging
import math
import os
import re
import sqlite3
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

from src.rule_guidance import compares_vessel_types, requested_resolutions, selected_rule_ship_type

# 모델/폰트/분석 서비스의 암묵적 온라인 다운로드를 비활성화한다.
# 실제 외부 통신 차단은 선내 방화벽/배포 환경에서도 별도로 적용해야 한다.
os.environ["GRADIO_ANALYTICS_ENABLED"] = "False"
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

from src import chat_history as history
from src import chat_scope
from src.time_keys import TELEMETRY_TIME, microseconds
try:
    import pandas as pd
except ImportError:
    pd = None
import plotly.graph_objects as go
from plotly.subplots import make_subplots


class _SimpleValues:
    def __init__(self, rows):
        self._rows = rows

    def tolist(self):
        return [list(r) for r in self._rows]


class _SimpleFrame:
    """pandas 미설치 환경에서도 표 렌더링과 직렬화가 동일하게 동작하는 경량 테이블."""

    def __init__(self, rows, columns=None):
        rows = list(rows or [])
        if rows and isinstance(rows[0], dict):
            cols = list(columns) if columns is not None else list(rows[0].keys())
            data = [[r.get(c) for c in cols] for r in rows]
        else:
            cols = list(columns or [])
            data = [list(r) for r in rows]
        self.columns = cols
        self._rows = data
        self.values = _SimpleValues(data)
        self.empty = len(data) == 0

    def __len__(self):
        return len(self._rows)

    def itertuples(self, index=False, name=None):
        for r in self._rows:
            yield tuple(r)


def _make_frame(rows, columns=None):
    if pd is not None:
        return pd.DataFrame(rows, columns=columns) if columns is not None else pd.DataFrame(rows)
    return _SimpleFrame(rows, columns=columns)

UTC = timezone.utc
ROOT = Path(os.getenv("MARITIME_PROJECT_ROOT", Path(__file__).resolve().parent)).resolve()
sys.path.insert(0, str(ROOT))
_default_db = ROOT / "data/maritime_ops.db"
if not _default_db.exists() and (ROOT / "maritime_ops.db").is_file():
    _default_db = ROOT / "maritime_ops.db"
if (ROOT / "data/fuelcast_poseidon.db").is_file():
    _default_db = ROOT / "data/fuelcast_poseidon.db"
DB_PATH = Path(os.getenv("MARITIME_DB_PATH", str(_default_db))).resolve()
OUTPUT_DIR = Path(os.getenv("MARITIME_OUTPUT_DIR", str(ROOT / "outputs/reports"))).resolve()
AUDIT_PATH = Path(os.getenv("MARITIME_AUDIT_PATH", str(ROOT / "data/ui_jobs.db"))).resolve()
OLLAMA_URL = os.getenv("MARITIME_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
MODEL = os.getenv("MARITIME_MODEL", "").strip()
STALE_MINUTES = max(1, float(os.getenv("MARITIME_STALE_MINUTES", "10")))
GAP_MINUTES = max(1, float(os.getenv("MARITIME_SENSOR_GAP_MINUTES", "120")))
ROW_LIMIT = 30000
LOG = logging.getLogger("maritime.ui")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")


class UserError(Exception):
    """사용자에게 표시할 수 있는 오류."""


def esc(value):
    return html.escape(str(value if value is not None else "—"), quote=True)


def utc_now():
    return datetime.now(UTC)


def parse_utc(value):
    if value is None or str(value).strip() == "":
        raise UserError("UTC 시작·종료 시각을 모두 입력해 주세요.")
    try:
        stamp = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        return stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)
    except (ValueError, TypeError) as exc:
        raise UserError("시각 형식: YYYY-MM-DD HH:MM:SS (UTC).") from exc


def utc_text(value):
    return parse_utc(value).strftime("%Y-%m-%d %H:%M:%S")


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError):
        return None


def fmt(value, digits=1):
    n = number(value)
    return "—" if n is None else f"{n:,.{digits}f}"


def json_dump(value):
    def fallback(obj):
        if isinstance(obj, (datetime, Path)):
            return str(obj)
        if hasattr(obj, "item"):
            return obj.item()
        raise TypeError(f"JSON으로 저장할 수 없는 반환 타입: {type(obj).__name__}")

    return json.dumps(value, ensure_ascii=False, default=fallback, allow_nan=False)


@contextmanager
def read_db():
    if not DB_PATH.is_file():
        raise UserError("운항 DB를 찾을 수 없습니다. DB 연결 설정을 확인해 주세요.")
    conn = sqlite3.connect(DB_PATH.as_uri() + "?mode=ro", uri=True, timeout=3)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=3000")
        yield conn
    finally:
        conn.close()


def vessels():
    with read_db() as conn:
        return [
            dict(row)
            for row in conn.execute("SELECT * FROM vessel_particulars ORDER BY ship_name, ship_id")
        ]


def selected_vessel(ship_id):
    if not ship_id:
        raise UserError("먼저 대상 선박을 선택해 주세요.")
    with read_db() as conn:
        row = conn.execute("SELECT * FROM vessel_particulars WHERE ship_id=?", (ship_id,)).fetchone()
        if row is None:
            raise UserError("선택한 선박이 DB에 없습니다. 선박 목록을 갱신해 주세요.")
        return dict(row)


def voyages(ship_id):
    if not ship_id:
        return []
    with read_db() as conn:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM voyage_summary WHERE ship_id=? ORDER BY departure_time DESC",
                (ship_id,),
            )
        ]


def _sample_values_valid(sample):
    return not any(
        number(sample.get(field)) is None or number(sample.get(field)) < 0
        for field in ("sog", "me_rpm", "me_power_kw", "foc_vlsfo_flow_t_h")
    )


def latest_telemetry(ship_id, start=None, end=None):
    clauses = ["ship_id=?"]
    params = [ship_id]
    if start is not None and str(start).strip() != "":
        clauses.append(f"{TELEMETRY_TIME}>=?")
        params.append(microseconds(parse_utc(start)))
    if end is not None and str(end).strip() != "":
        clauses.append(f"{TELEMETRY_TIME}<=?")
        params.append(microseconds(parse_utc(end)))
    where_sql = " AND ".join(clauses)
    with read_db() as conn:
        candidates = conn.execute(
            f"""SELECT * FROM telemetry_timeseries WHERE {where_sql}
            ORDER BY {TELEMETRY_TIME} DESC, timestamp_utc DESC LIMIT 32""",
            params,
        ).fetchall()
        if not candidates:
            return None
        first_sample = dict(candidates[0])
        if first_sample.get("time_basis") == "DISPLAY_OFFSET":
            return first_sample
        fallback = None
        for idx, row in enumerate(candidates):
            sample = dict(row)
            tk = microseconds(parse_utc(sample["timestamp_utc"]))
            duplicates = conn.execute(
                f"SELECT COUNT(*) FROM telemetry_timeseries WHERE ship_id=? AND {TELEMETRY_TIME}=?",
                (ship_id, tk),
            ).fetchone()[0]
            bad = (
                duplicates > 1
                or sample.get("data_quality_flag") != 0
                or not _sample_values_valid(sample)
            )
            if not bad:
                return sample
            if idx == 0:
                # UI 내부 표시용 복사본의 플래그만 변경하며 원본 DB는 수정하지 않는다.
                sample["data_quality_flag"] = 1
                fallback = sample
        return fallback


def validated_context(ship_id, voyage_id, start, end, *, analysis_profile=None):
    ship = selected_vessel(ship_id)
    start_dt, end_dt = parse_utc(start), parse_utc(end)
    if start_dt >= end_dt:
        raise UserError("종료 시각은 시작 시각보다 뒤여야 합니다.")
    if ship.get("time_basis") == "DISPLAY_OFFSET":
        try:
            fuelcast_backend().validate_period(DB_PATH, ship_id, start, end)
        except ValueError as exc:
            raise UserError(str(exc)) from exc
    voyage = None
    if voyage_id:
        with read_db() as conn:
            row = conn.execute(
                "SELECT * FROM voyage_summary WHERE voyage_id=? AND ship_id=?",
                (voyage_id, ship_id),
            ).fetchone()
            if not row:
                raise UserError("선박과 항차의 연결이 일치하지 않습니다.")
            voyage = dict(row)
        if start_dt < parse_utc(voyage["departure_time"]):
            raise UserError("집계 시작 시각이 항차 출항 시각보다 이릅니다.")
        if voyage.get("arrival_time") and end_dt > parse_utc(voyage["arrival_time"]):
            raise UserError("집계 종료 시각이 항차 입항 시각보다 늦습니다.")
    context = {
        "ship_id": ship_id,
        "voyage_id": voyage_id or None,
        "start_time": utc_text(start_dt),
        "end_time": utc_text(end_dt),
        "vessel": ship,
        "voyage": voyage,
    }
    if ship.get("time_basis") == "DISPLAY_OFFSET":
        engine = fuelcast_backend()
        p = engine.normalize_profile(analysis_profile) if analysis_profile is not None else engine.load_profile(DB_PATH)
        context.update(data_adapter="fuelcast", analysis_profile=p, analysis_profile_id=engine.profile_id(p))
    return context


def context_key(ship_id, voyage_id, start, end):
    def normalized(value):
        try:
            return utc_text(value)
        except UserError:
            return str(value or "")

    return (ship_id or "", voyage_id or "", normalized(start), normalized(end))


def freshness(sample):
    if not sample:
        return "NO DATA", "muted", "수신된 계측값 없음"
    if sample.get("time_basis") == "DISPLAY_OFFSET":
        return "PUBLIC REPLAY", "ok", "FuelCast 공개 실측자료 · 표시용 날짜 사용 · 실시간 계측이 아닙니다"
    if sample.get("is_simulated") == 1:
        return "SIMULATION", "warn", "시뮬레이션 데이터 · 실제 선박 계측값이 아닙니다"
    if "data_source" in sample and (
        sample.get("is_simulated") is None or sample.get("data_source") in ("unknown", "legacy_unverified")
    ):
        return "UNVERIFIED", "warn", "실측 여부 또는 데이터 출처 미확인 · 원본을 확인하세요"
    try:
        age = (utc_now() - parse_utc(sample["timestamp_utc"])).total_seconds() / 60
        if age < -1:
            return "CLOCK ERROR", "danger", "계측 시각이 서버 UTC보다 미래입니다"
        if sample.get("data_quality_flag", 0) not in (0, None):
            return "QUALITY FLAG", "warn", "센서 품질 플래그 확인 필요"
        if age > STALE_MINUTES:
            return "STALE", "warn", f"오래된 데이터 · 마지막 수신 {age / 60:,.1f}시간 전"
        return "RECENT", "ok", f"최근 수신 · {max(age, 0):.1f}분 전"
    except UserError:
        return "TIME ERROR", "danger", "계측 시각을 해석할 수 없습니다"


def pill(label, tone="muted"):
    return f'<span class="pill {tone}"><i></i>{esc(label)}</span>'


MARK = """<svg width="32" height="32" viewBox="0 0 32 32" fill="none" aria-hidden="true">
<path d="M16 2L29 9.5V22.5L16 30L3 22.5V9.5L16 2Z" stroke="currentColor" stroke-width="1.5"/>
<path d="M10 21L16 8L22 21M12 17H20M8 24H24" stroke="currentColor" stroke-width="1.5"/></svg>"""


def masthead(ship=None, sample=None):
    name = ship.get("ship_name", ship.get("ship_id")) if ship else "선박 선택 대기"
    detail = " · ".join(str(v) for v in ((ship or {}).get("ship_id"), (ship or {}).get("ship_type")) if v)
    label, tone, _ = freshness(sample)
    if not sample and (ship or {}).get("is_simulated") == 1:
        label, tone = "SIMULATION", "warn"
    return (
        f'<header class="masthead"><div class="brand"><div class="brand-mark">{MARK}</div>'
        f'<div><div class="brand-title">MaritimeOps<span> / 선원 업무지원</span></div>'
        f'<div class="brand-sub">VESSEL OPERATIONS WORKSPACE</div></div></div>'
        f'<div class="vessel-head"><strong>{esc(name)}</strong>'
        f"<small>{esc(detail or '운항 DB에서 선박을 선택하세요')}</small></div>"
        f'<div class="mast-right">{pill(label, tone)}'
        f"<span class=\"utc-label\">{'표시용 UTC' if (ship or {}).get('time_basis') == 'DISPLAY_OFFSET' else 'UTC 기준'}</span>"
        f"</div></header>"
    )


def banner(text, tone="muted"):
    return f'<div class="notice {tone}"><span class="notice-dot"></span><div>{esc(text)}</div></div>'


def metric_cards(sample=None):
    sample = sample or {}
    bad = sample.get("data_quality_flag", 0) not in (0, None)
    source_label = (
        "시뮬레이션"
        if sample.get("is_simulated") == 1
        else "출처 확인 필요"
        if "data_source" in sample and sample.get("is_simulated") is None
        else "계측값"
    )
    cells = [
        ("대지속력", "SPEED OVER GROUND", sample.get("sog"), "kn", "01"),
        ("주기관 회전수", "MAIN ENGINE", sample.get("me_rpm"), "rpm", "02"),
        ("주기관 출력", "ENGINE POWER", sample.get("me_power_kw"), "kW", "03"),
        ("연료 유량 · VLSFO", "FUEL FLOW", sample.get("foc_vlsfo_flow_t_h"), "t/h", "04"),
    ]
    replay = sample.get("time_basis") == "DISPLAY_OFFSET"
    if replay:
        bad = False  # 원본 결측은 항목별로 표시하며 정상 연료값까지 숨기지 않는다.
        source_label = "구간 내 마지막 원본"
        cells = [
            ("대지속력", "SPEED OVER GROUND", sample.get("sog"), "kn", "01"),
            ("발전기 1 회전수", "GENERATOR 1 RPM", sample.get("generator1_rpm"), "rpm", "02"),
            ("발전기 총출력", "TOTAL ENGINE POWER", sample.get("total_engine_power_kw"), "kW", "03"),
            ("총연료 유량", "TOTAL FUEL FLOW", sample.get("total_fuel_flow_t_h"), "t/h", "04"),
        ]
    content = []
    for title, sub, value, unit, index in cells:
        content.append(
            f'<article class="metric"><div class="metric-top"><span>{title}</span><small>{index}</small></div>'
            f'<div class="metric-value">{fmt(None if bad else value, 0 if unit == "kW" else 2 if unit == "t/h" else 1)}'
            f"<em>{unit}</em></div>"
            f'<div class="metric-foot">{sub}<span>'
            f"{'품질 확인 필요' if bad else source_label if number(value) is not None else '데이터 없음'}"
            f"</span></div></article>"
        )
    return '<div class="metric-grid">' + "".join(content) + "</div>"


def empty_plot(message="표시할 계측 데이터가 없습니다"):
    fig = go.Figure()
    fig.add_annotation(
        text=message,
        x=0.5,
        y=0.5,
        xref="paper",
        yref="paper",
        showarrow=False,
        font=dict(color="#8195a7", size=14),
    )
    fig.update_layout(
        template="plotly_dark",
        paper_bgcolor="#111e2b",
        plot_bgcolor="#111e2b",
        height=330,
        margin=dict(l=40, r=25, t=25, b=35),
        xaxis=dict(visible=False),
        yaxis=dict(visible=False),
    )
    return fig


def telemetry_plot(ship_id, hours=24, start=None, end=None):
    latest = latest_telemetry(ship_id, start, end)
    if not latest:
        return empty_plot(), 0, False
    end_dt = parse_utc(end or latest["timestamp_utc"])
    start_dt = parse_utc(start) if start else end_dt - timedelta(hours=int(hours))
    with read_db() as conn:
        rows = conn.execute(
            f"""SELECT * FROM telemetry_timeseries
            WHERE ship_id=? AND {TELEMETRY_TIME} BETWEEN ? AND ?
            ORDER BY {TELEMETRY_TIME}, timestamp_utc LIMIT ?""",
            (ship_id, microseconds(start_dt), microseconds(end_dt), ROW_LIMIT + 1),
        ).fetchall()
    if len(rows) > ROW_LIMIT:
        raise UserError("차트 조회량 한도를 초과했습니다. 더 짧은 표시 구간을 선택해 주세요.")
    x, speed, fuel, lsmgo, lng = [], [], [], [], []
    has_lsmgo = has_lng = False
    previous = None
    gap = False
    for raw_row in rows:
        row = dict(raw_row)
        stamp = parse_utc(row["timestamp_utc"])
        if previous is not None and (stamp - previous).total_seconds() >= GAP_MINUTES * 60:
            x.append(previous + timedelta(seconds=1))
            speed.append(None)
            fuel.append(None)
            lsmgo.append(None)
            lng.append(None)
            gap = True
        good = row.get("data_quality_flag") in (0, None)
        x.append(stamp)
        speed.append(number(row.get("sog")) if good else None)
        fuel.append(number(row.get("foc_vlsfo_flow_t_h")) if good else None)
        v_lsmgo = number(row.get("foc_lsmgo_flow_t_h")) if good else None
        v_lng = number(row.get("foc_lng_flow_t_h")) if good else None
        if v_lsmgo:
            has_lsmgo = True
        if v_lng:
            has_lng = True
        lsmgo.append(v_lsmgo)
        lng.append(v_lng)
        previous = stamp
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.14)
    fig.add_trace(
        go.Scatter(
            x=x,
            y=speed,
            name="대지속력 · kn",
            mode="lines",
            line=dict(color="#60d6c3", width=2),
            connectgaps=False,
        ),
        row=1,
        col=1,
    )
    fig.add_trace(
        go.Scatter(
            x=x,
            y=fuel,
            name="VLSFO · t/h",
            mode="lines",
            line=dict(color="#8caef0", width=2),
            connectgaps=False,
        ),
        row=2,
        col=1,
    )
    if has_lsmgo:
        fig.add_trace(
            go.Scatter(
                x=x,
                y=lsmgo,
                name="LSMGO · t/h",
                mode="lines",
                line=dict(color="#e6c17d", width=1.8),
                connectgaps=False,
            ),
            row=2,
            col=1,
        )
    if has_lng:
        fig.add_trace(
            go.Scatter(
                x=x,
                y=lng,
                name="LNG · t/h",
                mode="lines",
                line=dict(color="#c79bf2", width=1.8),
                connectgaps=False,
            ),
            row=2,
            col=1,
        )
    fig.update_layout(
        template="plotly_dark",
        paper_bgcolor="#111e2b",
        plot_bgcolor="#111e2b",
        height=365,
        font=dict(family="Segoe UI, Malgun Gothic, sans-serif", color="#aebdca"),
        margin=dict(l=50, r=22, t=32, b=40),
        hovermode="x unified",
        legend=dict(orientation="h", y=1.12, x=0, font=dict(size=11)),
    )
    fig.update_xaxes(gridcolor="#223344", tickformat="%m/%d %H:%M", title_text="UTC", row=2)
    fig.update_yaxes(gridcolor="#223344", zeroline=False)
    fig.update_yaxes(title_text="kn", row=1, col=1)
    fig.update_yaxes(title_text="t/h", row=2, col=1)
    return fig, len(rows), gap


def overview(ship_id, hours, start=None, end=None):
    try:
        ship = selected_vessel(ship_id)
        sample = latest_telemetry(ship_id, start, end)
        label, tone, description = freshness(sample)
        chart, count, gap = telemetry_plot(ship_id, hours, start, end)
        when = utc_text(sample["timestamp_utc"]) + " UTC" if sample else "—"
        position = "—"
        if sample and number(sample.get("latitude")) is not None and number(sample.get("longitude")) is not None:
            position = f"{fmt(sample['latitude'], 5)}°, {fmt(sample['longitude'], 5)}°"
        summary = (
            f'<div class="snapshot"><div><label>마지막 계측 시각</label><strong>{esc(when)}</strong></div>'
            f'<div><label>최신성</label>{pill(label, tone)}</div>'
            f'<div><label>선위 · 위도 / 경도</label><strong>{esc(position)}</strong></div></div>'
        )
        if start and end:
            tail = f"{utc_text(start)} ~ {utc_text(end)} UTC · {count:,}개 표본"
        else:
            tail = f"마지막 계측 시각까지 {hours}시간 · {count:,}개 표본 · UTC"
        if gap:
            tail += " · 장기 결측 구간은 선을 연결하지 않음"
        return (masthead(ship, sample), metric_cards(sample), banner(description, tone), summary, chart, tail)
    except (UserError, sqlite3.Error) as exc:
        text = str(exc) if isinstance(exc, UserError) else "운항 DB 스키마 또는 연결을 확인해 주세요."
        LOG.info("overview unavailable: %s", exc)
        return masthead(), metric_cards(), banner(text, "warn"), "", empty_plot(), "계측 데이터 대기"


def fuelcast_backend():
    try:
        return importlib.import_module("src.fuelcast_engine")
    except ImportError as exc:
        raise UserError("src/fuelcast_engine.py 파일을 함께 복사해 주세요.") from exc


def plain_table(frame, label):
    heads = "".join(f"<th>{esc(c)}</th>" for c in frame.columns)
    rows = "".join(
        "<tr>" + "".join(f"<td>{esc(v)}</td>" for v in values) + "</tr>"
        for values in frame.itertuples(index=False, name=None)
    )
    return f'<div class="table-scroll"><table aria-label="{esc(label)}"><thead><tr>{heads}</tr></thead><tbody>{rows}</tbody></table></div>'


def available_period(ship_id):
    with read_db() as conn:
        row = conn.execute(
            "SELECT MIN(timestamp_utc),MAX(timestamp_utc) FROM telemetry_timeseries WHERE ship_id=?",
            (ship_id,),
        ).fetchone()
    return (parse_utc(row[0]), parse_utc(row[1])) if row and row[0] and row[1] else (None, None)


def preset_period(ship_id, preset):
    try:
        a, b = available_period(ship_id)
        if a is None:
            return "", ""
        if selected_vessel(ship_id).get("time_basis") == "DISPLAY_OFFSET":
            info = fuelcast_backend().metadata(DB_PATH)
            if preset == "전체 기간":
                return info["default_start_time"], info["default_end_time"]
            if preset != "원본 전체 기록":
                b = parse_utc(info["default_end_time"])
        hours = {"최근 24시간": 24, "최근 7일": 168, "최근 30일": 720}.get(preset)
        if hours:
            a = max(a, b - timedelta(hours=hours))
        return utc_text(a), utc_text(b)
    except (UserError, sqlite3.Error):
        return "", ""


def _resample_fuelcast_rows(rows, chosen):
    """pandas 유무와 무관하게 5분/1시간/1일 평균 시계열을 생성한다."""
    if pd is not None:
        frame = pd.DataFrame(rows)
        frame["timestamp_utc"] = pd.to_datetime(frame["timestamp_utc"])
        frame = frame.set_index("timestamp_utc")
        points = frame[["sog_ms", "total_fuel_kg_s", "total_engine_power_w"]].copy()
        points["sog_ms"] *= 3600 / 1852
        points["total_fuel_kg_s"] *= 3.6
        points["total_engine_power_w"] /= 1000
        rule = {"5분": "5min", "1시간": "1h", "1일": "1D"}[chosen]
        if chosen == "1일":
            points = points.resample(rule).mean()
        else:
            points = points.resample(rule, origin=frame.index[0]).mean()
        return list(points.index), {
            "sog_ms": list(points["sog_ms"]),
            "total_fuel_kg_s": list(points["total_fuel_kg_s"]),
            "total_engine_power_w": list(points["total_engine_power_w"]),
        }

    origin = parse_utc(rows[0]["timestamp_utc"])
    buckets = {}
    scales = {"sog_ms": 3600 / 1852, "total_fuel_kg_s": 3.6, "total_engine_power_w": 0.001}
    step = 300 if chosen == "5분" else 3600
    for r in rows:
        dt = parse_utc(r["timestamp_utc"])
        if chosen == "1일":
            b_dt = dt.replace(hour=0, minute=0, second=0, microsecond=0)
        else:
            idx = int((dt - origin).total_seconds() // step)
            b_dt = origin + timedelta(seconds=idx * step)
        slot = buckets.setdefault(b_dt, {"sog_ms": [], "total_fuel_kg_s": [], "total_engine_power_w": []})
        for field, factor in scales.items():
            val = number(r.get(field))
            if val is not None:
                slot[field].append(val * factor)
    xs = sorted(buckets)
    series = {k: [] for k in scales}
    for x in xs:
        slot = buckets[x]
        for k in scales:
            vals = slot[k]
            series[k].append((sum(vals) / len(vals)) if vals else None)
    return [x.replace(tzinfo=None) for x in xs], series


def period_dashboard(ship_id, start, end, interval="자동"):
    try:
        context = validated_context(ship_id, None, start, end)
        if context["vessel"].get("time_basis") != "DISPLAY_OFFSET":
            return (*overview(ship_id, 24, start, end), "")
        engine = fuelcast_backend()
        rows = engine.rows_for_period(DB_PATH, start, end)
        result = engine.calculate_period(DB_PATH, ship_id, start, end, context["analysis_profile"])
        # 원본의 숫자 index를 보존하며 값이 없는 항목은 그대로 결측으로 그린다.
        if not rows:
            chart = empty_plot("선택 구간 안에 원본 표본이 없습니다. 집계 경계는 인접 표본으로 보간합니다.")
            sample = {"time_basis": "DISPLAY_OFFSET"}
        else:
            last = rows[-1]
            sample = {
                "timestamp_utc": last["timestamp_utc"],
                "time_basis": "DISPLAY_OFFSET",
                "sog": None if last["sog_ms"] is None else last["sog_ms"] * 3600 / 1852,
                "total_fuel_flow_t_h": None if last["total_fuel_kg_s"] is None else last["total_fuel_kg_s"] * 3.6,
                "total_engine_power_kw": (
                    None if last["total_engine_power_w"] is None else last["total_engine_power_w"] / 1000
                ),
                "generator1_rpm": last["generator1_rpm"],
            }
            chosen = interval
            if chosen == "자동":
                chosen = "5분" if len(rows) <= 2500 else "1시간" if len(rows) <= 50000 else "1일"
            if chosen == "5분" and len(rows) > 4000:
                raise UserError(
                    "5분 원본 표시는 4,000개 표본까지 지원합니다. 기간을 줄이거나 1시간·1일을 선택해 주세요."
                )
            x_index, series_map = _resample_fuelcast_rows(rows, chosen)
            chart = make_subplots(rows=3, cols=1, shared_xaxes=True, vertical_spacing=0.10)
            for row_no, (field, name, unit, color) in enumerate(
                [
                    ("sog_ms", "대지속력", "kn", "#60d6c3"),
                    ("total_fuel_kg_s", "총연료 유량", "t/h", "#8caef0"),
                    ("total_engine_power_w", "발전기 총출력", "kW", "#e6c17d"),
                ],
                1,
            ):
                chart.add_trace(
                    go.Scatter(
                        x=x_index,
                        y=series_map[field],
                        name=name,
                        mode="lines",
                        connectgaps=False,
                        line=dict(color=color, width=1.7),
                    ),
                    row=row_no,
                    col=1,
                )
                chart.update_yaxes(title_text=unit, gridcolor="#223344", row=row_no, col=1)
            chart.update_layout(
                template="plotly_dark",
                paper_bgcolor="#111e2b",
                plot_bgcolor="#111e2b",
                height=460,
                font=dict(color="#aebdca"),
                margin=dict(l=55, r=20, t=35, b=45),
                legend=dict(orientation="h", y=1.10),
                hovermode="x unified",
            )
            chart.update_xaxes(title_text="표시용 날짜 · 실제 운항일 비공개", row=3, col=1)
        summary = (
            f'<div class="snapshot"><div><label>선택 기간 총연료</label>'
            f"<strong>{fmt(result['total_fuel_mt'], 3)} t</strong></div>"
            f'<div><label>SOG 적분 거리</label><strong>{fmt(result["total_distance_nm"], 2)} nm</strong></div>'
            f'<div><label>유효율 · 연료 / 속력</label>'
            f"<strong>{fmt(result['fuel_coverage_percent'], 1)}% / {fmt(result['distance_coverage_percent'], 1)}%</strong>"
            f"</div></div>"
        )
        summary += (
            f'<div class="snapshot"><div><label>연료 기반 CO₂</label>'
            f"<strong>{fmt(result['co2_emissions_mt'], 2)} tCO₂</strong></div>"
            f'<div><label>기간 CII · 참고등급</label>'
            f"<strong>{fmt(result['attained_cii'], 4)} · {esc(result['cii_rating'] or '미산출')}</strong></div>"
            f'<div><label>CII 공통 유효율</label><strong>{fmt(result["cii_coverage_percent"], 1)}%</strong></div></div>'
        )
        days = engine.daily_totals(DB_PATH, ship_id, start, end, context["analysis_profile"])
        daily = _make_frame(
            [
                {
                    "표시용 날짜": r["display_date"],
                    "연료 t": fmt(r["fuel_t"], 3),
                    "거리 nm": fmt(r["distance_nm"], 2),
                    "CO₂ t": fmt(r["co2_t"], 3),
                    "기간 CII": fmt(r["cii"], 4),
                    "참고등급": r["cii_grade"] or "미산출",
                    "CII 유효율 %": fmt(r["cii_coverage_percent"], 1),
                }
                for r in days
            ]
        )
        note = (
            f"공개 실측자료 · 표시용 기준일 {result['display_origin_utc']} UTC · "
            f"CII/ETS 비교연도 {result['cii_reference_year']} · RM 계수와 항로는 계산 기준의 가정 적용"
        )
        caption = (
            f"{utc_text(start)} ~ {utc_text(end)} · 원본 {len(rows):,}행 · 그래프는 선택 간격의 유효 표본 평균. "
            "연료·거리는 평균 그래프와 별도로 원본 5분 표본을 적분합니다."
        )
        return (
            masthead(context["vessel"], sample),
            metric_cards(sample),
            banner(note, "ok"),
            summary,
            chart,
            caption,
            plain_table(daily, "표시용 날짜별 운항 실적"),
        )
    except (UserError, ValueError, sqlite3.Error) as exc:
        LOG.info("period dashboard unavailable: %s", exc)
        return masthead(), metric_cards(), banner(str(exc), "warn"), "", empty_plot(), "기간을 확인해 주세요.", ""


def download_period_csv(ship_id, start, end):
    try:
        context = validated_context(ship_id, None, start, end)
        if context["vessel"].get("time_basis") != "DISPLAY_OFFSET":
            raise UserError("이 CSV 내보내기는 FuelCast 공개자료에 적용됩니다.")
        return (
            fuelcast_backend().export_csv(
                DB_PATH, ship_id, start, end, OUTPUT_DIR / "exports", context["analysis_profile"]
            ),
            banner("선택 기간 CSV 생성 완료 · 원본 순번·연료별 유량·CO₂·설정 식별자 포함", "ok"),
        )
    except (UserError, ValueError, sqlite3.Error) as exc:
        return None, banner(str(exc), "warn")


def analysis_defaults():
    try:
        return fuelcast_backend().load_profile(DB_PATH)
    except (ValueError, OSError, ImportError):
        return {
            "reference_year": 2025,
            "gt": 70000,
            "cf_dm": 3.206,
            "cf_rm180": 3.114,
            "cf_rm380": 3.114,
            "ets_scope_fraction": 0.5,
            "eua_price_eur": None,
            "eexi_attained": None,
            "eexi_required": None,
            "eexi_source_ref": "",
        }


def supplement_fields(ship_id, start, end):
    try:
        if selected_vessel(ship_id).get("time_basis") != "DISPLAY_OFFSET":
            raise UserError("운영 자료")
        p = fuelcast_backend().load_profile(DB_PATH)
        item = p["period_inputs"].get(fuelcast_backend().period_key(utc_text(start), utc_text(end)), {})
        return (
            item.get("transport_work"),
            item.get("transport_unit", "passenger·nm"),
            item.get("ch4_mt"),
            item.get("n2o_mt"),
            item.get("departure_port", ""),
            item.get("arrival_port", ""),
            item.get("source_ref", ""),
        )
    except (UserError, ValueError, sqlite3.Error):
        return None, "passenger·nm", None, None, "", "", ""


def save_analysis_settings(
    ship_id,
    start,
    end,
    year,
    gt,
    cf_dm,
    cf180,
    cf380,
    scope,
    price,
    work,
    work_unit,
    ch4,
    n2o,
    departure,
    arrival,
    extra_source,
    eexi,
    eexi_required,
    eexi_source,
):
    try:
        context = validated_context(ship_id, None, start, end)
        if context["vessel"].get("time_basis") != "DISPLAY_OFFSET":
            raise UserError("이 설정은 FuelCast 공개자료용입니다.")
        engine = fuelcast_backend()
        p = engine.load_profile(DB_PATH)
        p.update(
            reference_year=year,
            gt=gt,
            cf_dm=cf_dm,
            cf_rm180=cf180,
            cf_rm380=cf380,
            ets_scope_fraction=float(str(scope).split("%")[0]) / 100,
            eua_price_eur=price,
            eexi_attained=eexi,
            eexi_required=eexi_required,
            eexi_source_ref=(eexi_source or "").strip(),
            fuel_mapping_basis=(
                f"분석 설정: DM CF={cf_dm}, RM 180 CF={cf180}, RM 380 CF={cf380}. "
                "공개 원본 연료 표기에 적용한 비교용 매핑."
            ),
            ets_scope_basis=(
                f"분석 가정: 대상 배출량 비율 {str(scope).split('%')[0]}%. 실제 항로 자동 판정 아님."
            ),
        )
        p["period_inputs"][engine.period_key(context["start_time"], context["end_time"])] = dict(
            transport_work=work,
            transport_unit=work_unit,
            ch4_mt=ch4,
            n2o_mt=n2o,
            departure_port=(departure or "").strip(),
            arrival_port=(arrival or "").strip(),
            source_ref=(extra_source or "").strip(),
        )
        saved = engine.save_profile(DB_PATH, p)
        return banner(
            "계산 기준 저장 완료 · 이후 작업은 이 조건을 고정하여 사용합니다. 설정 ID " + engine.profile_id(saved)[:12],
            "ok",
        )
    except (ValueError, UserError, sqlite3.Error, OSError) as exc:
        return banner(str(exc), "warn")


# 엔진은 앱 시작 시가 아니라 실제 작업 시 초기화한다.
# 백엔드 미제공 상태에서도 화면을 열고 진단할 수 있다.
class BackendRegistry:
    SPECS = {
        "tool": ("src.tool_engine", "MaritimeToolEngine"),
        "rag": ("src.rag_engine", "TableAwareRAGEngine"),
        "router": ("src.router", "IntentRouterEngine"),
        "report": ("src.report_builder", "WordReportBuilder"),
    }

    def __init__(self):
        self.instances = {}
        self.lock = threading.RLock()

    def get(self, name):
        with self.lock:
            if name in self.instances:
                return self.instances[name]
            module, class_name = self.SPECS[name]
            try:
                cls = getattr(importlib.import_module(module), class_name)
                parameters = inspect.signature(cls).parameters
                kwargs = {}
                if name == "tool":
                    if "db_path" not in parameters:
                        raise UserError("운항 엔진 생성자에 db_path 인자가 필요합니다. 다음 코드 검토에서 연결해 주세요.")
                    kwargs["db_path"] = str(DB_PATH)
                if name == "rag" and "include_review_required" in parameters:
                    kwargs["include_review_required"] = os.getenv("MARITIME_INCLUDE_REVIEW_REQUIRED", "1") != "0"
                if name == "router":
                    if "ollama_url" in parameters:
                        kwargs["ollama_url"] = OLLAMA_URL
                    if "num_ctx" in parameters:
                        kwargs["num_ctx"] = int(os.getenv("MARITIME_LLM_NUM_CTX", "12288"))
                if name == "report":
                    if "output_dir" not in parameters:
                        raise UserError("보고서 엔진 생성자에 output_dir 인자가 필요합니다.")
                    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
                    kwargs["output_dir"] = str(OUTPUT_DIR)
                instance = cls(**kwargs)
                if name == "router" and MODEL:
                    for field in ("model", "model_name"):
                        if hasattr(instance, field):
                            setattr(instance, field, MODEL)
                if name == "router" and hasattr(instance, "ollama_url"):
                    instance.ollama_url = OLLAMA_URL
                self.instances[name] = instance
                return instance
            except UserError:
                raise
            except (ImportError, AttributeError) as exc:
                raise UserError(f"{module}의 {class_name}을 사용할 수 없습니다. 백엔드 파일·의존성을 확인해 주세요.") from exc


BACKENDS = BackendRegistry()


def local_ollama_url():
    parsed = urlsplit(OLLAMA_URL)
    if parsed.scheme not in ("http", "https") or parsed.username or parsed.password:
        raise UserError("Ollama 주소 형식을 확인해 주세요.")
    try:
        local = parsed.hostname == "localhost" or ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        local = False
    if not local:
        raise UserError("이 UI의 추론 서버는 같은 컴퓨터의 localhost/loopback 주소만 허용합니다.")
    return OLLAMA_URL


def diagnostics():
    cards = []
    try:
        with read_db() as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            conn.execute("SELECT ship_id FROM vessel_particulars LIMIT 1")
            cards.append(("운항 데이터베이스", f"READ ONLY · {mode.upper()}", "ok"))
    except (UserError, sqlite3.Error):
        cards.append(("운항 데이터베이스", "연결 확인 필요", "warn"))
    try:
        # Proxy 환경변수를 우회하고 로컬 엔드포인트만 확인한다.
        opener = build_opener(ProxyHandler({}))
        with opener.open(local_ollama_url() + "/api/tags", timeout=2) as response:
            models = json.loads(response.read(2 * 1024 * 1024)).get("models", [])
            installed = [str(m.get("name") or m.get("model")) for m in models if isinstance(m, dict) and (m.get("name") or m.get("model"))]
            installed_cf = {m.casefold() for m in installed}
            configured = MODEL if not MODEL or ":" in MODEL else MODEL + ":latest"
            if configured and configured.casefold() not in installed_cf:
                cards.append(("로컬 추론 서버", "연결됨 · 지정 모델 미설치", "warn"))
            elif not installed:
                cards.append(("로컬 추론 서버", "연결됨 · 설치 모델 없음", "warn"))
            else:
                cards.append(("로컬 추론 서버", "연결됨 · " + (MODEL or f"모델 {len(installed)}개"), "ok"))
    except Exception:
        cards.append(("로컬 추론 서버", "연결 확인 필요", "warn"))
    for key, title in (("rag", "규정 검색 엔진"), ("report", "보고서 생성 엔진")):
        if key in BACKENDS.instances:
            cards.append((title, "초기화됨 · 작업 결과로 검증", "ok"))
        else:
            module = BACKENDS.SPECS[key][0]
            try:
                available = importlib.util.find_spec(module) is not None
            except (ModuleNotFoundError, ValueError):
                available = False
            cards.append((title, "모듈 있음 · 초기화 대기" if available else "백엔드 연결 대기", "muted" if available else "warn"))
    output = '<div class="service-grid">'
    for title, status, tone in cards:
        output += f'<div class="service"><label>{esc(title)}</label>{pill(status, tone)}</div>'
    return output + "</div>" + banner("외부 공유 링크 꺼짐 · 인터넷 차단 여부는 화면에서 자동 인증하지 않습니다.")


def _try_lock_file(stream):
    stream.seek(0)
    if stream.read(1) == b"":
        stream.write(b"0")
        stream.flush()
    stream.seek(0)
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_file(stream):
    try:
        stream.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


class _WorkerLease:
    """OS 파일 잠금으로 살아 있는 JobStore 워커를 식별한다."""

    def __init__(self, path: Path, worker_id: int, stream):
        self.path = path
        self.worker = worker_id
        self._stream = stream

    def close(self):
        if self._stream is not None:
            _unlock_file(self._stream)
            try:
                self._stream.close()
            except OSError:
                pass
            self._stream = None

    def __del__(self):
        self.close()


def _acquire_worker_lease(db_path: Path):
    live_workers = set()
    chosen_lease = None
    existing_ids = set()
    for candidate in db_path.parent.glob(db_path.name + ".worker-*"):
        suffix = candidate.name[len(db_path.name) + len(".worker-") :]
        if suffix.isdigit() and int(suffix) > 0:
            existing_ids.add(int(suffix))
    max_probe = max([64, *existing_ids]) + 2
    for worker_id in range(1, max_probe + 1):
        lock_path = db_path.with_name(f"{db_path.name}.worker-{worker_id}")
        if chosen_lease is not None and worker_id not in existing_ids:
            continue
        stream = lock_path.open("a+b")
        try:
            _try_lock_file(stream)
        except OSError:
            stream.close()
            live_workers.add(worker_id)
            continue
        if chosen_lease is None:
            chosen_lease = _WorkerLease(lock_path, worker_id, stream)
            live_workers.add(worker_id)
        else:
            _unlock_file(stream)
            stream.close()
    if chosen_lease is None:
        raise RuntimeError("사용 가능한 UI 작업 워커 슬롯을 확보하지 못했습니다.")
    return chosen_lease, live_workers


class JobStore:
    """백그라운드 작업과 결과를 별도 SQLite에 영속 기록한다."""

    def __init__(self, path):
        path = Path(path).resolve()
        if path == DB_PATH:
            raise RuntimeError("UI 작업 DB와 운항 DB는 서로 다른 파일이어야 합니다.")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.lease, live_workers = _acquire_worker_lease(path)
        self.worker = self.lease.worker
        try:
            with self.connect() as conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS ui_jobs(
                      id TEXT PRIMARY KEY, owner TEXT NOT NULL, kind TEXT NOT NULL,
                      state TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL,
                      payload TEXT NOT NULL, result TEXT, message TEXT NOT NULL DEFAULT '',
                      worker INTEGER);
                    CREATE INDEX IF NOT EXISTS ui_jobs_owner ON ui_jobs(owner, created);
                    CREATE TABLE IF NOT EXISTS ui_audit(
                      id INTEGER PRIMARY KEY, job_id TEXT NOT NULL, timestamp TEXT NOT NULL,
                      event TEXT NOT NULL, detail TEXT NOT NULL);
                    CREATE INDEX IF NOT EXISTS ui_audit_job_event ON ui_audit(job_id, event, id DESC);
                    """
                )
                cols = {r[1] for r in conn.execute("PRAGMA table_info(ui_jobs)")}
                if "worker" not in cols:
                    conn.execute("ALTER TABLE ui_jobs ADD COLUMN worker INTEGER")
                other_live = sorted(w for w in live_workers if w != self.worker)
                if other_live:
                    placeholders = ",".join("?" for _ in other_live)
                    conn.execute(
                        f"""UPDATE ui_jobs SET state='interrupted', message=?
                        WHERE state IN ('running','queued') AND (worker IS NULL OR worker NOT IN ({placeholders}))""",
                        ("서버 재시작으로 중단되었습니다. 다시 요청해 주세요.", *other_live),
                    )
                else:
                    conn.execute(
                        "UPDATE ui_jobs SET state='interrupted', message=? WHERE state IN ('running','queued')",
                        ("서버 재시작으로 중단되었습니다. 다시 요청해 주세요.",),
                    )
                history.initialize(conn)
        except BaseException:
            self.lease.close()
            raise
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="maritime-worker")
        _orig_shutdown = self.executor.shutdown

        def _shutdown_with_lease(*args, **kwargs):
            try:
                return _orig_shutdown(*args, **kwargs)
            finally:
                self.lease.close()

        self.executor.shutdown = _shutdown_with_lease
        self.lock = threading.Lock()
        self.active = 0

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=5)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def audit(self, job_id, event, detail):
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO ui_audit(job_id,timestamp,event,detail)
                SELECT id,?,?,? FROM ui_jobs WHERE id=?""",
                (utc_now().isoformat(), event, json_dump(detail), job_id),
            )

    def submit(
        self,
        owner,
        kind,
        payload,
        *,
        thread_id=None,
        token=None,
        expected_scope=None,
        next_scope=None,
        attach_thread=True,
    ):
        token = token or uuid.uuid4().hex
        with self.lock:
            with self.connect() as conn:
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                thread = None
                if attach_thread:
                    if thread_id:
                        thread = history.get_thread(conn, owner, thread_id)
                        previous = conn.execute(
                            "SELECT job_id FROM chat_turns WHERE thread_id=? AND token=?",
                            (thread_id, token),
                        ).fetchone()
                        if previous:
                            return previous[0]
                        if expected_scope is not None and thread["scope"] != history.selection(expected_scope):
                            raise UserError("다른 창에서 이 대화의 조회 조건을 변경했습니다. 대화를 다시 열어 주세요.")
                    else:
                        thread = history.create(conn, owner, payload["context"])
                        thread_id = thread["id"]
                if self.active >= 4:
                    raise UserError("현재 작업 대기열이 가득 찼습니다. 잠시 후 다시 요청해 주세요.")
                if attach_thread and conn.execute(
                    """SELECT 1 FROM ui_jobs j JOIN chat_turns t ON t.job_id=j.id
                    WHERE t.thread_id=? AND j.state IN ('queued','running')""",
                    (thread_id,),
                ).fetchone():
                    raise UserError("이 대화의 작업이 끝나면 다음 질문을 보낼 수 있습니다.")
                job_id = uuid.uuid4().hex
                now = utc_now().isoformat()
                conn.execute(
                    "INSERT INTO ui_jobs(id,owner,kind,state,created,updated,payload,worker) VALUES(?,?,?,?,?,?,?,?)",
                    (job_id, owner, kind, "queued", now, now, json_dump(payload), self.worker),
                )
                if attach_thread:
                    conn.execute("INSERT INTO chat_turns VALUES(?,?,?)", (job_id, thread_id, token))
                    title = thread["title"]
                    if title == "새 대화":
                        title = history.title_for(payload.get("query") or payload.get("report_type"))
                    scope = history.selection(next_scope if next_scope is not None else payload["context"])
                    conn.execute(
                        "UPDATE chat_threads SET title=?,scope=?,updated=? WHERE id=? AND owner=?",
                        (title, json_dump(scope), now, thread_id, owner),
                    )
            self.active += 1
            self.executor.submit(self.run, job_id, kind, payload)
        return job_id

    def run(self, job_id, kind, payload):
        try:
            self.set_state(job_id, "running", "처리 중")
            self.audit(job_id, "request", payload)
            result = execute_job(job_id, kind, payload)
            self.audit(job_id, "completed", result)
            self.set_state(job_id, "done", "완료", result)
        except Exception as exc:
            LOG.exception("job failed: %s", job_id)
            public_backend_error = type(exc).__name__ in {"RouterError", "RAGError"}
            message = (
                str(exc)
                if isinstance(exc, UserError) or public_backend_error
                else "처리에 실패했습니다. 관리자에게 작업 ID를 전달해 주세요."
            )
            try:
                self.set_state(job_id, "failed", message)
                self.audit(job_id, "failed", {"error": type(exc).__name__, "message": message})
            except sqlite3.Error:
                LOG.exception("job state write failed: %s", job_id)
        finally:
            with self.lock:
                self.active -= 1

    def set_state(self, job_id, state, message, result=None):
        with self.connect() as conn:
            conn.execute(
                "UPDATE ui_jobs SET state=?,updated=?,message=?,result=? WHERE id=?",
                (state, utc_now().isoformat(), message, json_dump(result) if result is not None else None, job_id),
            )

    def get(self, owner, job_id):
        if not job_id:
            return None
        with self.connect() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM ui_jobs WHERE owner=? AND id=?", (owner, job_id)).fetchone()
        return dict(row) if row else None

    def recent(self, owner):
        with self.connect() as conn:
            conn.row_factory = sqlite3.Row
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM ui_jobs WHERE owner=? ORDER BY created DESC LIMIT 30",
                    (owner,),
                )
            ]


_jobs = None
_jobs_lock = threading.Lock()


def jobs():
    global _jobs
    with _jobs_lock:
        if _jobs is None:
            _jobs = JobStore(AUDIT_PATH)
        return _jobs


def normalize_hits(hits):
    normalized = []
    if not isinstance(hits, (list, tuple)):
        raise UserError("RAG 엔진은 근거 청크 목록을 반환해야 합니다.")
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        meta = hit.get("metadata") or hit.get("meta") or {}
        if not isinstance(meta, dict):
            meta = {}
        dm = hit.get("document_metadata") or meta.get("document_metadata") or {}
        loc = hit.get("structural_location") or meta.get("structural_location") or {}
        dm = dm if isinstance(dm, dict) else {}
        loc = loc if isinstance(loc, dict) else {}
        payload = hit.get("search_payload", meta.get("search_payload", {}))
        payload = payload if isinstance(payload, dict) else {}
        text = hit.get("content") or hit.get("text") or hit.get("document") or payload.get("text_payload")
        if not text:
            # RRF가 ID/점수만 반환한다면 UI에서 본문을 만들어내지 않는다.
            continue
        normalized.append(
            {
                "source_sha256": str(meta.get("source_sha256") or hit.get("source_sha256") or ""),
                "chunk_id": str(hit.get("chunk_id") or hit.get("id") or meta.get("chunk_id") or "미제공"),
                "source": str(
                    hit.get("source") or meta.get("source") or meta.get("doc_name") or dm.get("doc_name") or "문서명 미제공"
                ),
                "page": (
                    loc.get("pdf_page_physical")
                    or hit.get("pdf_page_physical")
                    or (meta.get("page") if meta.get("page_basis") == "PDF_1_BASED" else None)
                    or hit.get("page")
                    or meta.get("page")
                    or "미확인"
                ),
                "clause": (
                    hit.get("clause")
                    or meta.get("clause")
                    or meta.get("clause_number")
                    or loc.get("clause")
                    or loc.get("clause_number")
                    or "미제공"
                ),
                "clause_basis": hit.get("clause_basis") or loc.get("clause_basis") or "UNKNOWN",
                "is_table": (hit.get("type") or meta.get("type")) == "table",
                "edition": (
                    hit.get("edition")
                    or meta.get("edition")
                    or meta.get("edition_date")
                    or dm.get("edition")
                    or dm.get("edition_date")
                    or "미제공"
                ),
                "authority": str(
                    hit.get("issuing_authority") or meta.get("issuing_authority") or dm.get("issuing_authority") or ""
                ),
                "authority_basis": hit.get("authority_basis") or meta.get("authority_basis") or "UNKNOWN",
                "document_status": hit.get("document_status") or meta.get("document_status") or "UNVERIFIED",
                "quality_status": hit.get("quality_status") or meta.get("quality_status") or "UNVERIFIED",
                "retrieval_mode": hit.get("retrieval_mode") or "미제공",
                "rule_kind_hint": hit.get("rule_kind_hint") or "unknown",
                "ship_scope_hint": hit.get("ship_scope_hint") or "",
                "page_heading": hit.get("page_heading") or meta.get("page_heading") or loc.get("page_heading") or "",
                "generation_id": hit.get("generation_id") or "미제공",
                "answer_ready": hit.get("answer_ready") is True,
                "warnings": [str(w) for w in hit.get("warnings", [])] if isinstance(hit.get("warnings"), list) else [],
                "content": str(text),
            }
        )
    if hits and not normalized:
        raise UserError("검색 결과에 청크 본문이 없습니다. rag_engine의 반환 형식을 연결해야 합니다.")
    return normalized


def search_rules(query, org="전체", top_k=5, ship_type=None, query_variants=None):
    engine = BACKENDS.get("rag")
    if not hasattr(engine, "hybrid_search"):
        raise UserError("검색 엔진에 hybrid_search 함수가 필요합니다.")
    params = inspect.signature(engine.hybrid_search).parameters
    limit = max(20, top_k) if org != "전체" and "org_filter" not in params else top_k
    kwargs = {"top_k": limit}
    # 호환되는 엔진에만 사전 필터를 전달하고 결과도 다시 검증한다.
    if org != "전체" and "org_filter" in params:
        kwargs["org_filter"] = org
    if ship_type and "ship_type" in params:
        kwargs["ship_type"] = ship_type
    if query_variants and "query_variants" in params:
        kwargs["query_variants"] = query_variants
    hits = normalize_hits(engine.hybrid_search(query, **kwargs))
    if org != "전체":
        def match(hit):
            authority = hit["authority"].upper()
            return authority in ({"IMO", "MEPC", "MSC"} if org == "IMO" else {org})

        hits = [h for h in hits if match(h)]
    return hits[:top_k]


LIBRARY_ORGS = ("KR", "IMO", "DNV", "ABS", "LR")


def search_library_rules(query, org="전체", top_k=15, ship_type=None):
    if org != "전체":
        return search_rules(query, org=org, top_k=top_k, ship_type=ship_type)
    per_org = max(3, min(10, math.ceil(top_k / len(LIBRARY_ORGS)) + 1))
    buckets = []
    succeeded = 0
    last_exc = None
    for code in LIBRARY_ORGS:
        try:
            items = search_rules(query, org=code, top_k=per_org, ship_type=ship_type)
            succeeded += 1
        except Exception as exc:
            LOG.info("library org search skipped (%s): %s", code, exc)
            last_exc = exc
            items = []
        if items:
            buckets.append(items)
    if succeeded == 0 and last_exc is not None:
        raise last_exc
    merged = []
    seen = set()
    max_len = max((len(b) for b in buckets), default=0)
    for idx in range(max_len):
        for bucket in buckets:
            if idx >= len(bucket):
                continue
            hit = bucket[idx]
            key = (hit.get("chunk_id"), hit.get("source"), hit.get("page"), hit.get("content", "")[:80])
            if key in seen:
                continue
            seen.add(key)
            merged.append(hit)
            if len(merged) >= top_k:
                return merged
    if len(merged) < top_k:
        for hit in search_rules(query, org="전체", top_k=top_k, ship_type=ship_type):
            key = (hit.get("chunk_id"), hit.get("source"), hit.get("page"), hit.get("content", "")[:80])
            if key in seen:
                continue
            seen.add(key)
            merged.append(hit)
            if len(merged) >= top_k:
                break
    return merged


def calculate(context):
    # 입출력의 단위·계수 버전·규제 판정은 백엔드 소관. UI는 반환값을 그대로 보존한다.
    if context["vessel"].get("time_basis") == "DISPLAY_OFFSET":
        try:
            result = fuelcast_backend().calculate_period(
                DB_PATH,
                context["ship_id"],
                context["start_time"],
                context["end_time"],
                context.get("analysis_profile"),
            )
        except ValueError as exc:
            raise UserError(str(exc)) from exc
        result["ui_source_quality"] = {
            "complete": result["data_quality"]["complete"],
            "message": (
                f"항목별 유효율 · 연료 {result['fuel_coverage_percent']:.2f}% / "
                f"속력 {result['distance_coverage_percent']:.2f}%"
            ),
        }
        return result
    tool = BACKENDS.get("tool")
    method = getattr(tool, "calculate_cii_and_emissions", None)
    if not callable(method):
        raise UserError("운항 엔진에 calculate_cii_and_emissions 함수가 필요합니다.")
    params = inspect.signature(method).parameters
    kwargs = {"voyage_id": context["voyage_id"]} if context.get("voyage_id") and "voyage_id" in params else {}
    result = method(context["ship_id"], context["start_time"], context["end_time"], **kwargs)
    if not isinstance(result, dict):
        raise UserError("운항 엔진은 수치 결과를 dict로 반환해야 합니다.")
    status = str(result.get("status", ""))
    if status.startswith("FAILED"):
        raise UserError(result.get("message") or "운항 도구가 계산을 완료하지 못했습니다.")
    if result.get("ship_id") not in (None, context["ship_id"]):
        raise UserError("도구 결과의 선박 ID가 요청과 일치하지 않습니다.")
    result = dict(result)
    quality = result.get("data_quality")
    if isinstance(quality, dict) and isinstance(quality.get("complete"), bool):
        result["ui_source_quality"] = {
            "complete": quality["complete"],
            "message": (
                f"운항 엔진 품질 검사 · 유효 구간 {quality.get('covered_hours', '미제공')}시간 / "
                f"요청 {quality.get('requested_hours', '미제공')}시간"
            ),
        }
    else:
        result["ui_source_quality"] = source_quality(context)
    return result


def source_quality(context):
    """UI에서 확인 가능한 품질만 검사한다. 결측을 임의 보정하지 않는다."""
    start_dt, end_dt = parse_utc(context["start_time"]), parse_utc(context["end_time"])
    with read_db() as conn:
        rows = conn.execute(
            f"""SELECT timestamp_utc, data_quality_flag FROM telemetry_timeseries
            WHERE ship_id=? AND {TELEMETRY_TIME} BETWEEN ? AND ?
            ORDER BY {TELEMETRY_TIME}, timestamp_utc LIMIT ?""",
            (context["ship_id"], microseconds(start_dt), microseconds(end_dt), ROW_LIMIT + 1),
        ).fetchall()
    # 화면 차트 한도를 넘는 연간 계산은 이 UI 검사에서 완전성 미확인으로 분류한다.
    if len(rows) > ROW_LIMIT:
        return {"complete": False, "message": "원본 품질 검사 범위를 초과했습니다. 백엔드 완전성 검증이 필요합니다."}
    if len(rows) < 2:
        return {"complete": False, "message": "집계 구간에 유효한 시계열 표본이 충분하지 않습니다."}
    stamps = [parse_utc(r["timestamp_utc"]) for r in rows]
    if any(r["data_quality_flag"] != 0 for r in rows):
        return {"complete": False, "message": "원본 데이터에 오류 또는 미확인 품질 플래그가 있습니다."}
    if stamps[0] > parse_utc(context["start_time"]) or stamps[-1] < parse_utc(context["end_time"]):
        return {"complete": False, "message": "집계 시작 또는 종료 경계에 계측값이 없습니다. 기간 완전성을 확인해 주세요."}
    if any(
        (b - a).total_seconds() <= 0 or (b - a).total_seconds() >= GAP_MINUTES * 60
        for a, b in zip(stamps, stamps[1:])
    ):
        return {"complete": False, "message": "중복 시각 또는 장기 결측이 원본 데이터에서 확인되었습니다."}
    return {"complete": True, "message": "UI의 시각 경계·품질 플래그·장기 결측 검사 통과"}


def calculation_table(result):
    if result.get("time_basis") == "DISPLAY_OFFSET":
        fields = [
            ("총연료 소비량", "total_fuel_mt", "t · 연료 유효 구간 적분"),
            ("운항 거리", "total_distance_nm", "nm · SOG 유효 구간 적분"),
            ("평균 대지속력", "average_sog_kn", "kn · 속력 유효 시간 기준"),
            ("평균 발전기 총출력", "average_power_kw", "kW · 출력 유효 시간 기준"),
            ("연료 데이터 유효율", "fuel_coverage_percent", "%"),
            ("속력 데이터 유효율", "distance_coverage_percent", "%"),
            ("조회 시간", "requested_hours", "시간"),
            ("표시용 기준일", "display_origin_utc", "UTC · 실제 운항일 아님"),
        ]
        rows = [
            [
                title,
                fmt(result.get(key), 4)
                if number(result.get(key)) is not None
                else str(result.get(key) if result.get(key) is not None else "미제공"),
                unit,
            ]
            for title, key, unit in fields
        ]
        extra = [
            ("CO₂ 배출량", "co2_emissions_mt", "tCO₂ · 연료별 CF 적용"),
            ("기간 달성 CII", "attained_cii", result["cii_unit"]),
            ("요구 CII", "required_cii", str(result["cii_reference_year"]) + "년 비교기준"),
            ("CII 공통 CO₂", "cii_co2_emissions_mt", "tCO₂ · 공통 유효 구간"),
            ("CII 공통 거리", "cii_distance_nm", "nm · 공통 유효 구간"),
            ("CII 공통 유효율", "cii_coverage_percent", "%"),
            ("참고등급", "cii_rating", "공식 연간 등급 아님"),
            ("ETS 참고 배출권", "eu_ets_allowance_eua", "EUA · 선택한 항로 가정"),
            ("ETS 참고 비용", "eu_ets_cost_eur", "EUR · 단가 입력 시"),
            ("EEOI", "eeoi", result["eeoi_unit"]),
            ("EEXI 등록값", "eexi_attained", "기술파일에서 추가 등록"),
            ("CH₄ 입력 질량", "ch4_emissions_mt", "t · 선택 기간에 대한 추가 입력"),
            ("N₂O 입력 질량", "n2o_emissions_mt", "t · 선택 기간에 대한 추가 입력"),
        ]
        rows.extend(
            [
                [
                    name,
                    fmt(result.get(key), 6)
                    if number(result.get(key)) is not None
                    else str(result.get(key) if result.get(key) is not None else "미입력"),
                    unit,
                ]
                for name, key, unit in extra
            ]
        )
        rows.extend([["연료 " + k + " 소비량", fmt(v, 4), "t · 분류 가능 구간"] for k, v in result["fuel_breakdown_mt"].items()])
        return _make_frame(rows, columns=["항목", "도구 반환값", "단위 / 확인사항"])
    units = result.get("units") if isinstance(result.get("units"), dict) else {}
    unit_cii = result.get("cii_unit") or units.get("attained_cii") or "단위 메타데이터 미제공"
    partial = result.get("status") == "PARTIAL"
    cii_label = (
        "기간 CII 참고등급" if str(result.get("cii_rating_status", "")).startswith("PROVISIONAL") else "CII 등급 · 도구 반환"
    )
    fields = [
        ("항해거리 · SOG 적분 추정", "total_distance_nm", "nm"),
        ("연료 소비량 · VLSFO", "total_vlsfo_mt", "t"),
        ("연료 소비량 · LSMGO", "total_lsmgo_mt", "t"),
        ("연료 소비량 · LNG", "total_lng_mt", "t"),
        ("CO₂ 배출량 · 연료 CF 기준", "co2_emissions_mt", "tCO₂"),
        ("평균 대지속력 · SOG", "average_sog_kn", "kn"),
        ("평균 대수속력 · STW", "average_stw_kn", "kn"),
        ("평균 주기관 회전수", "average_rpm", "rpm"),
        ("평균 주기관 출력", "average_power_kw", "kW"),
        ("달성 CII", "attained_cii", unit_cii),
        ("요구 CII", "required_cii", unit_cii),
        (cii_label, "cii_rating", "보정 전 참고 비교 · 공식 연간 등급 아님"),
        ("ETS 배출권 · 도구 반환", "eu_ets_allowance_eua", "EUA · 적용 범위 확인 필요"),
        ("EEOI", "eeoi", result.get("eeoi_unit") or "수송작업량 등록 시 산출"),
        ("EEXI 달성 등록값", "eexi_attained", "기술파일 등록값"),
        ("EEXI 요구 등록값", "eexi_required", "기술파일 등록값"),
    ]
    originals = result.get("exact_values") if isinstance(result.get("exact_values"), dict) else {}
    optional_keys = {"eeoi", "eexi_attained", "eexi_required"}
    rows = [
        [
            title + (" · 부분합" if partial and key.startswith(("total_", "co2_")) else ""),
            str(originals.get(key, result.get(key))) if result.get(key) is not None else "미제공",
            unit,
        ]
        for title, key, unit in fields
        if (not key.startswith("average_") and key not in optional_keys) or result.get(key) is not None
    ]
    gases = result.get("ets")
    if isinstance(gases, dict):
        masses = gases.get("gas_mass_exact") if isinstance(gases.get("gas_mass_exact"), dict) else {}
        for title, key, unit in (
            ("MRV 검증 질량 · CO₂", "co2_emissions_mt", "tCO₂"),
            ("MRV 검증 질량 · CH₄", "ch4_emissions_mt", "tCH₄"),
            ("MRV 검증 질량 · N₂O", "n2o_emissions_mt", "tN₂O"),
            ("MRV 검증 질량 · CO₂e", "co2e_emissions_mt", "tCO₂e"),
        ):
            exact = gases.get("co2e_emissions_mt_exact") if key == "co2e_emissions_mt" else masses.get(key)
            value = str(exact if exact is not None else gases[key]) if gases.get(key) is not None else "미제공"
            rows.append([title, value, unit + " · 승인된 MRV 자료 연결 시 제공"])
    return _make_frame(rows, columns=["항목", "도구 반환값", "단위 / 확인사항"])


def cii_comparison(result):
    if result.get("time_basis") == "DISPLAY_OFFSET" and result.get("attained_cii") is None:
        fig = go.Figure(
            go.Bar(
                x=["연료 데이터", "속력 데이터"],
                y=[result["fuel_coverage_percent"], result["distance_coverage_percent"]],
                marker_color=["#60d6c3", "#8caef0"],
            )
        )
        fig.update_layout(
            template="plotly_dark",
            paper_bgcolor="#111e2b",
            plot_bgcolor="#111e2b",
            height=230,
            margin=dict(l=45, r=20, t=30, b=40),
            title="선택 기간의 항목별 유효율",
            yaxis=dict(title="%", range=[0, 105]),
        )
        return fig
    attained, required = number(result.get("attained_cii")), number(result.get("required_cii"))
    if attained is None or required is None or required <= 0:
        return empty_plot("CII 비교값이 제공되지 않았습니다")
    fig = go.Figure(
        go.Bar(
            x=["달성 CII", "요구 CII"],
            y=[attained, required],
            marker_color=["#60d6c3", "#8caef0"],
            width=0.45,
            text=[fmt(attained, 3), fmt(required, 3)],
            textposition="outside",
        )
    )
    unit = result.get("cii_unit") or "단위 메타데이터 미제공"
    fig.update_layout(
        template="plotly_dark",
        paper_bgcolor="#111e2b",
        plot_bgcolor="#111e2b",
        height=230,
        margin=dict(l=50, r=20, t=20, b=40),
        showlegend=False,
        yaxis=dict(title=unit, gridcolor="#223344"),
    )
    # 선종별 경계값이 확인되지 않았으므로 UI에서 A~E 구간을 임의 생성하지 않는다.
    return fig


def data_warnings(result, context):
    messages = [str(warning) for warning in result.get("warnings", [])]
    if result.get("time_basis") == "DISPLAY_OFFSET":
        messages.append((result.get("ui_source_quality") or {}).get("message", ""))
        return [m for m in messages if m]
    quality = result.get("ui_source_quality") or {}
    if quality.get("message"):
        messages.append(quality["message"])
    if result.get("is_telemetry_gap_detected") or result.get("gap_detected"):
        messages.append("결측이 포함된 잠정 집계입니다. 공식 제출용 완전성 검증이 필요합니다.")
    if not (result.get("coefficient_version") or result.get("factor_version")):
        messages.append("적용 계수 버전이 도구 결과에 없습니다.")
    duration = (parse_utc(context["end_time"]) - parse_utc(context["start_time"])).total_seconds() / 3600
    messages.append(f"선택 구간 {duration:,.1f}시간의 결과입니다. 연간 CII 공식 등급 확정으로 해석하지 마세요.")
    return messages


_SAFE_HTML_TAG_RE = re.compile(r"<!--.*?-->|</?[A-Za-z][A-Za-z0-9:-]*(?:\s[^<>]*)?>", re.S)


def safe_response(text):
    # 사고 과정은 사용자에게 출력하지 않는다. 부등호(x < 10, y > 3)는 보존하고 실제 HTML 태그만 제거한다.
    text = re.sub(r"<(think|thinking)\b[^>]*>.*?</\1\s*>", "", str(text), flags=re.S | re.I)
    text = re.sub(r"<(?:think|thinking)\b[^>]*>.*$", "", text, flags=re.S | re.I)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"\[([^\]]+)\]\((?:https?://|//)[^)]*\)", r"\1", text)
    text = _SAFE_HTML_TAG_RE.sub("", text)
    return text.strip()


def rule_evidence_brief(hits):
    lines = ["**검색된 규정 원문 발췌**"]
    for i, hit in enumerate(hits, 1):
        source = " ".join(hit["source"].split())
        page = hit["page"] if type(hit["page"]) is int else "미확인"
        label = f"[{i}] {source} · PDF 페이지 {page}"
        content = hit["content"].strip() if hit.get("is_table") else " ".join(hit["content"].split())
        excerpt = content[:520]
        if len(content) > len(excerpt):
            end = excerpt.rfind("\n" if hit.get("is_table") else " ")
            excerpt = (excerpt[:end] if end > 0 else excerpt) + "…"
        # 들여쓴 코드 블록은 원문 속 마크다운이나 HTML을 실행하지 않는다.
        lines.append("\n".join(f"    {line}" for line in (label, *excerpt.splitlines())))
    return "\n\n".join(lines)


def _same_ship(value, context):
    """질의에서 추출한 선박 식별자/선박명이 현재 선택 선박과 정확히 일치하는지 확인한다."""
    if not value or not context:
        return True
    target = " ".join(str(value).split()).casefold()
    vessel = context.get("vessel") or {}
    candidates = [
        context.get("ship_id"),
        vessel.get("ship_id"),
        vessel.get("ship_name"),
    ]
    for cand in candidates:
        if not cand:
            continue
        if target == " ".join(str(cand).split()).casefold():
            return True
    return False


_EXPLICIT_SHIP_ID_RE = re.compile(
    r"(?:ship_id|선박\s*ID)\s*[:=]\s*([A-Za-z0-9][A-Za-z0-9_.:\-]{0,79})"
    r"|선박\s*[:=]\s*([A-Za-z0-9][A-Za-z0-9_.:\-]{0,79})",
    re.I,
)


def _check_named_ship(query, selected_ship_id):
    """질의에 명시된 선박명·식별자가 선택된 선박과 다르거나 다중/모호하면 UserError를 발생시킨다."""
    text = str(query or "").strip()
    if not text or not selected_ship_id:
        return
    explicit_ids = {
        (m.group(1) or m.group(2)).strip()
        for m in _EXPLICIT_SHIP_ID_RE.finditer(text)
        if (m.group(1) or m.group(2))
    }
    for eid in explicit_ids:
        if eid.casefold() != str(selected_ship_id).strip().casefold():
            raise UserError("질의에서 지정한 선박 ID와 화면 선택 선박이 다릅니다. 선박 선택을 확인해 주세요.")
    try:
        fleet = vessels()
    except (UserError, sqlite3.Error):
        return
    if not fleet:
        return

    token_to_ships: dict[str, set[str]] = {}
    display_tokens: dict[str, str] = {}
    for boat in fleet:
        sid = str(boat.get("ship_id") or "").strip()
        if not sid:
            continue
        for raw in (sid, str(boat.get("ship_name") or "").strip()):
            if len(raw) < 2:
                continue
            norm_tok = " ".join(raw.split()).casefold()
            token_to_ships.setdefault(norm_tok, set()).add(sid)
            display_tokens.setdefault(norm_tok, " ".join(raw.split()))

    # 긴 명칭(예: "Orchid II", "SHIP-101")을 먼저 매칭해 짧은 접두어("Orchid", "SHIP-10") 오매칭을 방지한다.
    occupied: list[tuple[int, int]] = []
    matched_tokens: list[str] = []
    for norm_tok in sorted(token_to_ships, key=len, reverse=True):
        raw_phrase = display_tokens[norm_tok]
        words = [re.escape(w) for w in raw_phrase.split()]
        pat = re.compile(r"(?<![A-Za-z0-9_\-])" + r"\s+".join(words) + r"(?![A-Za-z0-9_\-])", re.I)
        for m in pat.finditer(text):
            s, e_pos = m.span()
            if any(not (e_pos <= os_ or s >= oe) for os_, oe in occupied):
                continue
            occupied.append((s, e_pos))
            matched_tokens.append(norm_tok)

    if not matched_tokens:
        return

    referenced_ids: set[str] = set()
    for norm_tok in dict.fromkeys(matched_tokens):
        owners = token_to_ships[norm_tok]
        if len(owners) > 1:
            raise UserError("동일한 선박명을 가진 선박이 여러 척입니다. 상단에서 대상 선박을 확인하거나 선박 ID로 구분해 주세요.")
        referenced_ids.update(owners)

    if len(referenced_ids) > 1:
        raise UserError("한 번에 한 척의 선박만 조회·집계할 수 있습니다. 요청을 선박별로 나누어 주세요.")
    only_id = next(iter(referenced_ids))
    if only_id.casefold() != str(selected_ship_id).strip().casefold():
        raise UserError("질의에 언급된 선박과 화면에서 선택한 선박이 다릅니다. 조건을 맞춘 뒤 요청해 주세요.")


def _extract_citations(text, max_idx):
    found = []
    for block in re.findall(r"\[(\d+(?:\s*,\s*\d+)*)\]", str(text or "")):
        for token in block.split(","):
            num = int(token.strip())
            if 1 <= num <= max_idx and num not in found:
                found.append(num)
    return found


def standard_briefing(result, query="", *, period_note=""):
    """Build a deterministic numerical briefing for standard vessels without LLM recalculation."""
    en = chat_scope.is_english_query(query)
    na = "Not provided" if en else "미제공"

    def f(v, n=3):
        num = number(v)
        return na if num is None else f"{num:,.{n}f}"

    head = (
        f"Query window: {result.get('start_time')} to {result.get('end_time')} UTC"
        if en else
        f"조회 기간: {result.get('start_time')} ~ {result.get('end_time')} UTC"
    )
    if period_note:
        head = head + "\n" + period_note

    stats = result.get("stats") or {}
    latest = result.get("latest_telemetry") or {}
    asks_minmax = bool(re.search(r"최대|최소|범위|최고|최저|\b(?:max|maximum|min|minimum|range|peak)\b", query, re.I))
    asks_latest = bool(re.search(r"최신|현재|마지막|\b(?:latest|current|last\s+recorded)\b", query, re.I))
    asks_telemetry = bool(
        re.search(
            r"출력|회전수|RPM|속력|선속|침로|위도|경도|선위|위치|풍속|파고|기온|온도"
            r"|\b(?:sog|stw|speed|power|rpm|heading|course|latitude|longitude|position|coordinates?|wind|wave|temp(?:erature)?|telemetry)\b",
            query,
            re.I,
        )
    )

    rating = result.get("cii_rating") or ("Not calculated" if en else "미산출")
    cii_unit = result.get("cii_unit") or ""
    if re.search(r"\bEEXI\b", query, re.I):
        if en:
            body = (
                f"Registered technical file EEXI is {f(result.get('eexi_attained'))} vs. required EEXI {f(result.get('eexi_required'))}. Source: {result.get('eexi_source_ref')}"
                if result.get("eexi_attained") is not None else
                "EEXI is not back-calculated from operational telemetry. Register the vessel technical file EEXI and source in the Calculation Basis panel."
            )
            footer = "Values are read from the declared technical file record."
        else:
            body = (
                f"기술파일 EEXI 등록값은 {f(result.get('eexi_attained'))}이고 요구값은 {f(result.get('eexi_required'))}입니다. 출처: {result.get('eexi_source_ref')}"
                if result.get("eexi_attained") is not None else
                "EEXI는 운항 시계열에서 역산하지 않습니다. 계산 기준 패널에 선박 기술파일 EEXI 값과 출처를 등록해 주세요."
            )
            footer = "등록된 선박 기술파일 기준값을 표시했습니다."
        return head + "\n\n" + body + "\n\n" + footer
    if re.search(r"\bEEOI\b", query, re.I):
        if en:
            body = (
                f"EEOI: {f(result.get('eeoi'), 6)} {result.get('eeoi_unit') or ''} (source: {result.get('eeoi_source_ref')})."
                if result.get("eeoi") is not None else
                "Register the period transport work, unit, and source reference in the Calculation Basis panel (with complete period telemetry) to compute EEOI."
            )
            footer = "All values were computed deterministically by the Python tool."
        else:
            body = (
                f"EEOI는 {f(result.get('eeoi'), 6)} {result.get('eeoi_unit') or ''}입니다 (출처: {result.get('eeoi_source_ref')})."
                if result.get("eeoi") is not None else
                "선택 기간의 수송작업량·단위·출처를 계산 기준 패널에 등록하고 기간 완전성이 확보되면 EEOI를 산출합니다."
            )
            footer = "계산은 Python 도구가 수행했습니다."
        return head + "\n\n" + body + "\n\n" + footer
    if en:
        core_summary = (
            f"Total fuel consumption is {f(result.get('total_fuel_mt'))} t "
            f"(VLSFO {f(result.get('total_vlsfo_mt'))} t, LSMGO {f(result.get('total_lsmgo_mt'))} t, LNG {f(result.get('total_lng_mt'))} t), "
            f"SOG-integrated distance is {f(result.get('total_distance_nm'))} nm, and CO₂ emissions are {f(result.get('co2_emissions_mt'))} tCO₂.\n\n"
            f"Attained CII is {f(result.get('attained_cii'), 4)} {cii_unit} vs. required CII {f(result.get('required_cii'), 4)} {cii_unit} "
            f"(provisional reference rating: {rating})."
        )
        telem_parts = []
        if result.get("average_sog_kn") is not None:
            telem_parts.append(f"Average SOG {f(result.get('average_sog_kn'))} kn")
        if result.get("average_stw_kn") is not None:
            telem_parts.append(f"Average STW {f(result.get('average_stw_kn'))} kn")
        if result.get("average_rpm") is not None:
            telem_parts.append(f"Average RPM {f(result.get('average_rpm'), 1)} rpm")
        if result.get("average_power_kw") is not None:
            telem_parts.append(f"Average power {f(result.get('average_power_kw'), 1)} kW")
        telem_block = (", ".join(telem_parts) + ".") if telem_parts else ""
        if asks_minmax and stats:
            ranges = []
            for label, key, digits, unit in (
                ("SOG", "sog_kn", 2, "kn"),
                ("STW", "stw_kn", 2, "kn"),
                ("RPM", "rpm", 1, "rpm"),
                ("Power", "power_kw", 1, "kW"),
                ("Heading", "heading", 1, "°"),
            ):
                if key in stats:
                    ranges.append(f"{label} {f(stats[key].get('min'), digits)}~{f(stats[key].get('max'), digits)} {unit}")
            if ranges:
                telem_block = (telem_block + " Min/Max ranges — " + ", ".join(ranges) + ".").strip()
        if (asks_latest or re.search(r"위도|경도|선위|위치|침로|\b(?:latitude|longitude|position|coordinates?|heading|course)\b", query, re.I)) and latest:
            snap_bits = [f"Latest valid sample ({latest.get('timestamp_utc')} UTC)"]
            if latest.get("latitude") is not None and latest.get("longitude") is not None:
                snap_bits.append(f"Position {f(latest.get('latitude'), 5)}°, {f(latest.get('longitude'), 5)}°")
            if latest.get("heading") is not None:
                snap_bits.append(f"Heading {f(latest.get('heading'), 1)}°")
            if latest.get("sog_kn") is not None:
                snap_bits.append(f"SOG {f(latest.get('sog_kn'))} kn")
            if latest.get("rpm") is not None:
                snap_bits.append(f"RPM {f(latest.get('rpm'), 1)} rpm")
            if latest.get("power_kw") is not None:
                snap_bits.append(f"Power {f(latest.get('power_kw'), 1)} kW")
            telem_block = (telem_block + " " + " · ".join(snap_bits) + ".").strip()
        body = (telem_block + "\n\n" + core_summary).strip() if (asks_telemetry and telem_block) else core_summary
        footer = "All values were computed deterministically by the Python tool. Check data completeness and fuel factor assumptions in the table below."
    else:
        core_summary = (
            f"총연료 소비량은 {f(result.get('total_fuel_mt'))} t "
            f"(VLSFO {f(result.get('total_vlsfo_mt'))} t, LSMGO {f(result.get('total_lsmgo_mt'))} t, LNG {f(result.get('total_lng_mt'))} t), "
            f"SOG 적분 항해거리는 {f(result.get('total_distance_nm'))} nm, CO₂ 배출량은 {f(result.get('co2_emissions_mt'))} tCO₂입니다.\n\n"
            f"달성 CII는 {f(result.get('attained_cii'), 4)} {cii_unit}이며 요구 CII {f(result.get('required_cii'), 4)} {cii_unit} 대비 참고등급은 {rating}입니다."
        )
        telem_parts = []
        if result.get("average_sog_kn") is not None:
            telem_parts.append(f"평균 대지속력 {f(result.get('average_sog_kn'))} kn")
        if result.get("average_stw_kn") is not None:
            telem_parts.append(f"평균 대수속력 {f(result.get('average_stw_kn'))} kn")
        if result.get("average_rpm") is not None:
            telem_parts.append(f"평균 회전수 {f(result.get('average_rpm'), 1)} rpm")
        if result.get("average_power_kw") is not None:
            telem_parts.append(f"평균 출력 {f(result.get('average_power_kw'), 1)} kW")
        telem_block = (", ".join(telem_parts) + "입니다.") if telem_parts else ""
        if asks_minmax and stats:
            ranges = []
            for label, key, digits, unit in (
                ("SOG", "sog_kn", 2, "kn"),
                ("STW", "stw_kn", 2, "kn"),
                ("회전수", "rpm", 1, "rpm"),
                ("출력", "power_kw", 1, "kW"),
                ("침로", "heading", 1, "°"),
            ):
                if key in stats:
                    ranges.append(f"{label} {f(stats[key].get('min'), digits)}~{f(stats[key].get('max'), digits)} {unit}")
            if ranges:
                telem_block = (telem_block + " 최소~최대 범위: " + ", ".join(ranges) + ".").strip()
        if (asks_latest or re.search(r"위도|경도|선위|위치|침로|\b(?:latitude|longitude|position|coordinates?|heading|course)\b", query, re.I)) and latest:
            snap_bits = [f"최신 유효 표본({latest.get('timestamp_utc')} UTC)"]
            if latest.get("latitude") is not None and latest.get("longitude") is not None:
                snap_bits.append(f"선위 {f(latest.get('latitude'), 5)}°, {f(latest.get('longitude'), 5)}°")
            if latest.get("heading") is not None:
                snap_bits.append(f"침로 {f(latest.get('heading'), 1)}°")
            if latest.get("sog_kn") is not None:
                snap_bits.append(f"SOG {f(latest.get('sog_kn'))} kn")
            if latest.get("rpm") is not None:
                snap_bits.append(f"회전수 {f(latest.get('rpm'), 1)} rpm")
            if latest.get("power_kw") is not None:
                snap_bits.append(f"출력 {f(latest.get('power_kw'), 1)} kW")
            telem_block = (telem_block + " " + " · ".join(snap_bits) + ".").strip()
        body = (telem_block + "\n\n" + core_summary).strip() if (asks_telemetry and telem_block) else core_summary
        footer = "계산은 Python 도구가 수행했습니다. 데이터 완전성과 연료 계수 가정은 아래 표에서 함께 확인하세요."
    return head + "\n\n" + body + "\n\n" + footer


def execute_job(job_id, kind, payload):
    local_ollama_url()
    if kind == "search":
        context = payload.get("context") or {}
        ship_type = selected_rule_ship_type(payload["query"], context.get("vessel"))
        options = {"ship_type": ship_type} if ship_type else {}
        top_k = max(5, min(30, int(payload.get("top_k") or os.getenv("MARITIME_LIBRARY_TOP_K", "15"))))
        hits = search_library_rules(payload["query"], payload["org"], top_k=top_k, **options)
        return {
            "hits": hits,
            "query": payload["query"],
            "org": payload["org"],
            "ship_type": ship_type,
            "ship_id": context.get("ship_id"),
        }

    context = payload["context"]
    if kind == "report":
        result = build_report(job_id, payload)
        if payload.get("attachment"):
            from src.chat_reports import append_turn

            path = Path(result["path"])
            append_turn(path, payload["attachment"])
            result["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        return result

    query, mode = payload.get("routing_query") or payload["query"], payload["mode"]
    raw_user_query = payload.get("query") or query
    english = chat_scope.is_english_query(raw_user_query)
    period_note = payload.get("period_note", "")
    turns = payload.get("prior_turns") or []

    # 후속 질의는 명시적 지시어·짧은 생략 질의일 때만 해석하고 독립 질의에는 개입하지 않는다.
    is_followup = getattr(chat_scope, "is_followup_query", None)
    should_resolve = (
        callable(is_followup) and is_followup(query)
        or (not callable(is_followup) and bool(chat_scope.FOLLOW.search(query)))
    )
    if turns and not query.startswith(("선택한 기간", "For the selected period")) and should_resolve:
        try:
            query = BACKENDS.get("router").resolve_followup(query, turns)
        except Exception as exc:
            LOG.info("follow-up resolution unavailable: %s", exc)
            if chat_scope.FOLLOW.search(query) and mode == "자동 분류" and not chat_scope.MEASURE.search(query):
                raise UserError("이전 질문과 연결할 대상을 해석하지 못했습니다. 대상이나 지표를 함께 적어 주세요.") from exc

    trace = []
    source_only = False
    answer_state = "complete"
    sent, cited = None, []

    if mode == "자동 분류":
        router = BACKENDS.get("router")
        route_method = router.route_query
        route_parameters = inspect.signature(route_method).parameters
        route_kwargs = {"context": context} if "context" in route_parameters else {}
        info = route_method(query, **route_kwargs)
        if not isinstance(info, dict) or info.get("intent") not in {"CHAT", "RAG", "OPS", "HYBRID"}:
            raise UserError("라우터가 유효한 실행 경로를 반환하지 않았습니다.")
        intent = info["intent"]
        if info.get("needs_clarification"):
            raise UserError(info.get("clarification_question") or "질의 조건을 더 구체적으로 입력해 주세요.")
        if info.get("confidence_is_calibrated") is True and number(info.get("confidence")) is not None and float(info["confidence"]) < 0.8:
            raise UserError("실행 경로가 불명확합니다. 검색 또는 운항 분석 모드를 직접 선택해 주세요.")
        for key in ("ship_id", "voyage_id", "start_time", "end_time"):
            value = info.get(key)
            if value and intent in {"OPS", "HYBRID"}:
                if key == "ship_id":
                    different = not _same_ship(value, context)
                elif key.endswith("time"):
                    different = parse_utc(value) != parse_utc(context.get(key))
                else:
                    different = value != context.get(key)
                if different:
                    raise UserError("질의에서 추출한 선박·기간과 화면 선택 조건이 다릅니다. 조건을 맞춘 뒤 요청해 주세요.")
        jobs().audit(job_id, "routing", info)
    else:
        intent = {"규정 검색": "RAG", "운항 분석": "OPS", "규정 + 운항": "HYBRID"}[mode]

    if intent == "CHAT" and turns:
        context = {**context, "recent_conversation": turns}
    trace.append(f"실행 경로: {intent}")

    results, hits = {}, []
    search_failure = ""
    if intent in {"OPS", "HYBRID"}:
        _check_named_ship(raw_user_query, context.get("ship_id"))
        context = validated_context(
            context["ship_id"],
            context.get("voyage_id"),
            context["start_time"],
            context["end_time"],
            analysis_profile=context.get("analysis_profile"),
        )
        results = calculate(context)
        trace.append("운항 도구 호출 완료 · 반환값 원본 보존")

    if intent in {"RAG", "HYBRID"}:
        ship_type = selected_rule_ship_type(query, context.get("vessel"))
        if ship_type:
            trace.append(f"규정 검색 선종 · {ship_type} (선택 선박)")
        elif compares_vessel_types(query):
            trace.append("규정 검색 범위 · 선종별 비교")
        search_options = {"ship_type": ship_type} if ship_type else {}
        if not requested_resolutions(query) and not re.search(r"\.pdf\b", query, re.I):
            try:
                planner = getattr(BACKENDS.get("router"), "plan_rule_search", None)
                if callable(planner):
                    variants = planner(query)
                    if variants:
                        search_options["query_variants"] = variants
                        trace.append("질문의 대상별 검색어 생성 완료")
            except Exception as exc:
                LOG.info("query expansion unavailable: %s", exc)
                trace.append("입력한 질문으로 직접 검색")
        try:
            hits = search_rules(query, top_k=20, **search_options)
        except Exception as exc:
            if intent != "HYBRID" or not results:
                raise
            search_failure = str(exc)
            trace.append("규정 검색 연결 오류 · 운항 계산 결과는 유지")
        trace.append(f"규정 근거 {len(hits)}개 인출")
        if hits:
            try:
                selector = getattr(BACKENDS.get("router"), "rank_rule_evidence", None)
                if callable(selector):
                    hits = selector(query, hits, ship_type=ship_type)
                    trace.append("질문과 직접 관련된 규정 근거 우선 선별")
            except Exception as exc:
                LOG.info("evidence selection unavailable: %s", exc)
                trace.append("검색 순위의 근거로 설명 생성")

    warnings = data_warnings(results, context) if results else []
    if search_failure:
        warnings.append("규정 검색 연결 확인 필요: " + search_failure)
    warnings.extend(dict.fromkeys(warning for hit in hits for warning in hit.get("warnings", [])))

    if intent in {"RAG", "HYBRID"} and not hits:
        answer_state = "no_evidence"
        requested_docs = requested_resolutions(query)
        answer = (
            (
                f"Could not locate the requested resolution ({', '.join(requested_docs)}) in the local PDF index."
                if english else
                f"로컬 PDF 인덱스에서 요청한 결의서 원문({', '.join(requested_docs)})을 식별하지 못했습니다."
            )
            if requested_docs and not search_failure else
            (
                "No direct supporting evidence for this question was found in the local PDF index."
                if english else
                "현재 로컬 PDF 인덱스에서 이 질문에 답할 직접 근거를 찾지 못했습니다."
            )
        )
        trace.append("규정 근거 없음 · 법적 적합성 답변 유보")
        if results:
            brief = (
                fuelcast_backend().briefing(results, raw_user_query, period_note=period_note)
                if results.get("time_basis") == "DISPLAY_OFFSET"
                else standard_briefing(results, raw_user_query, period_note=period_note)
            )
            answer = brief + "\n\n" + answer
    elif intent in {"RAG", "HYBRID"} and any(not hit.get("answer_ready") for hit in hits) and os.getenv("MARITIME_REFERENCE_SUMMARY", "1") != "1":
        answer_state = "blocked"
        answer = (
            "Relevant regulatory excerpts were found, but interpretation generation is withheld until edition, issuing authority, and extraction quality reviews are completed. Check the source excerpts below."
            if english else
            "관련 규정 원문을 찾았습니다. 현행 판본·발행기관 또는 추출 품질 검토가 완료되지 않아 규정 해석 생성을 보류했습니다. 아래 원문과 검토 상태를 확인해 주세요."
        )
        if results:
            answer += " Operational calculation outputs are shown in the separate table." if english else " 운항 계산 결과는 별도 원본 표에 표시됩니다."
        trace.append("규정 근거 검토 미완료 · 원문만 표시")
    elif intent == "OPS":
        if results.get("time_basis") == "DISPLAY_OFFSET":
            answer = fuelcast_backend().briefing(results, raw_user_query, period_note=period_note)
        else:
            answer = standard_briefing(results, raw_user_query, period_note=period_note)
            if results.get("status") == "PARTIAL":
                partial_msg = (
                    "Period completeness is not satisfied; values below are partial sums over valid intervals and CII/ETS determination is withheld."
                    if english else
                    "기간 완전성이 확보되지 않았습니다. 아래 수치는 유효 구간의 부분합입니다. CII·ETS 판정과 보고서 생성을 보류합니다."
                )
                answer = partial_msg + "\n\n" + answer
        trace.append("수치 표는 LLM을 통하지 않고 직접 표시")
    else:
        # HYBRID 데이터 품질 경고는 차단 대신 경고 배너로 안내하고 참고 해석을 제공한다.
        if intent == "HYBRID" and results and not (results.get("schema_version") == "fuelcast-replay/2.0" and results.get("analysis_ready") is True):
            dq = results.get("data_quality") if isinstance(results.get("data_quality"), dict) else {}
            dp = results.get("data_provenance") if isinstance(results.get("data_provenance"), dict) else {}
            if (
                results.get("status") != "SUCCESS"
                or results.get("is_simulated") is not False
                or dq.get("complete") is not True
                or dp.get("unknown_provenance_samples", 0) != 0
                or dp.get("simulated_samples", 0) != 0
            ):
                warnings.append("운항 데이터에 시뮬레이션·결측 또는 출처 미확인 구간이 포함되어 있습니다. 참고 해석으로만 활용하고 공식 판정 전 원본을 확인하세요.")

        router = BACKENDS.get("router")
        grounded_method = getattr(router, "generate_grounded_response", None)
        method = grounded_method if callable(grounded_method) else getattr(router, "generate_final_response", None)
        if not callable(method):
            raise UserError("라우터의 설명 생성 함수를 찾을 수 없습니다.")

        generation_error = ""
        try:
            if callable(grounded_method):
                gen_params = inspect.signature(method).parameters
                kwargs = {
                    "intent": intent,
                    "context": context,
                    "evidence": hits,
                    "use_thinking": False,
                }
                if "tool_result" in gen_params:
                    # router 내부에서 읽기 전용 요약(_extract_operational_summary)과 상태 메타를 추출하므로 원본 전달
                    kwargs["tool_result"] = results
                if "reference_only" in gen_params:
                    kwargs["reference_only"] = any(not hit.get("answer_ready") for hit in hits)
                answer = safe_response(method(query, **kwargs))
            else:
                prompt = (
                    "당신은 선원의 업무지원 도우미이다. 한국어로 명확하게 답한다. "
                    "제공된 근거 번호 [1], [2]를 표시하고 근거에 없는 규정을 만들지 않는다.\n"
                    "<reference_json>\n"
                    + json_dump({"intent": intent, "query": query, "context": context, "tool_result": results, "evidence": hits})
                    + "\n</reference_json>"
                )
                parameters = inspect.signature(method).parameters
                kwargs = {"use_thinking": False} if "use_thinking" in parameters else {}
                if "use_thinking_mode" in parameters:
                    kwargs["use_thinking_mode"] = False
                answer = safe_response(method(prompt, **kwargs))
            if not answer:
                raise UserError("추론 서버가 빈 답변을 반환했습니다.")
        except Exception as exc:
            if not results and not hits:
                raise
            generation_error = str(exc)
            if hits:
                source_only = True
                answer = rule_evidence_brief(hits)
                warnings.insert(0, "모델 설명을 표시하지 못한 이유: " + generation_error)
                trace.append("검색 완료 · 규정 원문 발췌 표시")
            else:
                answer = "운항 계산 결과를 확인하세요."
                warnings.insert(0, "모델 설명을 표시하지 못한 이유: " + generation_error)
                trace.append("설명 생성 실패 · 운항 계산 결과 표시")

        diagnostics_info = getattr(router, "last_generation_stats", {}) if callable(grounded_method) and not generation_error else {}
        diagnostics_info = diagnostics_info if isinstance(diagnostics_info, dict) else {}
        if diagnostics_info:
            jobs().audit(job_id, "generation", diagnostics_info)

        sent = diagnostics_info.get("used_citations")
        cited = diagnostics_info.get("cited_citations") or _extract_citations(answer, len(hits))
        if not cited and hits and not generation_error and not diagnostics_info.get("insufficient_evidence") and intent in {"RAG", "HYBRID"}:
            # 인용 표기가 누락되었더라도 답변을 파기하지 않고 경고 배너와 함께 표시한다.
            warnings.append("답변 본문에 근거 번호([1], [2])가 명시되지 않았습니다. 아래 원문 패널에서 해당 조항을 함께 확인하세요.")
            trace.append("근거 번호 미표기 · 경고 안내와 함께 설명 표시")
        elif not generation_error and not source_only and intent in {"RAG", "HYBRID"} and hits:
            number_warning = False
            if diagnostics_info.get("claim_validation") is True:
                number_warning = "UNVERIFIED_NUMBER_WARNING" in (diagnostics_info.get("validation_issues") or [])
            else:
                check_numbers = getattr(router, "answer_numbers_allowed", None)
                if callable(check_numbers) and cited:
                    cited_hits = [{**hits[i - 1], "citation": i} for i in cited if 1 <= i <= len(hits)]
                    check_params = inspect.signature(check_numbers).parameters
                    check_kwargs = {}
                    if "query" in check_params:
                        check_kwargs["query"] = query
                    if "tool_result" in check_params and results:
                        check_kwargs["tool_result"] = results
                    number_warning = not check_numbers(answer, cited_hits, **check_kwargs)
            if number_warning:
                warnings.append("설명에 원문 표기와 다른 형식의 숫자가 포함되어 있습니다. 정확한 기준 수치는 아래 규정 원문에서 확인하세요.")
                trace.append("수치 형식 차이 감지 · 경고와 함께 설명 유지")
            trace.append("설명 생성 완료 · 수치 표와 근거는 별도 원본 표시")

        if intent == "HYBRID" and results:
            advice_checker = getattr(BACKENDS.get("router"), "is_operational_advice", None)
            if callable(advice_checker) and advice_checker(query):
                snapshot_parts = [
                    (f"Window {context['start_time'][:10]} to {context['end_time'][:10]}" if english else f"조회 기간 {context['start_time'][:10]}~{context['end_time'][:10]}")
                ]
                if period_note:
                    snapshot_parts.append(period_note)
                if number(results.get("co2_emissions_mt")) is not None:
                    snapshot_parts.append(f"CO₂ {fmt(results['co2_emissions_mt'], 2)} tCO₂")
                if number(results.get("total_fuel_mt")) is not None:
                    snapshot_parts.append((f"Total fuel {fmt(results['total_fuel_mt'], 2)} t" if english else f"총연료 {fmt(results['total_fuel_mt'], 2)} t"))
                if number(results.get("attained_cii")) is not None:
                    grade = results.get("cii_rating") or ("Not calculated" if english else "미산출")
                    snapshot_parts.append(
                        f"Period CII {fmt(results['attained_cii'], 4)} (ref {grade})"
                        if english else
                        f"기간 CII {fmt(results['attained_cii'], 4)} (참고 {grade})"
                    )
                header = "**Operational Performance Snapshot**" if english else "**본선 운항 실적 요약**"
                answer = (
                    f"{header} (" + " · ".join(snapshot_parts) + ")\n\n"
                    + answer
                )
            else:
                brief = (
                    fuelcast_backend().briefing(results, raw_user_query, period_note=period_note)
                    if results.get("time_basis") == "DISPLAY_OFFSET"
                    else standard_briefing(results, raw_user_query, period_note=period_note)
                )
                reg_header = "Regulatory Explanation" if english else "규정 근거 설명"
                answer = brief + f"\n\n{reg_header}\n\n" + answer

        if diagnostics_info.get("insufficient_evidence"):
            answer_state = "partial" if cited else "no_evidence"
            trace.append("제공된 원문에서 일부 또는 전체 직접 근거가 부족함을 안내")
        elif diagnostics_info.get("partial_answer"):
            answer_state = "partial"
        if source_only:
            answer_state = "sources_only"

    comparison = None
    if results and payload.get("comparison_context"):
        other = payload["comparison_context"]
        compared = calculate(other)
        comparison = {
            "primary": history.selection(context),
            "other": history.selection(other),
            "rows": chat_scope.compare_rows(results, compared, english=english),
        }
        trace.append("두 조회 구간을 같은 선박·계산 기준으로 각각 집계")
        if english:
            patterns = [
                ("Period CII", r"CII"),
                ("CO₂ Emissions", r"CO[₂2]|carbon\s+dioxide"),
                ("Distance", r"distance|voyage"),
                ("Average SOG", r"\bsog\b|speed"),
                ("Average STW", r"\bstw\b"),
                ("Average RPM", r"\brpm\b"),
                ("Average Power", r"power"),
                ("ETS Reference Cost", r"cost|price"),
                ("ETS Reference Allowance", r"ETS|allowance|eua"),
                ("EEOI", r"EEOI"),
                ("Total Fuel", r"fuel"),
            ]
        else:
            patterns = [
                ("기간 CII", r"CII"),
                ("CO₂ 배출량", r"CO[₂2]|이산화탄소"),
                ("운항 거리", r"거리"),
                ("평균 대지속력", r"속력"),
                ("평균 대수속력", r"대수"),
                ("평균 회전수", r"회전수|rpm"),
                ("평균 출력", r"출력"),
                ("ETS 참고 비용", r"비용|단가"),
                ("ETS 참고량", r"ETS|배출권"),
                ("EEOI", r"EEOI"),
                ("총연료", r"연료"),
            ]
        focus = next((label for label, pattern in patterns if re.search(pattern, query, re.I)), None)
        rows = comparison["rows"]
        if focus:
            rows.sort(key=lambda row: row[0] != focus)
        if rows:
            def _period_label(scope_dict):
                s_dt, e_dt = parse_utc(scope_dict["start_time"]), parse_utc(scope_dict["end_time"])
                if (
                    (e_dt - s_dt).total_seconds() < 86400 * 2
                    or s_dt.strftime("%H:%M") != "00:00"
                    or e_dt.strftime("%H:%M") != "00:00"
                ):
                    return f"{scope_dict['start_time'][:16]}~{scope_dict['end_time'][:16]}"
                return f"{scope_dict['start_time'][:10]}~{scope_dict['end_time'][:10]}"

            name, left, right, diff, unit = rows[0]
            a, b = _period_label(context), _period_label(other)
            answer = (
                (
                    f"{name} comparison: {left} {unit} for {a} vs. {right} {unit} for {b} (difference: {diff} {unit}).\n\n"
                    if english else
                    f"{name} 비교 결과는 {a} 구간 {left} {unit}, "
                    f"{b} 구간 {right} {unit}입니다. 두 구간의 차이는 {diff} {unit}입니다.\n\n"
                )
                + answer
            )

    return {
        "intent": intent,
        "answer": answer,
        "answer_state": answer_state,
        "tool_result": results,
        "hits": hits,
        "warnings": list(dict.fromkeys(w for w in warnings if w)),
        "trace": trace,
        "context": context,
        "source_only": source_only,
        "sent_citations": sent,
        "cited_citations": cited,
        "resolved_query": query,
        "comparison": comparison,
    }


def _use_saved_or_calculate(context, saved):
    if isinstance(saved, dict) and saved:
        if saved.get("ship_id") not in (None, context["ship_id"]):
            raise UserError("저장된 계산 결과의 선박 ID가 요청과 일치하지 않습니다.")
        result = dict(saved)
        if "ui_source_quality" not in result:
            quality = result.get("data_quality")
            if isinstance(quality, dict) and isinstance(quality.get("complete"), bool):
                result["ui_source_quality"] = {
                    "complete": quality["complete"],
                    "message": (
                        f"운항 엔진 품질 검사 · 유효 구간 {quality.get('covered_hours', '미제공')}시간 / "
                        f"요청 {quality.get('requested_hours', '미제공')}시간"
                    ),
                }
            else:
                result["ui_source_quality"] = source_quality(context)
        return result
    return calculate(context)


def build_report(job_id, payload):
    context = payload["context"]
    context = validated_context(
        context["ship_id"],
        context.get("voyage_id"),
        context["start_time"],
        context["end_time"],
        analysis_profile=context.get("analysis_profile"),
    )
    if not payload.get("review_ack"):
        raise UserError("초안 검토 안내에 동의해 주세요.")
    kind = payload["report_type"]
    saved_tool_result = payload.get("saved_tool_result")
    output_root = Path(OUTPUT_DIR).resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    if context["vessel"].get("time_basis") == "DISPLAY_OFFSET":
        if kind not in {"공개 운항자료 분석", "정오보고서 초안", "EU MRV 항차 초안"}:
            raise UserError("지원하지 않는 보고서 유형")
        engine = fuelcast_backend()
        result = _use_saved_or_calculate(context, saved_tool_result)
        daily = engine.daily_totals(
            DB_PATH, context["ship_id"], context["start_time"], context["end_time"], context["analysis_profile"]
        )
        path = Path(engine.build_analysis_report(result, daily, output_root, job_id, kind)).resolve()
        return {
            "path": str(path),
            "report_type": kind,
            "context": context,
            "tool_result": result,
            "warnings": data_warnings(result, context),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }
    if kind == "공개 운항자료 분석":
        raise UserError("이 서식은 FuelCast 공개자료에 적용됩니다. 운영 데이터는 정오·MRV 서식을 선택하세요.")
    if kind == "EU MRV 항차 초안":
        voyage = context.get("voyage")
        if not voyage or not voyage.get("arrival_time"):
            raise UserError("MRV 항차 초안은 입항 시각이 기록된 항차를 선택해야 합니다.")
        if (
            parse_utc(context["start_time"]) != parse_utc(voyage["departure_time"])
            or parse_utc(context["end_time"]) != parse_utc(voyage["arrival_time"])
        ):
            raise UserError("MRV 항차 초안은 출항~입항 전체 구간으로 설정해 주세요.")
    result = _use_saved_or_calculate(context, saved_tool_result)
    if result.get("is_telemetry_gap_detected") or result.get("gap_detected"):
        raise UserError("결측 구간이 포함되어 보고서 빌드를 보류했습니다. 운항 데이터 품질을 확인해 주세요.")
    if not result["ui_source_quality"]["complete"]:
        raise UserError("원본 데이터 품질 확인이 필요해 빌드를 보류했습니다. " + result["ui_source_quality"]["message"])
    if kind == "EU MRV 항차 초안" and result.get("schema_version") == "maritime-tool/2.0" and not result.get("mrv_ghg_complete"):
        raise UserError("MRV 초안에 필요한 가스별 배출량이 아직 연결되지 않았습니다. CH4·N2O를 0으로 채우지 않고 생성을 보류합니다.")
    builder = BACKENDS.get("report")
    if getattr(builder, "output_dir", None) != output_root:
        from src.report_builder import WordReportBuilder
        builder = WordReportBuilder(output_dir=str(output_root))
    method_name = "build_noon_report" if kind == "정오보고서 초안" else "build_mrv_voyage_report"
    method = getattr(builder, method_name, None)
    if not callable(method):
        raise UserError(f"보고서 엔진에 {method_name} 함수가 필요합니다. 다른 서식으로 대체하지 않습니다.")
    data = {
        **result,
        "ship_id": context["ship_id"],
        "vessel": context["vessel"],
        "voyage_id": context.get("voyage_id"),
        "voyage": context.get("voyage"),
        "start_time": context["start_time"],
        "end_time": context["end_time"],
        "report_status": "DRAFT",
        "data_as_of_utc": context["end_time"],
        "job_id": job_id,
        "generated_at_utc": utc_now().isoformat(),
        "ui_warnings": data_warnings(result, context),
    }
    if kind == "EU MRV 항차 초안" and result.get("schema_version") == "maritime-tool/2.0":
        gases = result["ets"]
        # CII의 연료 CF 계산 CO2와 MRV의 가스별 검증 질량은 서로 다른 산정 자료다.
        data["cii_co2_emissions_mt"] = data["co2_emissions_mt"]
        data["cii_co2_emissions_mt_exact"] = result.get("exact_values", {}).get("co2_emissions_mt")
        for field in ("co2_emissions_mt", "ch4_emissions_mt", "n2o_emissions_mt", "co2e_emissions_mt"):
            data[field] = gases[field]
        data["exact_values"] = {
            **result.get("exact_values", {}),
            **gases.get("gas_mass_exact", {}),
            "co2e_emissions_mt": gases.get("co2e_emissions_mt_exact"),
        }
    prefix = "Noon" if kind == "정오보고서 초안" else "MRV"
    if result.get("is_simulated"):
        prefix += "_SIMULATION"
    filename = f"{prefix}_DRAFT_{job_id}.docx"
    path = Path(method(data, filename)).resolve()
    if not path.is_relative_to(output_root) or not path.is_file() or path.suffix.lower() != ".docx":
        raise UserError("보고서 출력 경로 또는 DOCX 파일을 확인할 수 없습니다.")
    if not getattr(builder, "handles_draft_metadata", False):
        _append_legacy_report_metadata(path, data, context, job_id, result)
    return {
        "path": str(path),
        "report_type": kind,
        "context": context,
        "tool_result": result,
        "warnings": data["ui_warnings"],
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def _append_legacy_report_metadata(path, data, context, job_id, result):
    """구형 생성기에만 초안 표기를 보충한다. 새 생성기의 서식·추적값은 보존한다."""
    try:
        from docx import Document

        doc = Document(path)
        label = doc.add_paragraph("DRAFT / 검토용 초안 · 승인된 제출 문서가 아님")
        label.runs[0].bold = True
        doc.add_paragraph(f"집계 구간 (UTC): {context['start_time']} ~ {context['end_time']}")
        doc.add_paragraph(f"작업 ID: {job_id}")
        if result.get("is_simulated"):
            doc.add_paragraph("SIMULATION / 시뮬레이션 데이터로 만든 시험 문서 · 실제 운항 실적이 아님")
        for warning in data["ui_warnings"]:
            doc.add_paragraph(warning)
        doc.save(path)
    except ImportError as exc:
        raise UserError("DOCX 초안 표기를 위해 python-docx가 필요합니다.") from exc


def build_app():
    from src.chat_web import create_app

    return create_app(sys.modules[__name__])


def main():
    import uvicorn

    local_ollama_url()
    uvicorn.run(
        build_app(),
        host=os.getenv("MARITIME_HOST", "127.0.0.1"),
        port=int(os.getenv("MARITIME_PORT", "7860")),
        access_log=False,
    )


if __name__ == "__main__":
    main()
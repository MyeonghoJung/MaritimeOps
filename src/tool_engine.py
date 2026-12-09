"""선박 운항 수치 도구. Python 3.10+ / 표준 라이브러리만 사용한다.

프로젝트의 src/tool_engine.py를 교체한다. 원본 DB는 생성·수정하지 않는다.
기존 calculate_cii_and_emissions(ship_id, start_time, end_time) 호출을 유지한다.

산정 범위:
* UTC 구간의 선속(kn), 연료 질량 유량(t/h)을 사다리꼴 적분한다.
* 요청 경계와 정확히 일치하는 표본이 없으면 해당 경계를 외삽하지 않는다.
* 2시간 이상 간격, 품질 플래그, NULL/음수/비유한 값, 중복 시각을 제외한다.
* 결측이 있으면 유효 구간의 부분합만 반환하고 CII 판정은 보류한다.
* CII는 G1/G2/G3/G4 기준의 보정 전 참고값이다. G5 보정·DCS 검증을 대체하지 않는다.
* VLSFO라는 황 함량 명칭만으로 CF를 확정할 수 없다. 기본 3.114는 HFO 가정이다.
* EU ETS는 검증된 항로 범위와 가스별 배출량이 제공된 경우에만 참고량을 계산한다.
* db_init.py의 승인된 fuel_factor_profiles / verified_emission_periods가 있으면
  요청 구간과 일치하는 자료를 읽기 전용으로 연결한다. DRAFT·시뮬레이션은 승인값으로 사용하지 않는다.
* UI 호환 숫자는 float, 계산 원본은 exact_values의 Decimal 문자열이다.
  정확한 십진 연산은 센서 측정 오차나 수치 적분의 물리적 근사 오차를 없애지 않는다.

배출계수 확정 예:
    engine = MaritimeToolEngine(
        db_path="data/maritime_ops.db",
        fuel_factors={"VLSFO": "3.114", "LSMGO": "3.206", "LNG": "2.750"},
        fuel_factor_version="선내 승인 연료분류/계수표의 실제 버전",
        fuel_factors_confirmed=True,
    )
LNG를 사용하지 않는 것이 확인된 선박은 active_fuels=("VLSFO", "LSMGO")로 명시할 수 있다.
설정이 없으면 세 연료 필드를 모두 요구한다. 열이 없다는 이유로 소비량을 0으로 만들지 않는다.

내장 기준 검토일: 2026-10-14. 이후 규정 개정 시 계수·프로파일과 출처를 함께 갱신한다.
공식 근거:
 G1 MEPC.352(78), G2 MEPC.353(78), G4 MEPC.354(78),
 G3 MEPC.338(76) + MEPC.400(83), CF MEPC.364(79).
 EU: Directive 2003/87/EC as amended, EC maritime ETS FAQ;
 MRV GWP: EU 2020/1044, EC MRV Guidance Document 1 (November 2025).
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

try:
    from . import standard_efficiency
    from .time_keys import TELEMETRY_TIME, key_sql, microseconds
except ImportError:
    import standard_efficiency
    from time_keys import TELEMETRY_TIME, key_sql, microseconds

UTC = timezone.utc
ZERO = Decimal("0")
ONE = Decimal("1")
PRECISION = 34
FUEL_COLUMNS = MappingProxyType({
    "VLSFO": "foc_vlsfo_flow_t_h",
    "LSMGO": "foc_lsmgo_flow_t_h",
    "LNG": "foc_lng_flow_t_h",
})
DEFAULT_CF = MappingProxyType({"VLSFO": "3.114", "LSMGO": "3.206", "LNG": "2.750"})
CII_Z = MappingProxyType({2023: "5", 2024: "7", 2025: "9", 2026: "11",
                         2027: "13.625", 2028: "16.250", 2029: "18.875", 2030: "21.500"})
SOURCES = MappingProxyType({
    "G1": "https://wwwcdn.imo.org/localresources/en/KnowledgeCentre/IndexofIMOResolutions/MEPCDocuments/MEPC.352(78).pdf",
    "G2": "https://wwwcdn.imo.org/localresources/en/KnowledgeCentre/IndexofIMOResolutions/MEPCDocuments/MEPC.353(78).pdf",
    "G3": "https://wwwcdn.imo.org/localresources/en/OurWork/Environment/Documents/MEPC%2083-17-Add.1%20-%20Annex%204.pdf",
    "G4": "https://wwwcdn.imo.org/localresources/en/OurWork/Environment/Documents/Air%20pollution/MEPC.354(78).pdf",
    "CF": "https://wwwcdn.imo.org/localresources/en/KnowledgeCentre/IndexofIMOResolutions/MEPCDocuments/MEPC.364(79).pdf",
    "ETS": "https://climate.ec.europa.eu/areas-action/transport-decarbonisation/reducing-emissions-shipping-sector/faq-maritime-transport-eu-emissions-trading-system-ets_en",
    "GWP": "https://climate.ec.europa.eu/document/download/31875b4f-39b9-4cde-a4e2-fbb8f65ee703_en?filename=policy_transport_shipping_gd1_maritime_en.pdf",
})
PROFILE_VERSION = "IMO-G1-G2-G4-2022_G3-MEPC40083_2026-10-14"
ALIASES = MappingProxyType({
    "container": "container", "container ship": "container", "container ships": "container", "컨테이너선": "container",
    "bulk": "bulk", "bulk carrier": "bulk", "bulk carriers": "bulk", "벌크선": "bulk", "산적화물선": "bulk",
    "tanker": "tanker", "oil tanker": "tanker", "chemical tanker": "tanker", "탱커선": "tanker", "유조선": "tanker",
    "gas carrier": "gas", "가스운반선": "gas", "lng carrier": "lng", "lng운반선": "lng",
    "general cargo": "general", "general cargo ship": "general", "일반화물선": "general",
    "refrigerated cargo carrier": "refrigerated", "냉동화물선": "refrigerated",
    "combination carrier": "combination", "겸용선": "combination",
    "ro-ro cargo ship (vehicle carrier)": "vehicle", "vehicle carrier": "vehicle", "자동차운반선": "vehicle",
    "ro-ro cargo ship": "roro", "로로화물선": "roro",
    "ro-ro passenger ship": "ropax", "로로여객선": "ropax",
    "cruise passenger ship": "cruise", "크루즈여객선": "cruise",
})


class ToolEngineError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _utc(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        stamp = value
    elif isinstance(value, str) and value.strip():
        try:
            stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise ToolEngineError("INVALID_TIMESTAMP", "UTC 시각 형식이 잘못되었습니다.") from exc
    else:
        raise ToolEngineError("INVALID_TIMESTAMP", "UTC 시각을 입력해 주세요.")
    return stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)


def _stamp(value: datetime) -> str:
    # 입력에 마이크로초가 있는 경우 보존한다.
    return value.astimezone(UTC).isoformat(sep=" ", timespec="microseconds" if value.microsecond else "seconds")


def _seconds(delta: timedelta) -> Decimal:
    return Decimal(delta.days * 86400 + delta.seconds) + Decimal(delta.microseconds) / Decimal("1000000")


def _decimal(value: Any, label: str, *, positive: bool = False) -> Decimal:
    if value is None or isinstance(value, bool):
        raise ToolEngineError("INVALID_VALUE", f"{label} 값이 없거나 숫자가 아닙니다.")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ToolEngineError("INVALID_VALUE", f"{label} 값이 숫자가 아닙니다.") from exc
    if not result.is_finite() or result < ZERO or (positive and result <= ZERO):
        raise ToolEngineError("INVALID_VALUE", f"{label} 값의 부호 또는 유한성을 확인해 주세요.")
    return result


def _public(value: Decimal | None) -> float | None:
    if value is None:
        return None
    result = float(value)
    if not math.isfinite(result):
        raise ToolEngineError("NUMERIC_RANGE", "수치 범위가 출력 가능한 범위를 벗어났습니다.")
    return result


def _exact(value: Decimal | None) -> str | None:
    return format(value, "f") if value is not None else None


def _year(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolEngineError("INVALID_YEAR", "배출연도는 정수로 입력해 주세요.")
    return value


def _circular_mean_deg(values: list[Decimal]) -> float | None:
    if not values:
        return None
    floats = [float(v) for v in values]
    sin_sum = sum(math.sin(math.radians(v)) for v in floats)
    cos_sum = sum(math.cos(math.radians(v)) for v in floats)
    if math.hypot(cos_sum, sin_sum) / len(floats) < 1e-9:
        return None
    angle = math.degrees(math.atan2(sin_sum, cos_sum)) % 360.0
    return 0.0 if abs(angle - 360.0) < 1e-9 or abs(angle) < 1e-9 else angle


class MaritimeToolEngine:
    def __init__(self, db_path: str = "data/maritime_ops.db", *,
                 fuel_factors: Mapping[str, Any] | None = None,
                 fuel_factor_version: str | None = None,
                 fuel_factors_confirmed: bool = False,
                 active_fuels: tuple[str, ...] | list[str] | None = None,
                 gap_threshold_hours: Any = "2", query_timeout_seconds: float = 30,
                 max_samples: int = 1_000_000):
        self.db_path = str(Path(db_path).expanduser().resolve())
        self.active_fuels = tuple(active_fuels) if active_fuels is not None else tuple(FUEL_COLUMNS)
        if not self.active_fuels or len(set(self.active_fuels)) != len(self.active_fuels) or any(
                fuel not in FUEL_COLUMNS for fuel in self.active_fuels):
            raise ToolEngineError("INVALID_CONFIG", "active_fuels에는 중복 없는 지원 연료명을 지정해 주세요.")
        if fuel_factors is not None and not (fuel_factor_version and fuel_factor_version.strip()):
            raise ToolEngineError("INVALID_CONFIG", "사용자 지정 배출계수에는 근거 버전이 필요합니다.")
        if fuel_factors_confirmed and fuel_factors is None:
            raise ToolEngineError("INVALID_CONFIG", "계수 확인 완료 표시는 명시적인 계수·버전과 함께 사용해 주세요.")
        raw = dict(DEFAULT_CF) if fuel_factors is None else dict(fuel_factors)
        if set(raw) - set(FUEL_COLUMNS) or any(fuel not in raw for fuel in self.active_fuels):
            raise ToolEngineError("INVALID_CONFIG", "활성 연료의 배출계수를 모두 지정해 주세요.")
        self.fuel_factors = MappingProxyType({fuel: _decimal(raw[fuel], fuel + " CF", positive=True)
                                             for fuel in self.active_fuels})
        self.fuel_factor_version = fuel_factor_version or "MEPC36479-nominal-HFO-as-VLSFO-v1"
        self.fuel_factors_confirmed = bool(fuel_factors_confirmed)
        self.gap_threshold_seconds = _decimal(gap_threshold_hours, "결측 기준", positive=True) * Decimal("3600")
        if self.gap_threshold_seconds > Decimal("7200"):
            raise ToolEngineError("INVALID_CONFIG", "보고서 설계상 2시간 이상 구간은 반드시 제외해야 합니다.")
        if not math.isfinite(float(query_timeout_seconds)) or query_timeout_seconds <= 0:
            raise ToolEngineError("INVALID_CONFIG", "조회 제한 시간은 양수여야 합니다.")
        if isinstance(max_samples, bool) or not isinstance(max_samples, int) or max_samples < 2:
            raise ToolEngineError("INVALID_CONFIG", "조회 표본 한도는 2 이상의 정수여야 합니다.")
        self.query_timeout_seconds = float(query_timeout_seconds)
        self.max_samples = max_samples

    @contextmanager
    def _connection(self):
        path = Path(self.db_path)
        if not path.is_file():
            raise ToolEngineError("DB_NOT_FOUND", "운항 DB를 찾을 수 없습니다. DB 경로를 확인해 주세요.")
        conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True,
                               timeout=min(self.query_timeout_seconds, 5))
        conn.row_factory = sqlite3.Row
        deadline = time.monotonic() + self.query_timeout_seconds
        try:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA busy_timeout=3000")
            conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
            conn.execute("BEGIN")  # 제원과 시계열을 같은 읽기 스냅샷으로 조회한다.
            yield conn, deadline
        finally:
            conn.set_progress_handler(None, 0)
            conn.close()

    @staticmethod
    def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
        if table not in {"vessel_particulars", "telemetry_timeseries", "voyage_summary"}:
            raise ToolEngineError("INVALID_TABLE", "허용되지 않은 테이블입니다.")
        columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if not columns:
            raise ToolEngineError("SCHEMA_MISSING_TABLE", f"DB에 {table} 테이블이 없습니다.")
        return columns

    def calculate_dt_hours(self, t1_str: str, t2_str: str) -> float:
        difference = _utc(t2_str) - _utc(t1_str)
        if difference.total_seconds() <= 0:
            raise ToolEngineError("TIME_ORDER", "시계열 시각은 엄격히 증가해야 합니다.")
        with localcontext() as ctx:
            ctx.prec = PRECISION
            return _public(_seconds(difference) / Decimal("3600"))

    def _load_fuel_profile(self, conn, vessel, start, end):
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fuel_factor_profiles'").fetchone()
        if not exists or vessel.get("is_simulated") == 1:
            return None
        rows = conn.execute(f'''SELECT * FROM fuel_factor_profiles WHERE ship_id=?
            AND review_status='APPROVED' AND is_simulated=0
            AND {key_sql("valid_from_utc")}<? AND {key_sql("valid_to_utc")}>?''',
            (vessel["ship_id"], microseconds(end), microseconds(start))).fetchall()
        if not rows:
            return None
        if len(rows) != 1:
            raise ToolEngineError("FUEL_PROFILE_CONFLICT", "집계 기간에 여러 승인 연료 계수가 적용됩니다. 계수 적용 기간별로 나누어 집계해 주세요.")
        row = dict(rows[0])
        if _utc(row["valid_from_utc"]) > start or _utc(row["valid_to_utc"]) < end:
            raise ToolEngineError("FUEL_PROFILE_COVERAGE", "승인된 연료 계수의 유효 기간이 집계 기간 전체를 포함하지 않습니다.")
        if not row.get("approved_by") or not row.get("approved_at_utc") or not row.get("source_ref"):
            raise ToolEngineError("FUEL_PROFILE_REVIEW", "연료 계수 승인 근거가 불완전합니다.")
        try:
            active = json.loads(row["active_fuels_json"])
            factors = json.loads(row["fuel_factors_json"])
        except (ValueError, TypeError) as exc:
            raise ToolEngineError("FUEL_PROFILE_JSON", "승인 연료 계수의 JSON을 확인해 주세요.") from exc
        if not isinstance(active, list) or not active or any(not isinstance(fuel, str) or fuel not in FUEL_COLUMNS for fuel in active) or len(active) != len(set(active)):
            raise ToolEngineError("FUEL_PROFILE_JSON", "승인 활성 연료 목록이 잘못되었습니다.")
        if not isinstance(factors, dict) or any(fuel not in factors for fuel in active) or set(factors)-set(FUEL_COLUMNS):
            raise ToolEngineError("FUEL_PROFILE_JSON", "승인 연료의 CF가 누락되었거나 지원하지 않는 연료가 있습니다.")
        if not str(row.get("factor_version") or "").strip():
            raise ToolEngineError("FUEL_PROFILE_VERSION", "승인 연료 계수의 버전이 없습니다.")
        return {"active_fuels": tuple(active), "factors": {fuel: _decimal(factors[fuel], fuel+" CF", positive=True) for fuel in active},
                "version": row["factor_version"], "profile_id": row["profile_id"], "source_ref": row["source_ref"]}

    @staticmethod
    def _load_ets_period(conn, ship_id, start, end, voyage_id):
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='verified_emission_periods'").fetchone():
            return None, None
        rows = conn.execute(f'''SELECT * FROM verified_emission_periods WHERE ship_id=?
            AND review_status='APPROVED' AND is_simulated=0
            AND {key_sql("start_time_utc")}=? AND {key_sql("end_time_utc")}=?''',
            (ship_id, microseconds(start), microseconds(end))).fetchall()
        if not rows:
            return None, None
        if len(rows) != 1:
            return None, "동일 구간의 승인 MRV 자료가 여러 건입니다. 적용 자료를 확정해야 합니다."
        row = dict(rows[0])
        if voyage_id and row.get("voyage_id") != voyage_id:
            return None, "승인 MRV 자료의 항차 ID가 선택 항차와 일치하지 않습니다."
        if not all(row.get(field) for field in ("approved_by", "approved_at_utc", "measurement_source_ref", "scope_source_ref")):
            return None, "승인 MRV 자료의 검토자 또는 근거가 불완전합니다."
        context = {"ship_id": row["ship_id"], "start_time": row["start_time_utc"], "end_time": row["end_time_utc"],
                   "emissions_year": row["emissions_year"], "co2_emissions_mt": row["co2_emissions_mt"],
                   "ch4_emissions_mt": row["ch4_emissions_mt"], "n2o_emissions_mt": row["n2o_emissions_mt"],
                   "scope_fraction": row["scope_fraction"], "scope_verified": row["scope_verified"] == 1,
                   "emissions_verified": row["emissions_verified"] == 1, "policy_version": row["policy_version"],
                   "period_id": row["period_id"], "measurement_source_ref": row["measurement_source_ref"], "scope_source_ref": row["scope_source_ref"]}
        return context, None

    @staticmethod
    def _base(ship_id, start_time, end_time):
        return {"schema_version": "maritime-tool/2.0", "ship_id": ship_id,
                "start_time": start_time, "end_time": end_time, "ship_type": None,
                "total_vlsfo_mt": None, "total_lsmgo_mt": None, "total_lng_mt": None,
                "total_fuel_mt": None, "co2_emissions_mt": None, "total_distance_nm": None,
                "attained_cii": None, "required_cii": None, "reference_cii": None,
                "cii_rating": None, "cii_rating_status": "NOT_CALCULATED",
                "cii_unit": None, "eu_ets_allowance_eua": None,
                "eeoi": None, "eeoi_unit": None, "eeoi_source_ref": "",
                "eexi_attained": None, "eexi_required": None, "eexi_source_ref": "",
                "is_telemetry_gap_detected": False, "data_quality": {}, "warnings": [],
                "average_sog_kn": None, "average_stw_kn": None, "average_rpm": None,
                "average_power_kw": None, "stats": {}, "latest_telemetry": None,
                "exact_values": {}, "is_official_submission_ready": False,
                "status": "FAILED", "message": "계산하지 않았습니다."}

    def calculate_cii_and_emissions(self, ship_id: str, start_time: str, end_time: str, *,
                                    voyage_id: str | None = None, reporting_year: int | None = None,
                                    ets_context: Mapping[str, Any] | None = None) -> dict:
        """운항 부분합·보정 전 CII 참고값. 실패도 일관된 JSON dict로 반환한다."""
        result = self._base(ship_id, start_time, end_time)
        try:
            if not isinstance(ship_id, str) or not ship_id.strip():
                raise ToolEngineError("INVALID_SHIP_ID", "선박 식별자를 입력해 주세요.")
            start, end = _utc(start_time), _utc(end_time)
            if start >= end:
                raise ToolEngineError("INVALID_PERIOD", "종료 시각은 시작 시각보다 뒤여야 합니다.")
            if reporting_year is not None:
                _year(reporting_year)
            result.update(start_time=_stamp(start), end_time=_stamp(end))
            with localcontext() as ctx:
                ctx.prec = PRECISION
                with self._connection() as (conn, deadline):
                    vessel_cols = self._columns(conn, "vessel_particulars")
                    if not {"ship_id", "ship_type"}.issubset(vessel_cols):
                        raise ToolEngineError("SCHEMA_MISSING_COLUMNS", "선박 제원에 ship_id·ship_type이 필요합니다.")
                    vessel = conn.execute("SELECT * FROM vessel_particulars WHERE ship_id=?", (ship_id,)).fetchone()
                    if not vessel:
                        raise ToolEngineError("SHIP_NOT_FOUND", "선택한 선박이 운항 DB에 없습니다.")
                    vessel = dict(vessel)
                    result["ship_type"] = vessel["ship_type"]
                    profile = self._load_fuel_profile(conn, vessel, start, end)
                    active_fuels = profile["active_fuels"] if profile else self.active_fuels
                    fuel_factors = profile["factors"] if profile else self.fuel_factors
                    factor_version = profile["version"] if profile else self.fuel_factor_version
                    factors_confirmed = bool(profile) or self.fuel_factors_confirmed
                    if voyage_id:
                        self._validate_voyage(conn, ship_id, voyage_id, start, end)
                    columns = self._columns(conn, "telemetry_timeseries")
                    required = {"ship_id", "timestamp_utc", "sog", "data_quality_flag"}
                    required.update(FUEL_COLUMNS[f] for f in active_fuels)
                    missing = required - columns
                    if missing:
                        raise ToolEngineError("SCHEMA_MISSING_COLUMNS", "시계열 필드가 없습니다: " + ", ".join(sorted(missing)))
                    invalid = conn.execute(f"""SELECT 1 FROM telemetry_timeseries
                        WHERE ship_id=? AND (timestamp_utc IS NULL OR {TELEMETRY_TIME} IS NULL) LIMIT 1""",
                        (ship_id,)).fetchone()
                    if invalid:
                        raise ToolEngineError("INVALID_SOURCE_TIMESTAMP", "선박 원본 로그에 해석 불가능한 시각이 있습니다. 기간에 포함되는지 먼저 확인해야 합니다.")
                    fields = ["timestamp_utc", "sog", "data_quality_flag"] + [FUEL_COLUMNS[f] for f in active_fuels]
                    fields.extend(column for column in FUEL_COLUMNS.values() if column in columns and column not in fields)
                    optional_fields = (
                        "stw", "me_rpm", "me_power_kw", "heading", "latitude", "longitude",
                        "wind_speed_kn", "wave_height_m", "air_temperature_c", "data_source", "is_simulated",
                    )
                    fields.extend(field for field in optional_fields if field in columns and field not in fields)
                    # 열 이름은 고정 화이트리스트이며 값은 모두 바인딩한다.
                    cursor = conn.execute(f"""SELECT {', '.join(fields)} FROM telemetry_timeseries
                        WHERE ship_id=? AND {TELEMETRY_TIME} BETWEEN ? AND ?
                        ORDER BY {TELEMETRY_TIME}, timestamp_utc LIMIT ?""",
                        (ship_id, microseconds(start), microseconds(end), self.max_samples + 1))
                    telemetry_summary = {}
                    totals, quality = self._integrate(
                        cursor, start, end, deadline,
                        active_fuels=active_fuels, telemetry_out=telemetry_summary,
                    )
                    stored_ets, ets_warning = self._load_ets_period(conn, ship_id, start, end, voyage_id) if ets_context is None else (None, None)
                    declared_eff = standard_efficiency.read_inputs(conn, ship_id, _stamp(start), _stamp(end))
                result["data_quality"] = quality
                result["is_telemetry_gap_detected"] = not quality["complete"]
                for key in ("average_sog_kn", "average_stw_kn", "average_rpm", "average_power_kw", "stats", "latest_telemetry"):
                    result[key] = telemetry_summary.get(key)
                if quality["accepted_intervals"] == 0:
                    raise ToolEngineError("NO_VALID_INTERVALS", "집계할 수 있는 유효한 시계열 구간이 없습니다.")
                co2 = sum((totals[f] * fuel_factors[f] for f in active_fuels), ZERO)
                result["total_distance_nm"] = _public(totals["distance"])
                result["total_fuel_mt"] = _public(sum((totals[f] for f in active_fuels), ZERO))
                result["co2_emissions_mt"] = _public(co2)
                exact = {"total_distance_nm": _exact(totals["distance"]),
                         "total_fuel_mt": _exact(sum((totals[f] for f in active_fuels), ZERO)),
                         "co2_emissions_mt": _exact(co2)}
                for fuel in FUEL_COLUMNS:
                    key = "total_" + fuel.lower() + "_mt"
                    # 명시적으로 비활성화한 연료는 소비 0. 활성 연료의 누락은 위에서 실패한다.
                    amount = totals.get(fuel, ZERO)
                    result[key] = _public(amount)
                    exact[key] = _exact(amount)
                result["factor_version"] = factor_version
                result["coefficient_version"] = factor_version + " / " + PROFILE_VERSION
                result["fuel_factors"] = {f: _exact(v) for f, v in fuel_factors.items()}
                result["active_fuels"] = list(active_fuels)
                result["fuel_factors_confirmed"] = factors_confirmed
                result["fuel_profile_id"] = profile["profile_id"] if profile else None
                result["is_simulated"] = True if quality["simulated_samples"] else False if quality["unknown_provenance_samples"] == 0 else None
                result["data_provenance"] = {key: quality[key] for key in ("simulated_samples", "unknown_provenance_samples", "data_sources")}
                if result["is_simulated"]:
                    result["warnings"].append("시뮬레이션 표본이 포함된 시험 결과입니다. 실제 운항 실적이나 규제 제출 자료로 사용할 수 없습니다.")
                elif result["is_simulated"] is None:
                    result["warnings"].append("표본의 출처 또는 실측 여부가 미확인입니다. 기존 데이터를 자동으로 실측으로 승인하지 않았습니다.")
                if not factors_confirmed:
                    result["warnings"].append("연료 분류·CF 확인이 필요합니다. 기본 VLSFO 3.114는 HFO로 분류된다는 가정의 잠정 계수입니다.")
                if not quality["complete"]:
                    result["warnings"].append("누락·제외 구간을 0으로 대체하지 않았습니다. 표시 수치는 유효 구간의 부분합이며 CII·ETS 판정은 보류합니다.")
                result.update(self._cii(vessel, start, end, co2, totals["distance"], quality["complete"], reporting_year))
                result["warnings"].extend(result.pop("cii_warnings", []))
                exact.update(result.pop("cii_exact", {}))
                eff_profile = declared_eff["profile"]
                eff_extra = declared_eff["extra"]
                result["eexi_attained"] = eff_profile["eexi_attained"]
                result["eexi_required"] = eff_profile["eexi_required"]
                result["eexi_source_ref"] = eff_profile["eexi_source_ref"]
                result["eexi_status"] = "TECHNICAL_FILE_VALUE" if eff_profile["eexi_attained"] is not None else "TECHNICAL_FILE_REQUIRED"
                result["eeoi_unit"] = f"gCO₂/({eff_extra['transport_unit']})"
                result["eeoi_source_ref"] = eff_extra["source_ref"]
                if quality["complete"] and eff_extra["transport_work"] is not None:
                    tw_dec = _decimal(eff_extra["transport_work"], "수송작업량", positive=True)
                    eeoi_dec = co2 * Decimal("1000000") / tw_dec
                    result["eeoi"] = _public(eeoi_dec)
                    exact["eeoi"] = _exact(eeoi_dec)
                    result["eeoi_status"] = "CALCULATED_FROM_DECLARED_TRANSPORT_WORK"
                else:
                    result["eeoi"] = None
                    result["eeoi_status"] = "PERIOD_TRANSPORT_WORK_REQUIRED" if quality["complete"] else "INCOMPLETE_PERIOD"
                result["exact_values"] = exact
                chosen_ets = ets_context if ets_context is not None else stored_ets
                result["ets"] = self._ets_for_period(ship_id, start, end, quality["complete"] and not result["is_simulated"], chosen_ets)
                if result["is_simulated"]:
                    result["ets"]["warnings"] = ["시뮬레이션 데이터에 대한 ETS 제출량은 계산하지 않습니다."]
                if ets_warning:
                    result["ets"]["warnings"].append(ets_warning)
                if stored_ets:
                    result["ets"]["period_id"] = stored_ets["period_id"]
                result["eu_ets_allowance_eua"] = result["ets"].get("allowance_eua")
                result["mrv_ghg_complete"] = result["ets"].get("ghg_complete", False)
                result["warnings"].extend(result["ets"].get("warnings", []))
                result["units"] = {"fuel": "t", "co2_emissions_mt": "tCO2", "total_distance_nm": "nm",
                                   "attained_cii": result["cii_unit"], "required_cii": result["cii_unit"],
                                   "eu_ets_allowance_eua": "EUA"}
                result["method"] = {"fuel": "trapezoidal_mass_flow", "distance": "trapezoidal_SOG_estimate",
                                    "precision": PRECISION, "gap_threshold_seconds": _exact(self.gap_threshold_seconds),
                                    "boundary_policy": "no_extrapolation_no_boundary_interpolation",
                                    "query_interval": "closed_endpoints_for_integration"}
                result["warnings"].append("항해거리는 SOG 적분 추정치입니다. 공식 DCS 항해거리와 모든 연료 소비원 포함 여부를 검증해야 합니다.")
                result["regulatory_sources"] = dict(SOURCES)
                result["calculated_at_utc"] = _stamp(datetime.now(UTC))
                result["status"] = "SUCCESS" if quality["complete"] else "PARTIAL"
                result["message"] = "선택 구간의 결정론적 집계 완료" if quality["complete"] else "유효 구간의 부분 집계 완료 · 결측 확인 필요"
                result["result_sha256"] = hashlib.sha256(json.dumps(
                    {"ship_id": ship_id, "start": _stamp(start), "end": _stamp(end), "exact": exact,
                     "factor_version": result["coefficient_version"], "quality": quality},
                    ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
                return result
        except ToolEngineError as exc:
            result.update(status="FAILED_" + exc.code, message=str(exc))
        except sqlite3.Error as exc:
            code = "DB_TIMEOUT" if "interrupt" in str(exc).lower() else "DB_ERROR"
            result.update(status="FAILED_" + code, message="운항 DB 조회에 실패했습니다. 스키마·읽기 권한·조회 제한 시간을 확인해 주세요.")
        except (InvalidOperation, OverflowError, ArithmeticError):
            result.update(status="FAILED_NUMERIC_ERROR", message="수치 연산 범위 또는 원본 값을 확인해 주세요.")
        return result

    @staticmethod
    def _validate_voyage(conn, ship_id, voyage_id, start, end):
        MaritimeToolEngine._columns(conn, "voyage_summary")
        row = conn.execute("SELECT * FROM voyage_summary WHERE voyage_id=? AND ship_id=?", (voyage_id, ship_id)).fetchone()
        if not row:
            raise ToolEngineError("VOYAGE_NOT_FOUND", "선박과 항차의 연결이 일치하지 않습니다.")
        voyage = dict(row)
        if start < _utc(voyage["departure_time"]) or (voyage.get("arrival_time") and end > _utc(voyage["arrival_time"])):
            raise ToolEngineError("VOYAGE_PERIOD", "요청 집계 구간이 항차 출항~입항 범위를 벗어났습니다.")

    @staticmethod
    def _optional_decimal(value: Any, *, allow_negative: bool = False, low: Decimal | None = None, high: Decimal | None = None) -> Decimal | None:
        if value is None or isinstance(value, bool):
            return None
        try:
            val = Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError):
            return None
        if not val.is_finite():
            return None
        if not allow_negative and val < ZERO:
            return None
        if (low is not None and val < low) or (high is not None and val > high):
            return None
        return val

    def _integrate(self, cursor, start, end, deadline, *, active_fuels=None, telemetry_out=None):
        active_fuels = self.active_fuels if active_fuels is None else active_fuels
        totals = {fuel: ZERO for fuel in active_fuels}
        totals["distance"] = ZERO
        weighted_sums = {"stw_kn": ZERO, "rpm": ZERO, "power_kw": ZERO}
        weighted_seconds = {"stw_kn": ZERO, "rpm": ZERO, "power_kw": ZERO}
        stat_values = {
            "sog_kn": [], "stw_kn": [], "rpm": [], "power_kw": [],
            "heading": [], "latitude": [], "longitude": [],
            "wind_speed_kn": [], "wave_height_m": [], "air_temperature_c": [],
            "total_foc_flow_t_h": [],
        }
        latest_valid_sample = None
        duration = _seconds(end - start)
        accepted_seconds = ZERO
        accepted_intervals = 0
        row_count = duplicate_rows = invalid_rows = excluded_intervals = 0
        first = last = None
        issues = []
        issue_count = 0
        simulated_samples = unknown_provenance_samples = 0
        data_sources = set()

        def issue(code, left, right, detail):
            nonlocal issue_count
            issue_count += 1
            if len(issues) < 100:
                issues.append({"code": code, "start_time": _stamp(left), "end_time": _stamp(right), "detail": detail})

        def samples():
            nonlocal row_count, duplicate_rows, invalid_rows, simulated_samples, unknown_provenance_samples
            pending = None
            for raw in cursor:
                row_count += 1
                if row_count > self.max_samples:
                    raise ToolEngineError("SAMPLE_LIMIT", "조회 표본 한도를 초과했습니다. 기간을 나누어 집계해 주세요.")
                if time.monotonic() > deadline:
                    raise ToolEngineError("DB_TIMEOUT", "집계 제한 시간을 초과했습니다. 기간을 나누어 요청해 주세요.")
                stamp = _utc(raw["timestamp_utc"])
                # julianday의 ms 정밀도 때문에 경계 밖 표본이 조회되더라도 사용하지 않는다.
                if stamp < start or stamp > end:
                    continue
                row = dict(raw)
                simulated_samples += row.get("is_simulated") == 1
                unknown_provenance_samples += row.get("is_simulated") not in (0, 1) or row.get("data_source") in (None, "", "unknown", "legacy_unverified")
                if len(data_sources) < 100:
                    data_sources.add(str(row.get("data_source") or "unknown"))
                row["stamp"] = stamp
                row["values"] = {}
                row["valid"] = row.get("data_quality_flag") == 0
                if not row["valid"]:
                    row["reason"] = "품질 플래그가 정상(0)이 아님"
                else:
                    try:
                        row["values"]["distance"] = _decimal(row["sog"], "SOG")
                        for fuel in active_fuels:
                            row["values"][fuel] = _decimal(row[FUEL_COLUMNS[fuel]], fuel + " 유량")
                        for fuel, column in FUEL_COLUMNS.items():
                            if fuel not in active_fuels and row.get(column) is not None and _decimal(row[column], fuel+" 비활성 유량") != ZERO:
                                raise ToolEngineError("INACTIVE_FUEL_PRESENT", fuel+"는 비활성 연료로 선언되었지만 원본에 소비가 기록되어 있습니다.")
                        row["optional"] = {
                            "sog_kn": row["values"]["distance"],
                            "stw_kn": self._optional_decimal(row.get("stw")),
                            "rpm": self._optional_decimal(row.get("me_rpm")),
                            "power_kw": self._optional_decimal(row.get("me_power_kw")),
                            "heading": self._optional_decimal(row.get("heading"), low=ZERO, high=Decimal("360")),
                            "latitude": self._optional_decimal(row.get("latitude"), allow_negative=True, low=Decimal("-90"), high=Decimal("90")),
                            "longitude": self._optional_decimal(row.get("longitude"), allow_negative=True, low=Decimal("-180"), high=Decimal("180")),
                            "wind_speed_kn": self._optional_decimal(row.get("wind_speed_kn")),
                            "wave_height_m": self._optional_decimal(row.get("wave_height_m")),
                            "air_temperature_c": self._optional_decimal(row.get("air_temperature_c"), allow_negative=True, low=Decimal("-80"), high=Decimal("80")),
                            "total_foc_flow_t_h": sum((row["values"][f] for f in active_fuels), ZERO),
                        }
                    except ToolEngineError as exc:
                        row["valid"] = False
                        row["reason"] = str(exc)
                if not row["valid"]:
                    invalid_rows += 1
                if pending is not None and stamp < pending["stamp"]:
                    raise ToolEngineError("SOURCE_TIME_ORDER", "UTC 원본 시각 순서를 확정할 수 없습니다.")
                if pending is not None and stamp == pending["stamp"]:
                    duplicate_rows += 1
                    pending["valid"] = False
                    pending["reason"] = "같은 UTC 시각의 중복 표본"
                    continue  # 중복 시각을 임의로 평균내거나 하나만 선택하지 않는다.
                if pending is not None:
                    yield pending
                pending = row
            if pending is not None:
                yield pending

        previous = None
        for sample in samples():
            stamp = sample["stamp"]
            first = stamp if first is None else first
            last = stamp
            if sample["valid"]:
                latest_valid_sample = sample
                opt = sample.get("optional") or {}
                for stat_key, val in opt.items():
                    if val is not None:
                        stat_values[stat_key].append(val)
            if previous is None:
                previous = sample
                continue
            seconds = _seconds(stamp - previous["stamp"])
            if seconds >= self.gap_threshold_seconds:
                excluded_intervals += 1
                issue("LONG_GAP", previous["stamp"], stamp, "설정된 결측 한도 이상 간격")
            elif not previous["valid"] or not sample["valid"]:
                excluded_intervals += 1
                reason = previous.get("reason") or sample.get("reason") or "불량 표본"
                issue("INVALID_SAMPLE", previous["stamp"], stamp, reason)
            else:
                hours = seconds / Decimal("3600")
                for key in totals:
                    totals[key] += (previous["values"][key] + sample["values"][key]) / Decimal("2") * hours
                prev_opt = previous.get("optional") or {}
                curr_opt = sample.get("optional") or {}
                for w_key in ("stw_kn", "rpm", "power_kw"):
                    v0, v1 = prev_opt.get(w_key), curr_opt.get(w_key)
                    if v0 is not None and v1 is not None:
                        weighted_sums[w_key] += ((v0 + v1) / Decimal("2")) * seconds
                        weighted_seconds[w_key] += seconds
                accepted_seconds += seconds
                accepted_intervals += 1
            previous = sample
        if first is None:
            issue("NO_DATA", start, end, "요청 구간의 표본 없음")
        else:
            if first > start:
                issue("MISSING_START", start, first, "시작 경계 미수신 · 외삽하지 않음")
            if last < end:
                issue("MISSING_END", last, end, "종료 경계 미수신 · 외삽하지 않음")
        complete = accepted_seconds == duration and issue_count == 0 and accepted_intervals > 0
        if isinstance(telemetry_out, dict):
            if accepted_seconds > ZERO:
                telemetry_out["average_sog_kn"] = _public(totals["distance"] / (accepted_seconds / Decimal("3600")))
            elif stat_values["sog_kn"]:
                telemetry_out["average_sog_kn"] = _public(sum(stat_values["sog_kn"], ZERO) / Decimal(len(stat_values["sog_kn"])))
            else:
                telemetry_out["average_sog_kn"] = None
            for avg_field, stat_key in (("average_stw_kn", "stw_kn"), ("average_rpm", "rpm"), ("average_power_kw", "power_kw")):
                if weighted_seconds[stat_key] > ZERO:
                    telemetry_out[avg_field] = _public(weighted_sums[stat_key] / weighted_seconds[stat_key])
                elif stat_values[stat_key]:
                    telemetry_out[avg_field] = _public(sum(stat_values[stat_key], ZERO) / Decimal(len(stat_values[stat_key])))
                else:
                    telemetry_out[avg_field] = None
            stats_out = {}
            for stat_key, vals in stat_values.items():
                if vals:
                    mean_val = (
                        _circular_mean_deg(vals)
                        if stat_key == "heading"
                        else _public(sum(vals, ZERO) / Decimal(len(vals)))
                    )
                    stats_out[stat_key] = {
                        "mean": mean_val,
                        "min": _public(min(vals)),
                        "max": _public(max(vals)),
                        "count": len(vals),
                    }
            telemetry_out["stats"] = stats_out
            if latest_valid_sample is not None:
                snap = {"timestamp_utc": _stamp(latest_valid_sample["stamp"])}
                for stat_key, val in (latest_valid_sample.get("optional") or {}).items():
                    if val is not None:
                        snap[stat_key] = _public(val)
                telemetry_out["latest_telemetry"] = snap
            else:
                telemetry_out["latest_telemetry"] = None
        quality = {"complete": complete, "sample_count": row_count, "duplicate_rows": duplicate_rows,
                   "invalid_rows": invalid_rows, "accepted_intervals": accepted_intervals,
                   "excluded_intervals": excluded_intervals, "requested_hours": _public(duration / Decimal("3600")),
                   "covered_hours": _public(accepted_seconds / Decimal("3600")),
                   "uncovered_hours": _public((duration - accepted_seconds) / Decimal("3600")),
                   "coverage_fraction": _public(accepted_seconds / duration), "issues": issues,
                   "issue_count": issue_count, "issues_truncated": issue_count > len(issues),
                   "simulated_samples": simulated_samples, "unknown_provenance_samples": unknown_provenance_samples,
                   "data_sources": sorted(data_sources),
                   "basis": "common_valid_intervals_for_all_active_fuels_and_SOG"}
        return totals, quality

    @staticmethod
    def _profile(vessel):
        ship_type = " ".join(str(vessel.get("ship_type") or "").lower().replace("_", " ").split())
        kind = ALIASES.get(ship_type)
        if kind is None:
            raise ToolEngineError("CII_SHIP_TYPE", "선종의 CII 분류를 확정할 수 없습니다. Passenger Ship 등 일반 명칭을 세부 선종으로 지정해야 합니다.")
        basis = "gt" if kind in {"vehicle", "roro", "ropax", "cruise"} else "dwt"
        capacity = _decimal(vessel.get(basis), basis.upper(), positive=True)
        ref_capacity = capacity
        if kind == "bulk":
            a, c, dd = "4745", "0.622", ("0.86", "0.94", "1.06", "1.18")
            ref_capacity = min(capacity, Decimal("279000"))
        elif kind == "container":
            a, c, dd = "1984", "0.489", ("0.83", "0.94", "1.07", "1.19")
        elif kind == "tanker":
            a, c, dd = "5247", "0.610", ("0.82", "0.93", "1.08", "1.28")
        elif kind == "general":
            a, c = ("31948", "0.792") if capacity >= Decimal("20000") else ("588", "0.3885")
            dd = ("0.83", "0.94", "1.06", "1.19")
        elif kind == "refrigerated":
            a, c, dd = "4600", "0.557", ("0.78", "0.91", "1.07", "1.20")
        elif kind == "combination":
            a, c, dd = "5119", "0.622", ("0.87", "0.96", "1.06", "1.14")
        elif kind == "gas":
            if capacity >= Decimal("65000"):
                a, c, dd = "14405E7", "2.071", ("0.81", "0.91", "1.12", "1.44")
            else:
                a, c, dd = "8104", "0.639", ("0.85", "0.95", "1.06", "1.25")
        elif kind == "lng":
            if capacity >= Decimal("100000"):
                a, c, dd = "9.827", "0.000", ("0.89", "0.98", "1.06", "1.13")
            else:
                a, c = ("14479E10", "2.673") if capacity >= Decimal("65000") else ("14779E10", "2.673")
                ref_capacity = max(capacity, Decimal("65000"))
                dd = ("0.78", "0.92", "1.10", "1.37")
        elif kind == "vehicle":
            a, c = ("3627", "0.590") if capacity >= Decimal("30000") else ("330", "0.329")
            ref_capacity = min(capacity, Decimal("57700"))
            dd = ("0.86", "0.94", "1.06", "1.16")
        elif kind == "roro":
            a, c, dd = "1967", "0.485", ("0.76", "0.89", "1.08", "1.27")
        elif kind == "ropax":
            a, c, dd = "2023", "0.460", ("0.76", "0.92", "1.14", "1.30")
        else:
            a, c, dd = "930", "0.383", ("0.87", "0.95", "1.06", "1.16")
        return {"kind": kind, "capacity_basis": basis.upper(), "capacity": capacity,
                "reference_capacity": ref_capacity, "a": Decimal(a), "c": Decimal(c),
                "dd": tuple(Decimal(d) for d in dd)}

    @staticmethod
    def _rating(attained, required, vectors):
        return next((grade for grade, boundary in zip("ABCD", vectors)
                     if attained <= required * boundary), "E")

    def _cii(self, vessel, start, end, co2, distance, complete, reporting_year):
        output = {"attained_cii": None, "required_cii": None, "reference_cii": None,
                  "cii_rating": None, "cii_rating_status": "NOT_CALCULATED", "cii_unit": None,
                  "cii_exact": {}, "cii_warnings": [], "is_verified_annual_cii": False,
                  "is_annual_period": False, "cii_scope": "UNCORRECTED_PERIOD_ESTIMATE",
                  "cii_profile_version": PROFILE_VERSION}
        try:
            profile = self._profile(vessel)
            basis = profile["capacity_basis"]
            output["cii_unit"] = f"gCO2/{basis}·nm"
            output["cii_capacity_basis"] = basis
            output["cii_capacity"] = _public(profile["capacity"])
            output["cii_eligibility"] = "UNKNOWN"
            gt = _decimal(vessel.get("gt"), "GT", positive=True)
            if gt < Decimal("5000"):
                output["cii_eligibility"] = "OUTSIDE_5000_GT_SCOPE"
                output["cii_warnings"].append("총톤수 5,000 GT 미만이므로 이 도구의 의무 CII 비교를 적용하지 않습니다.")
                return output
            output["cii_eligibility"] = "SUPPORTED_TYPE_5000_GT_OR_ABOVE"
            unique_year = start.year if start.year == (end - timedelta(microseconds=1)).year else None
            if reporting_year is not None and reporting_year != unique_year:
                raise ToolEngineError("CII_YEAR_MISMATCH", "집계 구간과 CII 비교연도가 일치하지 않습니다. 연도별로 나누어 집계해 주세요.")
            year = reporting_year if reporting_year is not None else unique_year
            output["cii_reporting_year"] = year
            if year not in CII_Z:
                raise ToolEngineError("CII_YEAR_UNSUPPORTED", "집계가 연도를 넘거나 CII 감축계수 지원 연도(2023~2030)를 벗어났습니다.")
            reference = profile["a"] * profile["reference_capacity"] ** (-profile["c"])
            z = Decimal(CII_Z[year])
            required = reference * (ONE - z / Decimal("100"))
            output.update(reference_cii=_public(reference), required_cii=_public(required),
                          cii_reduction_percent=_public(z), cii_profile={
                              "ship_type_class": profile["kind"], "a": _exact(profile["a"]), "c": _exact(profile["c"]),
                              "reference_capacity": _exact(profile["reference_capacity"]),
                              "rating_vectors": [_exact(d) for d in profile["dd"]]})
            output["cii_exact"].update(reference_cii=_exact(reference), required_cii=_exact(required))
            annual_start = datetime(year, 1, 1, tzinfo=UTC)
            output["is_annual_period"] = start == annual_start and end == datetime(year + 1, 1, 1, tzinfo=UTC)
            if not complete:
                output["cii_warnings"].append("기간 완전성이 확보되지 않아 달성 CII와 참고등급을 계산하지 않았습니다.")
                return output
            if distance <= ZERO:
                output["cii_warnings"].append("항해거리가 0이므로 달성 CII는 정의되지 않습니다. 0 또는 A등급으로 표시하지 않습니다.")
                return output
            attained = co2 * Decimal("1000000") / (profile["capacity"] * distance)
            output["attained_cii"] = _public(attained)
            output["cii_exact"]["attained_cii"] = _exact(attained)
            output["cii_rating"] = self._rating(attained, required, profile["dd"])
            output["cii_rating_status"] = "PROVISIONAL_UNCORRECTED_ANNUAL" if output["is_annual_period"] else "PROVISIONAL_PERIOD_COMPARISON"
            output["cii_warnings"].append("CII 등급은 보정 전 참고 비교입니다. 연간 DCS 실적·G5 보정 및 제외조건·검증기관 확인을 거친 공식 등급이 아닙니다.")
        except ToolEngineError as exc:
            output["cii_warnings"].append(str(exc))
        return output

    @staticmethod
    def calculate_eu_ets_estimate(emissions_year: int, co2_emissions_mt: Any, *,
                                 scope_fraction: Any, policy_version: str,
                                 scope_verified: bool = False, emissions_verified: bool = False,
                                 ch4_emissions_mt: Any = None, n2o_emissions_mt: Any = None) -> dict:
        """검증된 단일 범위 구간의 참고 EUA. LNG 슬립 계산은 이 함수의 입력 이전에 완료해야 한다."""
        result = {"status": "NOT_CALCULATED", "allowance_eua": None, "warnings": [],
                  "ghg_complete": False, "is_official_submission_ready": False}
        try:
            year = _year(emissions_year)
            if year not in range(2024, 2031):
                raise ToolEngineError("ETS_YEAR", "ETS 지원 배출연도는 2024~2030입니다. 이후 연도는 규정 재검토가 필요합니다.")
            if scope_verified is not True or emissions_verified is not True or not str(policy_version or "").strip():
                raise ToolEngineError("ETS_UNVERIFIED", "ETS 항로·적용 제외조건 및 가스별 배출량의 검증 여부와 정책 버전이 필요합니다.")
            with localcontext() as ctx:
                ctx.prec = PRECISION
                scope = _decimal(scope_fraction, "ETS 지리적 적용 비율")
                if scope not in (ZERO, Decimal("0.5"), ONE):
                    raise ToolEngineError("ETS_SCOPE", "단일 구간의 검증된 적용 비율 0, 0.5 또는 1을 지정해 주세요.")
                co2 = _decimal(co2_emissions_mt, "MRV 기준 CO2 질량")
                methane = _decimal(ch4_emissions_mt, "CH4 질량") if ch4_emissions_mt is not None else None
                nitrous = _decimal(n2o_emissions_mt, "N2O 질량") if n2o_emissions_mt is not None else None
                ghg_complete = methane is not None and nitrous is not None
                if year >= 2026 and not ghg_complete:
                    raise ToolEngineError("ETS_GHG_MISSING", "2026년 이후에는 CH4·N2O 질량도 필요합니다. 누락을 0으로 대체하지 않습니다.")
                phase = Decimal("0.4") if year == 2024 else Decimal("0.7") if year == 2025 else ONE
                ets_gases = co2 if year < 2026 else co2 + methane * Decimal("28") + nitrous * Decimal("265")
                amount = ets_gases * scope * phase
                result.update(status="ESTIMATE", allowance_eua=_public(amount), allowance_eua_exact=_exact(amount),
                              emissions_year=year, surrender_year=year + 1, phase_in_fraction=_public(phase),
                              scope_fraction=_public(scope), ghg_complete=ghg_complete,
                              co2_emissions_mt=_public(co2), ch4_emissions_mt=_public(methane), n2o_emissions_mt=_public(nitrous),
                              gas_mass_exact={"co2_emissions_mt": _exact(co2), "ch4_emissions_mt": _exact(methane), "n2o_emissions_mt": _exact(nitrous)},
                              co2e_emissions_mt=_public(co2 + methane * Decimal("28") + nitrous * Decimal("265")) if ghg_complete else None,
                              co2e_emissions_mt_exact=_exact(co2 + methane * Decimal("28") + nitrous * Decimal("265")) if ghg_complete else None,
                              policy_version=policy_version, gwp_version="EU2020/1044_GWP100_CH4=28_N2O=265",
                              unit="EUA", applicable_gases=["CO2"] if year < 2026 else ["CO2", "CH4", "N2O"])
                result["warnings"].append("단일 구간의 참고 EUA입니다. 혼합 항로·면제·빙해 공제·연료 예외는 사전에 검증해야 하며 회사 단위 정산·반올림을 대체하지 않습니다.")
        except ToolEngineError as exc:
            result["reason_code"] = exc.code
            result["warnings"].append(str(exc))
        return result

    def _ets_for_period(self, ship_id, start, end, complete, context):
        unavailable = {"status": "NOT_CALCULATED", "allowance_eua": None, "ghg_complete": False,
                       "warnings": ["ETS는 검증된 항로 범위와 MRV 가스별 배출량이 없어 계산하지 않았습니다. eu_related 플래그만으로 범위를 확정할 수 없습니다."]}
        if not complete:
            unavailable["warnings"] = ["시계열 기간이 불완전하여 ETS 참고량을 계산하지 않았습니다."]
            return unavailable
        if context is None:
            return unavailable
        if not isinstance(context, Mapping):
            unavailable["warnings"] = ["ets_context는 검증된 구간 정보를 담은 dict여야 합니다."]
            return unavailable
        try:
            if (context.get("ship_id") != ship_id or _utc(context.get("start_time")) != start or
                    _utc(context.get("end_time")) != end):
                raise ToolEngineError("ETS_PERIOD", "ETS 가스 질량의 선박·UTC 기간이 집계 요청과 일치하지 않습니다.")
            year = start.year if start.year == (end - timedelta(microseconds=1)).year else None
            if context.get("emissions_year") != year or year is None:
                raise ToolEngineError("ETS_YEAR", "ETS 구간은 배출연도별로 분리해야 합니다.")
            return self.calculate_eu_ets_estimate(year, context.get("co2_emissions_mt"),
                scope_fraction=context.get("scope_fraction"), policy_version=context.get("policy_version"),
                scope_verified=context.get("scope_verified", False), emissions_verified=context.get("emissions_verified", False),
                ch4_emissions_mt=context.get("ch4_emissions_mt"), n2o_emissions_mt=context.get("n2o_emissions_mt"))
        except ToolEngineError as exc:
            unavailable["warnings"] = [str(exc)]
            return unavailable

    def get_latest_telemetry(self, ship_id: str) -> dict:
        """최신 계측 레코드와 출처. 없음·오류는 None으로 표시하며 0을 만들지 않는다."""
        result = {"ship_id": ship_id, "time": None, "timestamp_utc": None, "sog": None,
                  "rpm": None, "power": None, "foc": None, "total_foc_flow_t_h": None,
                  "status": "NO_DATA", "warnings": []}
        try:
            if not isinstance(ship_id, str) or not ship_id.strip():
                raise ToolEngineError("INVALID_SHIP_ID", "선박 식별자를 입력해 주세요.")
            with self._connection() as (conn, _):
                columns = self._columns(conn, "telemetry_timeseries")
                if not {"ship_id", "timestamp_utc", "data_quality_flag"}.issubset(columns):
                    raise ToolEngineError("SCHEMA_MISSING_COLUMNS", "시계열의 선박·UTC 시각·품질 플래그가 필요합니다.")
                invalid = conn.execute(f"SELECT 1 FROM telemetry_timeseries WHERE ship_id=? AND (timestamp_utc IS NULL OR {TELEMETRY_TIME} IS NULL) LIMIT 1", (ship_id,)).fetchone()
                if invalid:
                    raise ToolEngineError("INVALID_SOURCE_TIMESTAMP", "시각 오류로 최신 표본을 확정할 수 없습니다.")
                row = conn.execute(f"SELECT * FROM telemetry_timeseries WHERE ship_id=? ORDER BY {TELEMETRY_TIME} DESC, timestamp_utc DESC LIMIT 1", (ship_id,)).fetchone()
                if row is None:
                    return result
                sample = dict(row)
                stamp = _utc(sample["timestamp_utc"])
                duplicates = conn.execute(f"SELECT COUNT(*) FROM telemetry_timeseries WHERE ship_id=? AND {TELEMETRY_TIME}=?", (ship_id, microseconds(stamp))).fetchone()[0]
            result.update(time=_stamp(stamp), timestamp_utc=_stamp(stamp), data_quality_flag=sample.get("data_quality_flag"),
                          is_simulated=sample.get("is_simulated"), data_source=sample.get("data_source", "unknown"))
            if sample.get("is_simulated") == 1:
                result["warnings"].append("시뮬레이션 표본입니다. 실제 운항 계측값이 아닙니다.")
            elif sample.get("data_source") in ("unknown", "legacy_unverified"):
                result["warnings"].append("원본의 실측 여부와 데이터 출처를 확인해야 합니다.")
            if sample.get("data_quality_flag") != 0 or duplicates > 1:
                result["status"] = "INVALID_SAMPLE"
                result["warnings"].append("최신 표본의 품질 플래그 또는 중복 시각을 확인해 주세요.")
                return result
            for target, field in (("sog", "sog"), ("rpm", "me_rpm"), ("power", "me_power_kw"), ("foc", FUEL_COLUMNS["VLSFO"])):
                try:
                    result[target] = _public(_decimal(sample.get(field), field))
                except ToolEngineError as exc:
                    result["warnings"].append(str(exc))
            for target, field, allow_neg, lo, hi in (
                ("stw", "stw", False, None, None),
                ("heading", "heading", False, ZERO, Decimal("360")),
                ("latitude", "latitude", True, Decimal("-90"), Decimal("90")),
                ("longitude", "longitude", True, Decimal("-180"), Decimal("180")),
            ):
                opt_val = self._optional_decimal(sample.get(field), allow_negative=allow_neg, low=lo, high=hi)
                if opt_val is not None:
                    result[target] = _public(opt_val)
            flows = {}
            for fuel in self.active_fuels:
                try:
                    flows[fuel] = _decimal(sample.get(FUEL_COLUMNS[fuel]), fuel + " 유량")
                except ToolEngineError as exc:
                    result["warnings"].append(str(exc))
            result["fuel_flows_t_h"] = {fuel: _public(flows.get(fuel)) for fuel in self.active_fuels}
            if len(flows) == len(self.active_fuels):
                result["total_foc_flow_t_h"] = _public(sum(flows.values(), ZERO))
            result["status"] = "SIMULATION" if sample.get("is_simulated") == 1 else "SUCCESS" if not result["warnings"] else "PARTIAL"
        except ToolEngineError as exc:
            result.update(status="FAILED_" + exc.code, message=str(exc))
        except sqlite3.Error:
            result.update(status="FAILED_DB_ERROR", message="최신 계측값 조회에 실패했습니다.")
        return result

"""MaritimeOps 운영 DB 초기화 / 원본 데이터 보존형 스키마 확장.

Python 3.10+ 표준 라이브러리만 사용한다. DB는 로컬 디스크에 둔다.
다른 센서 수집 프로세스를 중지한 뒤 초기화·스키마 확장을 실행한다.

프로젝트 루트 또는 src/에 있는 기존 db_init.py를 교체한다.
  python db_init.py                  운영 DB 구조만 생성 / 기존 데이터 보존
  python db_init.py --check          상태만 조회 (파일 생성·변경 없음)
  python db_init.py --demo           별도 data/maritime_demo.db에 고정 데모 생성
  python db_init.py --db 경로        명시한 운영 DB를 초기화 / 확장

기본 경로는 프로젝트 루트 기준이며 MARITIME_PROJECT_ROOT / MARITIME_DB_PATH를 지원한다.
--demo는 MARITIME_DB_PATH를 사용하지 않는다. 운영 DB에 데모 삽입을 허용하지 않는다.
기존 DB 확장 전 SQLite backup API로 backups/에 일관된 스냅샷을 남긴다.
재실행은 기존 선박·항차·센서 값을 수정하거나 중복 샘플을 생성하지 않는다.

기존 테이블은 재작성하지 않는다. 기존 제약·DEFAULT도 보존하며, 추가 열은 NULL/미확인으로
남긴다. 기존 가상 데이터인지 실제 계측인지 자동으로 추정·승인하지 않는다.
과거 중복·외래키 오류는 상태에 보고한다. 이를 삭제하거나 임의로 합치지 않는다.

신규 수집 코드는 connect_writer()와 insert_telemetry()를 사용한다.
모든 활성/비활성 연료 유량을 명시한다. 미수신 값은 0이 아니라 NULL + 불량 플래그로 저장한다.
기존 NOT NULL 제약이 NULL을 거부하면 원본을 ingestion_events에 격리 기록하고
REJECTED_LEGACY_SCHEMA를 반환한다. 수집자는 INSERTED/DUPLICATE_IDENTICAL 외 상태를 실패로 처리한다.
검증된 연료분류/CF는 fuel_factor_profiles, MRV 질량/ETS 범위는 verified_emission_periods에
별도로 저장한다. APPROVED는 책임자가 원문 근거·적용 기간을 확인한 뒤 등록해야 하며
초기화 프로그램은 어떤 실측 자료나 승인 결과도 만들어내지 않는다.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

try:
    from .time_keys import TELEMETRY_TIME, key_sql, microseconds
except ImportError:
    from time_keys import TELEMETRY_TIME, key_sql, microseconds

UTC = timezone.utc
SCHEMA_VERSION = 1
APPLICATION_ID = 0x4D4F5053  # MOPS
HERE = Path(__file__).resolve().parent
ROOT = Path(os.getenv("MARITIME_PROJECT_ROOT", HERE.parent if HERE.name == "src" else HERE)).resolve()
CORE_TABLES = {"vessel_particulars", "voyage_summary", "telemetry_timeseries"}
SENSOR_FIELDS = ("latitude", "longitude", "sog", "heading", "me_rpm", "me_power_kw",
                 "foc_vlsfo_flow_t_h", "foc_lsmgo_flow_t_h", "foc_lng_flow_t_h")


def utc_text(value: str | datetime) -> str:
    if isinstance(value, datetime):
        stamp = value
    elif isinstance(value, str) and value.strip():
        try:
            stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("시각은 ISO 8601 또는 YYYY-MM-DD HH:MM:SS 형식이어야 합니다.") from exc
    else:
        raise ValueError("UTC 시각이 필요합니다.")
    stamp = stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)
    # UTC라는 열 계약을 적용한다. 오프셋 표기는 제거하되 마이크로초는 보존한다.
    return stamp.replace(tzinfo=None).isoformat(sep=" ", timespec="microseconds" if stamp.microsecond else "seconds")


def now_text() -> str:
    return utc_text(datetime.now(UTC))


SCHEMA = [
    """CREATE TABLE IF NOT EXISTS db_metadata (
        key TEXT PRIMARY KEY, value TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY, applied_at_utc TEXT NOT NULL,
        definition_sha256 TEXT NOT NULL, legacy_preserved INTEGER NOT NULL CHECK(legacy_preserved IN(0,1)))""",
    """CREATE TABLE IF NOT EXISTS vessel_particulars (
        ship_id TEXT PRIMARY KEY NOT NULL CHECK(length(trim(ship_id))>0),
        ship_name TEXT NOT NULL CHECK(length(trim(ship_name))>0),
        ship_type TEXT NOT NULL, dwt REAL CHECK(dwt IS NULL OR dwt>0),
        gt REAL CHECK(gt IS NULL OR gt>0), built_year INTEGER CHECK(built_year IS NULL OR built_year BETWEEN 1800 AND 2200),
        ice_class TEXT, data_source TEXT NOT NULL DEFAULT 'unknown',
        is_simulated INTEGER CHECK(is_simulated IS NULL OR is_simulated IN(0,1)),
        source_ref TEXT, created_at_utc TEXT)""",
    """CREATE TABLE IF NOT EXISTS voyage_summary (
        voyage_id TEXT PRIMARY KEY NOT NULL, ship_id TEXT NOT NULL,
        departure_port TEXT NOT NULL, arrival_port TEXT NOT NULL,
        departure_time TEXT NOT NULL CHECK(julianday(departure_time) IS NOT NULL),
        arrival_time TEXT CHECK(arrival_time IS NULL OR julianday(arrival_time)>=julianday(departure_time)),
        ballast_laden TEXT, cargo_carried_mt REAL CHECK(cargo_carried_mt IS NULL OR cargo_carried_mt>=0),
        eu_related INTEGER CHECK(eu_related IS NULL OR eu_related IN(0,1)),
        data_source TEXT NOT NULL DEFAULT 'unknown',
        is_simulated INTEGER CHECK(is_simulated IS NULL OR is_simulated IN(0,1)),
        source_ref TEXT, created_at_utc TEXT,
        FOREIGN KEY(ship_id) REFERENCES vessel_particulars(ship_id))""",
    """CREATE TABLE IF NOT EXISTS telemetry_timeseries (
        log_id INTEGER PRIMARY KEY AUTOINCREMENT, ship_id TEXT NOT NULL,
        timestamp_utc TEXT NOT NULL CHECK(julianday(timestamp_utc) IS NOT NULL),
        latitude REAL, longitude REAL, sog REAL, stw REAL, heading REAL, me_rpm REAL, me_power_kw REAL,
        foc_vlsfo_flow_t_h REAL, foc_lsmgo_flow_t_h REAL, foc_lng_flow_t_h REAL,
        data_quality_flag INTEGER NOT NULL CHECK(data_quality_flag IN(0,1,2)),
        quality_detail TEXT, data_source TEXT NOT NULL,
        is_simulated INTEGER NOT NULL CHECK(is_simulated IN(0,1)),
        source_ref TEXT NOT NULL, received_at_utc TEXT NOT NULL,
        raw_payload TEXT NOT NULL CHECK(json_valid(raw_payload)),
        FOREIGN KEY(ship_id) REFERENCES vessel_particulars(ship_id),
        CHECK(stw IS NULL OR (stw>=0 AND stw<1e100)),
        CHECK(data_quality_flag!=0 OR (
            latitude IS NOT NULL AND latitude BETWEEN -90 AND 90 AND
            longitude IS NOT NULL AND longitude BETWEEN -180 AND 180 AND
            sog IS NOT NULL AND sog>=0 AND sog<1e100 AND
            heading IS NOT NULL AND heading>=0 AND heading<360 AND
            me_rpm IS NOT NULL AND me_rpm>=0 AND me_rpm<1e100 AND
            me_power_kw IS NOT NULL AND me_power_kw>=0 AND me_power_kw<1e100 AND
            foc_vlsfo_flow_t_h IS NOT NULL AND foc_vlsfo_flow_t_h>=0 AND foc_vlsfo_flow_t_h<1e100 AND
            foc_lsmgo_flow_t_h IS NOT NULL AND foc_lsmgo_flow_t_h>=0 AND foc_lsmgo_flow_t_h<1e100 AND
            foc_lng_flow_t_h IS NOT NULL AND foc_lng_flow_t_h>=0 AND foc_lng_flow_t_h<1e100)))""",
    """CREATE TABLE IF NOT EXISTS fuel_factor_profiles (
        profile_id TEXT PRIMARY KEY NOT NULL, ship_id TEXT NOT NULL,
        valid_from_utc TEXT NOT NULL, valid_to_utc TEXT NOT NULL,
        active_fuels_json TEXT NOT NULL CHECK(json_valid(active_fuels_json)),
        fuel_factors_json TEXT NOT NULL CHECK(json_valid(fuel_factors_json)),
        factor_version TEXT NOT NULL CHECK(length(trim(factor_version))>0),
        source_ref TEXT NOT NULL CHECK(length(trim(source_ref))>0),
        review_status TEXT NOT NULL DEFAULT 'DRAFT' CHECK(review_status IN('DRAFT','APPROVED','REVOKED')),
        approved_by TEXT, approved_at_utc TEXT,
        is_simulated INTEGER NOT NULL DEFAULT 0 CHECK(is_simulated IN(0,1)),
        FOREIGN KEY(ship_id) REFERENCES vessel_particulars(ship_id),
        CHECK(julianday(valid_from_utc) IS NOT NULL AND julianday(valid_to_utc)>julianday(valid_from_utc)),
        CHECK(review_status!='APPROVED' OR (approved_by IS NOT NULL AND length(trim(approved_by))>0 AND
              julianday(approved_at_utc) IS NOT NULL AND is_simulated=0)))""",
    """CREATE TABLE IF NOT EXISTS verified_emission_periods (
        period_id TEXT PRIMARY KEY NOT NULL, ship_id TEXT NOT NULL, voyage_id TEXT,
        start_time_utc TEXT NOT NULL, end_time_utc TEXT NOT NULL, emissions_year INTEGER NOT NULL,
        co2_emissions_mt TEXT NOT NULL, ch4_emissions_mt TEXT, n2o_emissions_mt TEXT,
        scope_fraction REAL NOT NULL CHECK(scope_fraction IN(0,0.5,1)),
        scope_verified INTEGER NOT NULL DEFAULT 0 CHECK(scope_verified IN(0,1)),
        emissions_verified INTEGER NOT NULL DEFAULT 0 CHECK(emissions_verified IN(0,1)),
        policy_version TEXT NOT NULL CHECK(length(trim(policy_version))>0),
        measurement_source_ref TEXT NOT NULL CHECK(length(trim(measurement_source_ref))>0),
        scope_source_ref TEXT NOT NULL CHECK(length(trim(scope_source_ref))>0),
        review_status TEXT NOT NULL DEFAULT 'DRAFT' CHECK(review_status IN('DRAFT','APPROVED','REVOKED')),
        approved_by TEXT, approved_at_utc TEXT,
        is_simulated INTEGER NOT NULL DEFAULT 0 CHECK(is_simulated IN(0,1)),
        FOREIGN KEY(ship_id) REFERENCES vessel_particulars(ship_id),
        FOREIGN KEY(voyage_id) REFERENCES voyage_summary(voyage_id),
        CHECK(julianday(start_time_utc) IS NOT NULL AND julianday(end_time_utc)>julianday(start_time_utc)),
        CHECK(review_status!='APPROVED' OR (scope_verified=1 AND emissions_verified=1 AND is_simulated=0 AND
              approved_by IS NOT NULL AND length(trim(approved_by))>0 AND julianday(approved_at_utc) IS NOT NULL)))""",
    """CREATE TABLE IF NOT EXISTS ingestion_events (
        event_id INTEGER PRIMARY KEY, received_at_utc TEXT NOT NULL, ship_id TEXT,
        timestamp_utc TEXT, source_ref TEXT, outcome TEXT NOT NULL, detail TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS vessel_efficiency_reference (
        ship_id TEXT PRIMARY KEY NOT NULL,
        eexi_attained REAL CHECK(eexi_attained IS NULL OR eexi_attained>=0),
        eexi_required REAL CHECK(eexi_required IS NULL OR eexi_required>=0),
        eexi_source_ref TEXT NOT NULL DEFAULT '',
        FOREIGN KEY(ship_id) REFERENCES vessel_particulars(ship_id))""",
    """CREATE TABLE IF NOT EXISTS period_transport_work (
        ship_id TEXT NOT NULL,
        start_time_utc TEXT NOT NULL,
        end_time_utc TEXT NOT NULL,
        transport_work REAL CHECK(transport_work IS NULL OR transport_work>0),
        transport_unit TEXT NOT NULL DEFAULT 't·nm' CHECK(transport_unit IN('passenger·nm','t·nm')),
        source_ref TEXT NOT NULL DEFAULT '',
        PRIMARY KEY(ship_id, start_time_utc, end_time_utc),
        FOREIGN KEY(ship_id) REFERENCES vessel_particulars(ship_id))""",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_query ON telemetry_timeseries(ship_id,timestamp_utc)",
    "CREATE INDEX IF NOT EXISTS idx_voyage_ship_time ON voyage_summary(ship_id,departure_time)",
    "CREATE INDEX IF NOT EXISTS idx_fuel_profile_lookup ON fuel_factor_profiles(ship_id,review_status,valid_from_utc)",
    "CREATE INDEX IF NOT EXISTS idx_emission_period_lookup ON verified_emission_periods(ship_id,review_status,start_time_utc)",
]
ADDITIONS = {
    "vessel_particulars": {"dwt": "REAL", "gt": "REAL", "built_year": "INTEGER", "ice_class": "TEXT",
        "data_source": "TEXT NOT NULL DEFAULT 'legacy_unverified'", "is_simulated": "INTEGER", "source_ref": "TEXT", "created_at_utc": "TEXT"},
    "voyage_summary": {"arrival_port": "TEXT", "arrival_time": "TEXT", "ballast_laden": "TEXT", "cargo_carried_mt": "REAL", "eu_related": "INTEGER",
        "data_source": "TEXT NOT NULL DEFAULT 'legacy_unverified'", "is_simulated": "INTEGER", "source_ref": "TEXT", "created_at_utc": "TEXT"},
    "telemetry_timeseries": {**{name: "REAL" for name in SENSOR_FIELDS if name != "sog"},
        "stw": "REAL",
        "data_quality_flag": "INTEGER", "quality_detail": "TEXT", "data_source": "TEXT NOT NULL DEFAULT 'legacy_unverified'",
        "is_simulated": "INTEGER", "source_ref": "TEXT", "received_at_utc": "TEXT", "raw_payload": "TEXT"},
}
MINIMUM = {"vessel_particulars": {"ship_id", "ship_name", "ship_type"},
           "voyage_summary": {"voyage_id", "ship_id", "departure_port", "departure_time"},
           "telemetry_timeseries": {"log_id", "ship_id", "timestamp_utc", "sog"}}
TRIGGERS = [
    """CREATE TRIGGER IF NOT EXISTS telemetry_insert_provenance
       BEFORE INSERT ON telemetry_timeseries BEGIN
         SELECT CASE WHEN NEW.is_simulated IS NULL OR NEW.is_simulated NOT IN(0,1) OR
           NEW.data_source IS NULL OR trim(NEW.data_source) IN('','unknown','legacy_unverified') OR
           NEW.source_ref IS NULL OR length(trim(NEW.source_ref))=0 OR NEW.raw_payload IS NULL OR
           json_valid(NEW.raw_payload)!=1 OR NEW.data_quality_flag IS NULL OR NEW.data_quality_flag NOT IN(0,1,2)
           THEN RAISE(ABORT,'Telemetry source, simulation flag, raw payload and quality are required') END;
         SELECT CASE WHEN (SELECT value FROM db_metadata WHERE key='purpose')='operational' AND NEW.is_simulated=1
           THEN RAISE(ABORT,'Simulated telemetry belongs in the demo database') END;
       END""",
    f"""CREATE TRIGGER IF NOT EXISTS telemetry_insert_duplicate
       BEFORE INSERT ON telemetry_timeseries WHEN EXISTS (
         SELECT 1 FROM telemetry_timeseries WHERE ship_id=NEW.ship_id AND
         {TELEMETRY_TIME}={key_sql('NEW.timestamp_utc')}) BEGIN
         SELECT RAISE(ABORT,'Duplicate UTC telemetry timestamp');
       END""",
    """CREATE TRIGGER IF NOT EXISTS approved_fuel_profile_no_overlap
       BEFORE INSERT ON fuel_factor_profiles WHEN NEW.review_status='APPROVED' AND EXISTS (
         SELECT 1 FROM fuel_factor_profiles WHERE ship_id=NEW.ship_id AND review_status='APPROVED'
         AND julianday(valid_from_utc)<julianday(NEW.valid_to_utc)
         AND julianday(valid_to_utc)>julianday(NEW.valid_from_utc)) BEGIN
         SELECT RAISE(ABORT,'Approved fuel profile periods overlap');
       END""",
    """CREATE TRIGGER IF NOT EXISTS approved_fuel_profile_update_no_overlap
       BEFORE UPDATE ON fuel_factor_profiles WHEN NEW.review_status='APPROVED' AND EXISTS (
         SELECT 1 FROM fuel_factor_profiles WHERE profile_id!=OLD.profile_id AND ship_id=NEW.ship_id AND review_status='APPROVED'
         AND julianday(valid_from_utc)<julianday(NEW.valid_to_utc)
         AND julianday(valid_to_utc)>julianday(NEW.valid_from_utc)) BEGIN
         SELECT RAISE(ABORT,'Approved fuel profile periods overlap');
       END""",
    """CREATE TRIGGER IF NOT EXISTS emission_period_ship_match
       BEFORE INSERT ON verified_emission_periods WHEN NEW.voyage_id IS NOT NULL AND NOT EXISTS (
         SELECT 1 FROM voyage_summary WHERE voyage_id=NEW.voyage_id AND ship_id=NEW.ship_id) BEGIN
         SELECT RAISE(ABORT,'Emission period vessel does not match voyage');
       END""",
    """CREATE TRIGGER IF NOT EXISTS emission_period_update_ship_match
       BEFORE UPDATE ON verified_emission_periods WHEN NEW.voyage_id IS NOT NULL AND NOT EXISTS (
         SELECT 1 FROM voyage_summary WHERE voyage_id=NEW.voyage_id AND ship_id=NEW.ship_id) BEGIN
         SELECT RAISE(ABORT,'Emission period vessel does not match voyage');
       END""",
]
DEFINITION_HASH = hashlib.sha256("\n".join(SCHEMA + TRIGGERS).encode()).hexdigest()


def _tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def _columns(conn, table):
    if table not in CORE_TABLES:
        raise ValueError("지원하지 않는 테이블입니다.")
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _metadata(conn, key):
    if "db_metadata" not in _tables(conn):
        return None
    row = conn.execute("SELECT value FROM db_metadata WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def _validate_existing(conn):
    tables = _tables(conn)
    app_id = conn.execute("PRAGMA application_id").fetchone()[0]
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if app_id not in (0, APPLICATION_ID):
        raise ValueError("다른 애플리케이션의 DB입니다. 변경하지 않습니다.")
    if version > SCHEMA_VERSION or (app_id == 0 and version != 0):
        raise ValueError("지원하지 않는 스키마 버전입니다. 변경하지 않습니다.")
    if tables and not CORE_TABLES.issubset(tables):
        raise ValueError("기존 DB에 예상한 세 운항 테이블이 없습니다. 임의 확장하지 않습니다.")
    for table in CORE_TABLES & tables:
        missing = MINIMUM[table] - _columns(conn, table)
        if missing:
            raise ValueError(f"기존 {table} 식별 필드가 없습니다: {sorted(missing)}")
    return tables, version


def _backup(path):
    directory = path.parent / "backups"
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{path.stem}_pre_v{SCHEMA_VERSION}_{datetime.now(UTC):%Y%m%dT%H%M%S}_{uuid.uuid4().hex[:8]}.db"
    deadline = time.monotonic() + 30
    source = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
    destination = sqlite3.connect(target)
    try:
        def progress(status, remaining, total):
            if time.monotonic() > deadline:
                raise TimeoutError("DB 백업 제한 시간을 초과했습니다. 수집 프로세스를 중지한 뒤 다시 실행해 주세요.")
        source.backup(destination, pages=1024, progress=progress, sleep=.05)
        if destination.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("백업 무결성 검사에 실패했습니다.")
        destination.close()
        source.close()
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
        return str(target)
    except Exception:
        source.close(); destination.close()
        target.unlink(missing_ok=True)
        raise


@contextmanager
def connect_writer(db_path):
    """기존 DB를 여는 수집 전용 연결. 파일을 몰래 새로 생성하지 않는다."""
    path = Path(db_path).expanduser().resolve()
    if not path.is_file():
        raise ValueError("먼저 init_maritime_db로 DB 구조를 준비해 주세요.")
    conn = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=FULL")
        if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION or conn.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID:
            raise ValueError("이 버전의 초기화 프로그램으로 스키마를 준비해야 합니다.")
        with conn:
            yield conn
    finally:
        conn.close()


def _raw_json(record):
    def clean(value):
        if isinstance(value, float) and not math.isfinite(value):
            return str(value)
        if isinstance(value, dict):
            return {str(k): clean(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [clean(v) for v in value]
        if isinstance(value, (str, int, float, bool)) or value is None:
            return value
        return str(value)
    return json.dumps(clean(dict(record)), ensure_ascii=False, sort_keys=True, allow_nan=False)


def insert_telemetry(conn, record: Mapping[str, Any]) -> dict:
    """중복 불변·품질 검사·출처 보존. conn은 connect_writer로 열어야 한다."""
    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise ValueError("수집 연결의 외래키 검증이 꺼져 있습니다.")
    ship_id = record.get("ship_id")
    if not isinstance(ship_id, str) or not ship_id.strip():
        raise ValueError("ship_id가 필요합니다.")
    source = record.get("data_source")
    ref = record.get("source_ref")
    simulated = record.get("is_simulated")
    if not isinstance(source, str) or source.strip() in ("", "unknown", "legacy_unverified") or not isinstance(ref, str) or not ref.strip():
        raise ValueError("data_source와 원본 로그를 찾을 수 있는 source_ref가 필요합니다.")
    if simulated not in (0, 1) or simulated is None:
        raise ValueError("is_simulated를 0(실측 선언) 또는 1(시뮬레이션)로 명시해 주세요.")
    if _metadata(conn, "purpose") == "operational" and simulated == 1:
        raise ValueError("시뮬레이션 데이터는 운영 DB에 넣을 수 없습니다.")
    timestamp = utc_text(record.get("timestamp_utc"))
    flag = record.get("data_quality_flag")
    if isinstance(flag, bool) or flag not in (0, 1, 2):
        raise ValueError("data_quality_flag 0(정상), 1(오류), 2(결측)를 명시해 주세요.")
    values = {}
    reasons = []
    for field in SENSOR_FIELDS:
        raw = record.get(field)
        try:
            if raw is None or isinstance(raw, bool):
                raise ValueError
            value = float(raw)
            if not math.isfinite(value):
                raise ValueError
            values[field] = value
            if (field == "latitude" and not -90 <= value <= 90 or
                field == "longitude" and not -180 <= value <= 180 or
                field == "heading" and not 0 <= value < 360 or
                field not in ("latitude", "longitude", "heading") and value < 0):
                reasons.append(field + " 범위 오류")
        except (ValueError, TypeError, OverflowError):
            values[field] = None
            reasons.append(field + " 미수신/비정상 값")
    if reasons and flag == 0:
        flag = 1
    has_stw_col = "stw" in _columns(conn, "telemetry_timeseries")
    stw_val = None
    if "stw" in record and record.get("stw") is not None:
        raw_stw = record.get("stw")
        try:
            if isinstance(raw_stw, bool):
                raise ValueError
            parsed_stw = float(raw_stw)
            if not math.isfinite(parsed_stw) or parsed_stw < 0:
                raise ValueError
            stw_val = parsed_stw
        except (ValueError, TypeError, OverflowError):
            reasons.append("stw 범위/형식 오류")
            if flag == 0:
                flag = 1
    quality = "; ".join(filter(None, [str(record.get("quality_detail") or "")] + reasons))
    extra_cols = {"stw": stw_val} if has_stw_col else {}
    normalized = {"ship_id": ship_id, "timestamp_utc": timestamp, **values, **extra_cols,
                  "data_quality_flag": flag, "quality_detail": quality, "data_source": source,
                  "is_simulated": int(simulated), "source_ref": ref,
                  "received_at_utc": now_text(), "raw_payload": _raw_json(record)}
    existing = conn.execute(
        f"SELECT * FROM telemetry_timeseries WHERE ship_id=? AND {TELEMETRY_TIME}=?",
        (ship_id, microseconds(timestamp)),
    ).fetchall()
    if existing:
        if len(existing) != 1:
            raise ValueError("기존 같은 시각의 중복 표본이 있습니다. 원본을 확인해 주세요.")
        old = dict(existing[0])
        compare = list(SENSOR_FIELDS) + (["stw"] if has_stw_col else []) + ["data_quality_flag", "data_source", "is_simulated", "source_ref", "quality_detail"]
        if any(old.get(key) != normalized[key] for key in compare):
            raise ValueError("같은 UTC 시각에 다른 값 또는 출처가 존재합니다. 기존 데이터를 덮어쓰지 않습니다.")
        conn.execute("INSERT INTO ingestion_events(received_at_utc,ship_id,timestamp_utc,source_ref,outcome,detail) VALUES(?,?,?,?,?,?)",
                     (now_text(), ship_id, timestamp, ref, "DUPLICATE_IDENTICAL", "동일 샘플 재전송 · 기존 값 보존"))
        return {"status": "DUPLICATE_IDENTICAL", "log_id": old["log_id"]}
    fields = list(normalized)
    try:
        cursor = conn.execute(f"INSERT INTO telemetry_timeseries({','.join(fields)}) VALUES({','.join('?' for _ in fields)})",
                              [normalized[field] for field in fields])
    except sqlite3.IntegrityError as exc:
        if "NOT NULL constraint failed: telemetry_timeseries." not in str(exc):
            raise
        # 기존 스키마는 재작성하지 않는다. 0으로 바꾸는 대신 거부된 원본을 별도로 보존한다.
        detail = json.dumps({"error": str(exc), "raw_record": json.loads(normalized["raw_payload"])}, ensure_ascii=False)
        conn.execute("INSERT INTO ingestion_events(received_at_utc,ship_id,timestamp_utc,source_ref,outcome,detail) VALUES(?,?,?,?,?,?)",
                     (now_text(), ship_id, timestamp, ref, "REJECTED_LEGACY_SCHEMA", detail))
        return {"status": "REJECTED_LEGACY_SCHEMA", "log_id": None, "message": "기존 NOT NULL 제약이 미수신 값을 거부했습니다. 원본은 수집 이벤트에 보존했습니다."}
    conn.execute("INSERT INTO ingestion_events(received_at_utc,ship_id,timestamp_utc,source_ref,outcome,detail) VALUES(?,?,?,?,?,?)",
                 (now_text(), ship_id, timestamp, ref, "INSERTED", quality or "수집 입력 검증 통과"))
    return {"status": "INSERTED", "log_id": cursor.lastrowid, "data_quality_flag": flag}


def _seed_demo(conn):
    if _metadata(conn, "purpose") != "demo":
        raise ValueError("운영 DB에는 데모를 삽입하지 않습니다.")
    vessel = {"ship_id": "DEMO-CONTAINER-01", "ship_name": "DEMO CONTAINER VESSEL", "ship_type": "Container Ship",
              "dwt": 95000.0, "gt": 90000.0, "built_year": 2022, "ice_class": "None",
              "data_source": "simulation", "is_simulated": 1, "source_ref": "maritime-demo-v1", "created_at_utc": now_text()}
    voyage = {"voyage_id": "DEMO-VOY-20260628", "ship_id": vessel["ship_id"], "departure_port": "DEMO BUSAN", "arrival_port": "DEMO ROTTERDAM",
              "departure_time": "2026-06-27 12:00:00", "arrival_time": "2026-06-28 12:00:00", "ballast_laden": "Laden",
              "cargo_carried_mt": 85000.0, "eu_related": 1, "data_source": "simulation", "is_simulated": 1,
              "source_ref": "maritime-demo-v1", "created_at_utc": now_text()}
    for table, key, data in (("vessel_particulars", "ship_id", vessel), ("voyage_summary", "voyage_id", voyage)):
        old = conn.execute(f"SELECT * FROM {table} WHERE {key}=?", (data[key],)).fetchone()
        if old is not None:
            old = dict(old)
            if any(old.get(field) != value for field, value in data.items() if field != "created_at_utc"):
                raise ValueError("기존 데모 내용이 변경되어 있습니다. 덮어쓰지 않습니다.")
        else:
            fields = list(data)
            conn.execute(f"INSERT INTO {table}({','.join(fields)}) VALUES({','.join('?' for _ in fields)})", list(data.values()))
    start = datetime(2026, 6, 27, 12, tzinfo=UTC)
    inserted = 0
    for hour in range(25):  # 24시간을 적분하려면 시작/종료를 포함한 25개 시간당 표본이 필요하다.
        result = insert_telemetry(conn, {"ship_id": vessel["ship_id"], "timestamp_utc": utc_text(start + timedelta(hours=hour)),
            "latitude": 27.97 + hour * .05, "longitude": 122.10 + hour * .08, "sog": 18.6,
            "heading": 180.0, "me_rpm": 84.2, "me_power_kw": 19481.0,
            "foc_vlsfo_flow_t_h": .61, "foc_lsmgo_flow_t_h": 0, "foc_lng_flow_t_h": .67,
            "data_quality_flag": 0, "data_source": "simulation", "is_simulated": 1, "source_ref": "maritime-demo-v1"})
        inserted += result["status"] == "INSERTED"
    return inserted


def _diagnostics(conn):
    tables = _tables(conn)
    counts = {table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in CORE_TABLES if table in tables}
    warnings = []
    duplicates = invalid_times = unknown = 0
    if "telemetry_timeseries" in tables:
        duplicates = conn.execute(f"""SELECT COUNT(*) FROM (SELECT ship_id,{TELEMETRY_TIME} tk,COUNT(*) n
            FROM telemetry_timeseries WHERE {TELEMETRY_TIME} IS NOT NULL GROUP BY ship_id,tk HAVING n>1)""").fetchone()[0]
        invalid_times = conn.execute(f"SELECT COUNT(*) FROM telemetry_timeseries WHERE timestamp_utc IS NULL OR {TELEMETRY_TIME} IS NULL").fetchone()[0]
        if {"is_simulated", "data_source"}.issubset(_columns(conn, "telemetry_timeseries")):
            unknown = conn.execute("SELECT COUNT(*) FROM telemetry_timeseries WHERE is_simulated IS NULL OR data_source IN('unknown','legacy_unverified')").fetchone()[0]
        if duplicates:
            warnings.append(f"동일 UTC 시각 중복 그룹 {duplicates}개 · 원본을 보존했으며 계산 도구가 제외 처리합니다.")
        if invalid_times:
            warnings.append(f"해석 불가능한 시각 {invalid_times}개 · 수집 원본을 확인해야 합니다.")
        if unknown:
            warnings.append(f"실측/시뮬레이션 또는 출처 미확인 표본 {unknown}개 · 자동 승인하지 않았습니다.")
    fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_issues:
        warnings.append(f"기존 외래키 연결 오류 {len(fk_issues)}개 · 삭제하지 않았습니다.")
    return {"row_counts": counts, "duplicate_timestamp_groups": duplicates, "invalid_timestamp_rows": invalid_times,
            "unverified_source_rows": unknown, "foreign_key_issue_count": len(fk_issues), "warnings": warnings}


def get_db_status(db_path):
    path = Path(db_path).expanduser().resolve()
    if not path.is_file():
        return {"status": "NOT_FOUND", "db_path": str(path)}
    if path.stat().st_size == 0:
        return {"status": "UNINITIALIZED", "db_path": str(path), "schema_version": 0}
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        conn.execute("PRAGMA query_only=ON")
        tables, version = _validate_existing(conn)
        if not CORE_TABLES.issubset(tables):
            return {"status": "UNINITIALIZED", "db_path": str(path), "schema_version": version}
        status = "READY" if version == SCHEMA_VERSION else "LEGACY_UNMIGRATED"
        return {"status": status, "db_path": str(path), "schema_version": version,
                "purpose": _metadata(conn, "purpose") or "legacy_unverified", "journal_mode": conn.execute("PRAGMA journal_mode").fetchone()[0],
                **_diagnostics(conn)}
    finally:
        conn.close()


def init_maritime_db(db_path=None, *, include_demo=False):
    """기본 실행은 운영 구조만 생성한다. 기존 원본 값은 변경하지 않는다."""
    default = ROOT / "data" / ("maritime_demo.db" if include_demo else "maritime_ops.db")
    path = Path(db_path or (default if include_demo else os.getenv("MARITIME_DB_PATH", str(default)))).expanduser().resolve()
    existed = path.is_file() and path.stat().st_size > 0
    backup = None
    if existed:
        old = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            tables, version = _validate_existing(old)
            purpose = _metadata(old, "purpose")
            if include_demo and purpose != "demo":
                raise ValueError("기존 운영/출처 미확인 DB에 데모를 넣지 않습니다. 별도 새 경로를 지정해 주세요.")
            if not include_demo and purpose == "demo":
                raise ValueError("데모 DB를 운영 DB로 재분류하지 않습니다. --demo로 관리해 주세요.")
            should_backup = bool(tables) and version < SCHEMA_VERSION
        finally:
            old.close()
        if should_backup:
            backup = _backup(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=FULL")
        if conn.execute("SELECT json_valid('{}')").fetchone()[0] != 1:
            raise RuntimeError("SQLite JSON 기능이 필요합니다.")
        tables, version = _validate_existing(conn)
        legacy = bool(tables & CORE_TABLES) and version == 0
        conn.execute("BEGIN IMMEDIATE")
        try:
            # 잠금 획득 뒤 버전을 재확인한다. executescript의 암묵적 커밋을 사용하지 않는다.
            tables, version = _validate_existing(conn)
            if version < SCHEMA_VERSION:
                for table in CORE_TABLES & tables:
                    columns = _columns(conn, table)
                    for name, sql_type in ADDITIONS[table].items():
                        if name not in columns:
                            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}")
                for statement in SCHEMA:
                    conn.execute(statement)
                purpose = "demo" if include_demo else "operational"
                for key, value in {"purpose": purpose, "created_at_utc": now_text(), "timezone": "UTC", "measurement_units": "SOG=kn; fuel_flow=t/h; fuel_mass=t; CO2=tCO2",
                                   "legacy_constraints_preserved": "1" if legacy else "0"}.items():
                    conn.execute("INSERT INTO db_metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO NOTHING", (key, value))
                for statement in TRIGGERS:
                    conn.execute(statement)
                conn.execute("INSERT INTO schema_migrations(version,applied_at_utc,definition_sha256,legacy_preserved) VALUES(?,?,?,?)",
                             (SCHEMA_VERSION, now_text(), DEFINITION_HASH, int(legacy)))
                conn.execute(f"PRAGMA application_id={APPLICATION_ID}")
                conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            if include_demo:
                inserted = _seed_demo(conn)
            else:
                inserted = 0
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        # 로컬 디스크에서 한 수집자 쓰기와 읽기 전용 도구 조회를 분리한다.
        journal = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if journal.lower() != "wal":
            raise RuntimeError("WAL 모드 설정을 확인할 수 없습니다. 로컬 디스크 경로와 다른 프로세스를 확인해 주세요.")
        result = {"status": "READY", "db_path": str(path), "schema_version": SCHEMA_VERSION,
                  "purpose": _metadata(conn, "purpose"), "backup_path": backup,
                  "demo_samples_inserted": inserted, "journal_mode": journal, **_diagnostics(conn)}
        if _metadata(conn, "legacy_constraints_preserved") == "1":
            result["warnings"].append("기존 테이블의 제약·기본값은 보존했습니다. 신규 수집은 insert_telemetry를 통해 미수신 값을 NULL로 명시해야 합니다.")
        return result
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description="운항 DB 구조 준비 / 원본 보존 / 데모 분리")
    parser.add_argument("--db", help="DB 경로 (기본: 프로젝트 data/)")
    parser.add_argument("--demo", action="store_true", help="별도 데모 DB에 고정 시뮬레이션 데이터 생성")
    parser.add_argument("--check", action="store_true", help="읽기 전용 상태 조회")
    args = parser.parse_args()
    try:
        if args.check:
            default = ROOT / "data" / ("maritime_demo.db" if args.demo else "maritime_ops.db")
            path = args.db or (str(default) if args.demo else os.getenv("MARITIME_DB_PATH", str(default)))
            result = get_db_status(path)
        else:
            result = init_maritime_db(args.db, include_demo=args.demo)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, RuntimeError, sqlite3.Error, OSError) as exc:
        parser.exit(1, f"[실패] {exc}\n")


if __name__ == "__main__":
    main()

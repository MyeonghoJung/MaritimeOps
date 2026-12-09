"""Declared technical-file EEXI and period transport work for the standard operations DB."""
import hashlib
import json
import math

from .db_init import connect_writer, utc_text

VESSEL_FIELDS = ("eexi_attained", "eexi_required", "eexi_source_ref")
PERIOD_FIELDS = ("transport_work", "transport_unit", "source_ref")


def read_inputs(conn, ship_id, start, end):
    profile = dict(eexi_attained=None, eexi_required=None, eexi_source_ref="")
    extra = dict(transport_work=None, transport_unit="t·nm", source_ref="")
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE name IN ('vessel_efficiency_reference','period_transport_work')")}
    if "vessel_efficiency_reference" in tables:
        row = conn.execute("SELECT eexi_attained,eexi_required,eexi_source_ref FROM vessel_efficiency_reference WHERE ship_id=?",
                           (ship_id,)).fetchone()
        if row:
            profile.update(zip(VESSEL_FIELDS, row))
    if "period_transport_work" in tables:
        row = conn.execute("SELECT transport_work,transport_unit,source_ref FROM period_transport_work WHERE ship_id=? AND start_time_utc=? AND end_time_utc=?",
                           (ship_id, utc_text(start), utc_text(end))).fetchone()
        if row:
            extra.update(zip(PERIOD_FIELDS, row))
    digest = hashlib.sha256(json.dumps([ship_id, utc_text(start), utc_text(end), profile, extra],
                                      sort_keys=True).encode()).hexdigest()
    return {"adapter": "standard", "profile": profile, "extra": extra, "id": digest}


def save_inputs(db, scope, profile, extra, expected):
    if set(profile) != set(VESSEL_FIELDS) or set(extra) != set(PERIOD_FIELDS):
        raise ValueError("EEXI 기술파일과 해당 기간 수송작업량 항목을 확인하세요.")
    for mapping, key in ((profile, "eexi_attained"), (profile, "eexi_required"), (extra, "transport_work")):
        val = mapping[key]
        if val is not None and (type(val) not in (int, float) or not math.isfinite(val) or val < 0 or (key == "transport_work" and val <= 0)):
            raise ValueError(f"{key} 값의 범위를 확인하세요.")
    if extra["transport_unit"] not in ("passenger·nm", "t·nm"):
        raise ValueError("수송작업량 단위를 확인하세요.")
    for mapping, key, has_data in ((profile, "eexi_source_ref", any(profile[k] is not None for k in VESSEL_FIELDS[:2])),
                                    (extra, "source_ref", extra["transport_work"] is not None)):
        ref = mapping[key]
        if not isinstance(ref, str) or len(ref) > 2000 or (has_data and not ref.strip()):
            raise ValueError("입력값의 원본 자료 출처를 적어 주세요.")
    vessel, start, end = scope["ship_id"], utc_text(scope["start_time"]), utc_text(scope["end_time"])
    with connect_writer(db) as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS vessel_efficiency_reference (
                ship_id TEXT PRIMARY KEY NOT NULL,
                eexi_attained REAL CHECK(eexi_attained IS NULL OR eexi_attained>=0),
                eexi_required REAL CHECK(eexi_required IS NULL OR eexi_required>=0),
                eexi_source_ref TEXT NOT NULL DEFAULT '',
                FOREIGN KEY(ship_id) REFERENCES vessel_particulars(ship_id))"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS period_transport_work (
                ship_id TEXT NOT NULL,
                start_time_utc TEXT NOT NULL,
                end_time_utc TEXT NOT NULL,
                transport_work REAL CHECK(transport_work IS NULL OR transport_work>0),
                transport_unit TEXT NOT NULL DEFAULT 't·nm' CHECK(transport_unit IN('passenger·nm','t·nm')),
                source_ref TEXT NOT NULL DEFAULT '',
                PRIMARY KEY(ship_id, start_time_utc, end_time_utc),
                FOREIGN KEY(ship_id) REFERENCES vessel_particulars(ship_id))"""
        )
        if read_inputs(conn, vessel, start, end)["id"] != expected:
            raise ValueError("계산 기준이 변경되었습니다. 다시 열어 주세요.")
        conn.execute("""INSERT INTO vessel_efficiency_reference VALUES(?,?,?,?) ON CONFLICT(ship_id)
                     DO UPDATE SET eexi_attained=excluded.eexi_attained,eexi_required=excluded.eexi_required,
                                   eexi_source_ref=excluded.eexi_source_ref""",
                     (vessel, *(profile[k] for k in VESSEL_FIELDS)))
        conn.execute("""INSERT INTO period_transport_work VALUES(?,?,?,?,?,?) ON CONFLICT(ship_id,start_time_utc,end_time_utc)
                     DO UPDATE SET transport_work=excluded.transport_work,transport_unit=excluded.transport_unit,
                                   source_ref=excluded.source_ref""",
                     (vessel, start, end, *(extra[k] for k in PERIOD_FIELDS)))
        return read_inputs(conn, vessel, start, end)

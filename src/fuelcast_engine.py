"""FuelCast 공개 실측자료의 표시용 시간축, 기간 집계와 내보내기.

표시용 날짜와 분석 기준연도를 분리하고, 설정한 계수로 기간 참고 지표를 계산한다.
원본 parquet와 source_index를 보존하며 질량유량 kg/s, 속력 m/s를 적분한다.
이 모듈의 조회는 읽기 전용이며 기존 운영 DB에는 쓰지 않는다.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import sqlite3
import tempfile
import uuid
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

SHIP_ID = "FUELCAST-CPS-POSEIDON"
TIME_BASIS = "DISPLAY_OFFSET"
DEFAULT_ORIGIN = "2025-01-01 00:00:00"
SOURCE_URL = "https://huggingface.co/datasets/krohnedigital/FuelCast"
SOURCE_SHA256 = "fcc4fff3e86de3d02b034376429e4cd98c794befb4e8f610187643d52552571b"
UTC = timezone.utc
TIME_NOTICE = "날짜는 원본 index × 5분에 표시용 기준일을 더한 값입니다. 실제 운항일은 공개되지 않았습니다."
from .fuelcast_calculations import (load_profile, normalize_profile, save_profile, profile_id, period_key, complete_metrics)


def timestamp(value):
    stamp = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    return stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)


def time_text(value):
    return timestamp(value).strftime("%Y-%m-%d %H:%M:%S")


def finite(value):
    if value is None or isinstance(value, bool):
        return None
    value = float(value)
    return value if math.isfinite(value) and value >= 0 else None


def _mean_heading(values):
    """0~360도 선수방위(침로)의 원형 평균. 상쇄되어 방향을 확정할 수 없으면 None."""
    valid = [float(v) for v in values if v is not None and not isinstance(v, bool) and math.isfinite(float(v))]
    if not valid:
        return None
    sin_sum = sum(math.sin(math.radians(v)) for v in valid)
    cos_sum = sum(math.cos(math.radians(v)) for v in valid)
    if math.hypot(cos_sum, sin_sum) / len(valid) < 1e-9:
        return None
    angle = math.degrees(math.atan2(sin_sum, cos_sum)) % 360.0
    return 0.0 if abs(angle - 360.0) < 1e-9 or abs(angle) < 1e-9 else angle


def _row_fuel_classified(row):
    if not row.get("fuel_classification_complete"):
        return False
    unknown = row.get("fuel_unknown_kg_s")
    if unknown is None:
        return True
    if isinstance(unknown, bool):
        return False
    val = float(unknown)
    return math.isfinite(val) and val <= 1e-9


@contextmanager
def reader(path):
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
        yield conn
    finally:
        conn.close()


def metadata(path):
    with reader(path) as conn:
        info = dict(conn.execute("SELECT key,value FROM replay_metadata"))
    if info.get("time_basis") != TIME_BASIS or info.get("status") != "READY":
        raise ValueError("FuelCast 데이터베이스가 준비되지 않았습니다. import_fuelcast.py를 실행하세요.")
    if info.get("schema_version") != "fuelcast-replay/2.0":
        raise ValueError("FuelCast DB 업데이트가 필요합니다. 앱을 종료하고 python import_fuelcast.py 를 실행하세요. 기존 DB는 자동 백업됩니다.")
    return info


def validate_period(path, ship_id, start, end):
    if ship_id != SHIP_ID:
        raise ValueError("FuelCast 공개본의 대상 선박은 CPS Poseidon입니다.")
    a, b = timestamp(start), timestamp(end)
    info = metadata(path)
    if not a < b:
        raise ValueError("종료 시각은 시작 시각보다 뒤여야 합니다.")
    if a < timestamp(info["first_display_time"]) or b > timestamp(info["last_display_time"]):
        raise ValueError(f"조회 가능 기간: {info['first_display_time']} ~ {info['last_display_time']} (표시용 날짜)")
    return a, b, info


def rows_for_period(path, start, end, *, boundaries=False):
    a, b = time_text(start), time_text(end)
    with reader(path) as conn:
        rows = list(conn.execute("SELECT * FROM fuelcast_samples WHERE timestamp_utc>=? AND timestamp_utc<=? ORDER BY timestamp_utc", (a, b)))
        if boundaries:
            before = conn.execute("SELECT * FROM fuelcast_samples WHERE timestamp_utc<? ORDER BY timestamp_utc DESC LIMIT 1", (a,)).fetchone()
            after = conn.execute("SELECT * FROM fuelcast_samples WHERE timestamp_utc>? ORDER BY timestamp_utc LIMIT 1", (b,)).fetchone()
            if before is not None:
                rows.insert(0, before)
            if after is not None:
                rows.append(after)
    return [dict(r) for r in rows]


MEASURES = {
    "fuel": ("total_fuel_kg_s", 1000.0),
    "distance": ("sog_ms", 1852.0),
    "stw_distance": ("stw_ms", 1852.0),
    "power": ("total_engine_power_w", 1000.0),
    "rpm": ("generator1_rpm", 1.0),
}


def _accumulate(rows, start, end):
    """표본 시간차로 적분하며 선택 경계는 인접한 유효 5분 표본으로 보간한다."""
    totals = defaultdict(float)
    covered = defaultdict(float)
    for left, right in zip(rows, rows[1:]):
        t0, t1 = timestamp(left["timestamp_utc"]), timestamp(right["timestamp_utc"])
        span = (t1 - t0).total_seconds()
        if span <= 0 or span > 300:
            continue
        lo, hi = max(start, t0), min(end, t1)
        seconds = (hi - lo).total_seconds()
        if seconds <= 0:
            continue
        for key, (field, scale) in MEASURES.items():
            v0, v1 = finite(left[field]), finite(right[field])
            if v0 is None or v1 is None:
                continue
            x0 = v0 + (v1 - v0) * (lo - t0).total_seconds() / span
            x1 = v0 + (v1 - v0) * (hi - t0).total_seconds() / span
            totals[key] += (x0 + x1) * 0.5 * seconds / scale
            covered[key] += seconds
    return totals, covered


def _carbon_stats(rows, start, end, profile):
    fuels = {"DM": ("fuel_dm_kg_s", profile["cf_dm"]), "RM 180": ("fuel_rm180_kg_s", profile["cf_rm180"]),
             "RM 380": ("fuel_rm380_kg_s", profile["cf_rm380"])}
    masses = {k: 0.0 for k in fuels}
    co2 = common_co2 = common_distance = carbon_seconds = common_seconds = 0.0
    for left, right in zip(rows, rows[1:]):
        t0, t1 = timestamp(left["timestamp_utc"]), timestamp(right["timestamp_utc"])
        span = (t1-t0).total_seconds()
        lo, hi = max(start,t0), min(end,t1)
        dt = (hi-lo).total_seconds()
        if not 0 < span <= 300 or dt <= 0 or not _row_fuel_classified(left) or not _row_fuel_classified(right):
            continue
        fractions = ((lo-t0).total_seconds()/span,(hi-t0).total_seconds()/span)
        interval_masses = {}
        for name,(field,cf) in fuels.items():
            x,y = finite(left[field]),finite(right[field])
            if x is None or y is None:break
            interval_masses[name] = ((x+(y-x)*fractions[0])+(x+(y-x)*fractions[1]))*.5*dt/1000
        if len(interval_masses)!=len(fuels):continue
        carbon_seconds += dt
        amount = sum(interval_masses[k]*fuels[k][1] for k in fuels)
        co2 += amount
        for k,v in interval_masses.items():masses[k] += v
        x,y = finite(left["sog_ms"]),finite(right["sog_ms"])
        if x is None or y is None:continue
        common_seconds += dt;common_co2 += amount
        common_distance += ((x+(y-x)*fractions[0])+(x+(y-x)*fractions[1]))*.5*dt/1852
    return (co2 if carbon_seconds else None,common_co2 if common_seconds else None,
            common_distance if common_seconds else None,common_seconds/3600,carbon_seconds/3600,
            masses if carbon_seconds else {k:None for k in fuels})


def _calculate_rows(a, b, info, rows, profile):
    totals, covered = _accumulate(rows, a, b)
    carbon = _carbon_stats(rows, a, b, profile)
    carbon_seconds = carbon[4] * 3600
    seconds = (b - a).total_seconds()
    complete = (
        all(abs(covered[k] - seconds) < 1e-5 for k in ("fuel", "distance"))
        and abs(carbon_seconds - seconds) < 1e-5
    )
    fuel = totals["fuel"] if covered["fuel"] else None
    distance = totals["distance"] if covered["distance"] else None
    stw_distance = totals["stw_distance"] if covered["stw_distance"] else None
    result = {
        "schema_version": "fuelcast-replay/2.0", "ship_id": SHIP_ID,
        "status": "SUCCESS" if complete else "PARTIAL",
        "start_time": time_text(a), "end_time": time_text(b),
        "time_basis": TIME_BASIS, "display_origin_utc": info["display_origin_utc"],
        "actual_operating_dates_known": False, "regulatory_eligible": False,
        "data_source": SOURCE_URL, "source_sha256": info["source_sha256"],
        "is_simulated": False, "is_public_replay": True,
        "total_fuel_mt": fuel, "total_distance_nm": distance,
        "average_sog_kn": distance / (covered["distance"] / 3600) if covered["distance"] else None,
        "average_stw_kn": stw_distance / (covered["stw_distance"] / 3600) if covered["stw_distance"] else None,
        "average_power_kw": totals["power"] / covered["power"] if covered["power"] else None,
        "average_rpm": totals["rpm"] / covered["rpm"] if covered["rpm"] else None,
        "fuel_coverage_percent": covered["fuel"] / seconds * 100,
        "distance_coverage_percent": covered["distance"] / seconds * 100,
        "requested_hours": seconds / 3600,
        "co2_emissions_mt": None, "attained_cii": None, "required_cii": None,
        "cii_rating": None, "eu_ets_allowance_eua": None,
        "data_quality": {"complete": complete, "covered_hours": min(covered["fuel"], covered["distance"], carbon_seconds) / 3600,
                         "requested_hours": seconds / 3600,
                         "fuel_covered_hours": covered["fuel"] / 3600,
                         "distance_covered_hours": covered["distance"] / 3600},
        "data_provenance": {"unknown_provenance_samples": 0, "simulated_samples": 0,
                            "time_basis": TIME_BASIS},
        "warnings": [TIME_NOTICE, profile["fuel_mapping_basis"],
                     "CII는 연료별 CO₂와 거리가 모두 유효한 동일 구간으로 산출한 보정 전 기간 참고값입니다."],
    }
    if not complete:
        result["warnings"].append("결측은 항목별로 구분합니다. 연료와 거리의 유효 시간 및 부분 집계를 함께 확인하세요.")
    complete_metrics(result, *carbon, profile)
    result["data_quality"]["cii_common_hours"] = result["cii_common_hours"]
    result["data_quality"]["carbon_covered_hours"] = result["requested_hours"] * result["carbon_coverage_percent"] / 100
    result["stats"] = {}
    period_rows = [r for r in rows if a <= timestamp(r["timestamp_utc"]) <= b]
    stat_specs = (
        ("sog_kn", "sog_ms", 3600.0 / 1852.0, False),
        ("stw_kn", "stw_ms", 3600.0 / 1852.0, False),
        ("power_kw", "total_engine_power_w", 0.001, False),
        ("fuel_flow_t_h", "total_fuel_kg_s", 3.6, False),
        ("generator1_rpm", "generator1_rpm", 1.0, False),
        ("wind_m_s", "wind_m_s", 1.0, False),
        ("wave_height_m", "wave_height_m", 1.0, False),
        ("air_temperature_c", "air_temperature_c", 1.0, True),
        ("heading", "heading", 1.0, False),
        ("latitude", "latitude", 1.0, True),
        ("longitude", "longitude", 1.0, True),
    )
    for key, field, scale, allow_negative in stat_specs:
        values = []
        for r in period_rows:
            raw_val = r.get(field)
            if raw_val is None or isinstance(raw_val, bool):
                continue
            val = float(raw_val)
            if math.isfinite(val) and (allow_negative or val >= 0) and (key != "heading" or val <= 360):
                values.append(val * scale)
        if values:
            mean_val = _mean_heading(values) if key == "heading" else (sum(values) / len(values))
            result["stats"][key] = {"mean": mean_val, "min": min(values), "max": max(values)}
        elif key in {"wind_m_s", "wave_height_m", "air_temperature_c", "generator1_rpm", "sog_kn", "power_kw", "fuel_flow_t_h"}:
            result["stats"][key] = {"mean": None, "min": None, "max": None}
    if result["average_stw_kn"] is None and (result["stats"].get("stw_kn") or {}).get("mean") is not None:
        result["average_stw_kn"] = result["stats"]["stw_kn"]["mean"]
    if result["average_rpm"] is None and (result["stats"].get("generator1_rpm") or {}).get("mean") is not None:
        result["average_rpm"] = result["stats"]["generator1_rpm"]["mean"]
    result["latest_telemetry"] = None
    if period_rows:
        last_row = period_rows[-1]
        snap = {"timestamp_utc": last_row["timestamp_utc"]}
        for key, field, scale, allow_negative in stat_specs:
            raw_val = last_row.get(field)
            if raw_val is not None and not isinstance(raw_val, bool):
                val = float(raw_val)
                if math.isfinite(val) and (allow_negative or val >= 0):
                    snap[key] = val * scale
        result["latest_telemetry"] = snap
    return result


def calculate_period(path, ship_id, start, end, profile=None):
    a,b,info=validate_period(path,ship_id,start,end)
    p=normalize_profile(profile) if profile is not None else load_profile(path)
    return _calculate_rows(a,b,info,rows_for_period(path,a,b,boundaries=True),p)


def daily_totals(path, ship_id, start, end, profile=None):
    """표시용 날짜의 자정으로 구간을 나누고, 전체 집계와 같은 적분을 사용한다."""
    a, b, info = validate_period(path, ship_id, start, end)
    p=normalize_profile(profile) if profile is not None else load_profile(path)
    rows = rows_for_period(path, a, b, boundaries=True)
    cursor = a
    # 각 표본 구간은 최대 두 개의 일별 버킷에만 들어간다.
    buckets = []
    pos = 0
    while cursor < b:
        right = min(b, cursor.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1))
        while pos + 1 < len(rows) and timestamp(rows[pos + 1]["timestamp_utc"]) <= cursor:
            pos += 1
        finish = pos
        while finish < len(rows) and timestamp(rows[finish]["timestamp_utc"]) < right:
            finish += 1
        segment = rows[pos:min(finish + 1, len(rows))]
        sums, covered = _accumulate(segment, cursor, right)
        hours = (right - cursor).total_seconds() / 3600
        buckets.append({"display_date": cursor.strftime("%Y-%m-%d"), "start": time_text(cursor), "end": time_text(right),
                        "fuel_t": sums["fuel"] if covered["fuel"] else None,
                        "distance_nm": sums["distance"] if covered["distance"] else None,
                        "fuel_coverage_percent": covered["fuel"] / (hours * 3600) * 100,
                        "distance_coverage_percent": covered["distance"] / (hours * 3600) * 100})
        detail=_calculate_rows(cursor,right,info,segment,p)
        buckets[-1].update(co2_t=detail["co2_emissions_mt"],cii_co2_t=detail["cii_co2_emissions_mt"],cii_distance_nm=detail["cii_distance_nm"],cii=detail["attained_cii"],cii_grade=detail["cii_rating"],
                           cii_coverage_percent=detail["cii_coverage_percent"])
        cursor = right
    return buckets


def export_csv(path, ship_id, start, end, output_dir, profile=None):
    a, b, info = validate_period(path, ship_id, start, end)
    directory = Path(output_dir).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"FuelCast_Poseidon_DISPLAY_DATES_{uuid.uuid4().hex}.csv"
    p=normalize_profile(profile) if profile is not None else load_profile(path)
    pid=profile_id(p)
    with reader(path) as conn:
        raw_names=[r[1] for r in conn.execute('PRAGMA table_info(fuelcast_raw)') if r[1]!='source_index']
    quoted=lambda name:'"'+name.replace('"','""')+'"'
    columns=', '.join('r.'+quoted(n)+' AS '+quoted('raw_'+n) for n in raw_names)
    sql='SELECT s.*'+(', '+columns if columns else '')+' FROM fuelcast_samples s JOIN fuelcast_raw r ON r.source_index=s.source_index WHERE s.timestamp_utc>=? AND s.timestamp_utc<=? ORDER BY s.timestamp_utc'
    fields = ["ship_id", "source_index", "display_time_utc", "time_basis", "sog_kn", "total_fuel_t_h", "total_engine_power_kw", "generator1_rpm",
              "DM_t_h","RM180_t_h","RM380_t_h","co2_t_h","fuel_classification_complete","calculation_profile_id","reference_year",
              "analysis_gt","cf_dm","cf_rm180","cf_rm380","ets_scope_fraction"] + ['raw_'+n for n in raw_names]
    with target.open("x", encoding="utf-8-sig", newline="") as f, reader(path) as conn:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for row in conn.execute(sql,(time_text(a),time_text(b))):
            def scaled(field, factor):
                value = finite(row[field])
                return "" if value is None else value * factor
            writer.writerow({**{'raw_'+n:row['raw_'+n] for n in raw_names},"ship_id": ship_id, "source_index": row["source_index"],
                             "display_time_utc": row["timestamp_utc"], "time_basis": TIME_BASIS,
                             "sog_kn": scaled("sog_ms", 3600 / 1852),
                             "total_fuel_t_h": scaled("total_fuel_kg_s", 3.6),
                             "total_engine_power_kw": scaled("total_engine_power_w", .001),
                             "generator1_rpm": row["generator1_rpm"],
                             "DM_t_h":scaled("fuel_dm_kg_s",3.6),"RM180_t_h":scaled("fuel_rm180_kg_s",3.6),"RM380_t_h":scaled("fuel_rm380_kg_s",3.6),
                             "co2_t_h":(
                                 (finite(row["fuel_dm_kg_s"])*p["cf_dm"]+finite(row["fuel_rm180_kg_s"])*p["cf_rm180"]+finite(row["fuel_rm380_kg_s"])*p["cf_rm380"])*3.6
                                 if _row_fuel_classified(dict(row)) and all(finite(row[col]) is not None for col in ("fuel_dm_kg_s","fuel_rm180_kg_s","fuel_rm380_kg_s"))
                                 else ""
                             ),
                             "fuel_classification_complete":row["fuel_classification_complete"],"calculation_profile_id":pid,"reference_year":p["reference_year"],
                             "analysis_gt":p['gt'],"cf_dm":p['cf_dm'],"cf_rm180":p['cf_rm180'],"cf_rm380":p['cf_rm380'],"ets_scope_fraction":p['ets_scope_fraction']})
    return str(target)


def build_analysis_report(result, daily, output_dir, job_id, report_type="공개 운항자료 분석"):
    """집계 결과를 재계산하지 않고 표시용 날짜와 유효율을 DOCX에 기록한다."""
    if result.get("time_basis") != TIME_BASIS or result.get("ship_id") != SHIP_ID:
        raise ValueError("FuelCast 공개자료의 집계 결과가 필요합니다.")
    from docx import Document
    from docx.shared import Inches, Pt, RGBColor
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    doc = Document()
    section = doc.sections[0]
    section.page_width, section.page_height = Inches(8.27), Inches(11.69)
    section.left_margin = section.right_margin = Inches(.7)
    section.top_margin = section.bottom_margin = Inches(.65)
    for name in ("Normal", "Title", "Subtitle", "Heading 1", "Heading 2"):
        s = doc.styles[name]
        s.font.name = "Malgun Gothic"
        s.font.color.rgb = RGBColor(0, 0, 0)
        s.element.get_or_add_rPr().get_or_add_rFonts().set(qn("w:eastAsia"), "Malgun Gothic")
    for border in list(doc.styles.element.iter(qn("w:pBdr"))):
        border.getparent().remove(border)
    doc.styles["Normal"].font.size = Pt(10)
    doc.styles["Normal"].paragraph_format.space_after = Pt(5)
    titles={"공개 운항자료 분석":"운항 실적 분석", "정오보고서 초안":"정오보고서 초안", "EU MRV 항차 초안":"MRV 기간 검토 초안"}
    if report_type not in titles:raise ValueError("지원하지 않는 보고서 유형")
    doc.add_paragraph("CPS Poseidon "+titles[report_type], "Title")
    doc.add_paragraph("FuelCast 공개 실측자료 재생 분석  |  표시용 날짜 사용", "Subtitle")
    doc.add_paragraph("선택한 구간의 총연료 소비량과 운항 거리를 원본 질량유량·속력에서 집계하였다. 이 문서의 날짜는 조회를 위한 표시용 시간축이며 실제 운항일을 나타내지 않는다.")

    def table(headers, rows):
        t = doc.add_table(rows=1, cols=len(headers))
        t.style = "Table Grid"
        for cell, text in zip(t.rows[0].cells, headers):
            cell.text = text
        repeat = OxmlElement("w:tblHeader")
        t.rows[0]._tr.get_or_add_trPr().append(repeat)
        for values in rows:
            for cell, text in zip(t.add_row().cells, values):
                cell.text = str(text)
        return t

    def fmt(value, digits=3):
        return "미제공" if value is None else f"{value:,.{digits}f}"

    doc.add_paragraph("자료와 조회 조건", "Heading 1")
    table(["항목", "내용"], [
        ("대상 선박", "CPS Poseidon  |  공개본의 익명 선박명"),
        ("표시용 조회 기간", f"{result['start_time']} ~ {result['end_time']}"),
        ("표시용 기준일", result["display_origin_utc"] + " UTC"),
        ("시간 변환", "표시용 기준일 + 원본 source_index × 5분"),
        ("원본 계측", "총연료 질량유량 kg/s, 대지속력 m/s, 발전기 총출력 W"),
        ("집계 방법", "실제 표본 간격에 대한 사다리꼴 적분. 선택 경계는 인접한 유효 표본으로 보간."),
    ])
    doc.add_paragraph("선택 기간 집계", "Heading 1")
    table(["항목", "결과", "단위와 범위"], [
        ("총연료 소비량", fmt(result["total_fuel_mt"]), "t  |  유효 연료 구간의 합"),
        ("SOG 적분 거리", fmt(result["total_distance_nm"]), "nm  |  유효 속력 구간의 합"),
        ("평균 대지속력", fmt(result["average_sog_kn"]), "kn  |  속력 유효 시간 기준"),
        ("평균 발전기 총출력", fmt(result["average_power_kw"], 1), "kW  |  출력 유효 시간 기준"),
        ("연료 데이터 유효율", fmt(result["fuel_coverage_percent"], 2), "%  |  선택 기간 대비"),
        ("속력 데이터 유효율", fmt(result["distance_coverage_percent"], 2), "%  |  선택 기간 대비"),
    ])
    doc.add_paragraph("결측이 포함된 항목은 유효 구간의 부분합이다. CII는 CO₂와 거리가 모두 유효한 공통 구간을 사용한다. 실제 운항일 대신 표시용 날짜를 사용하며, 비교연도와 항로 가정을 별도로 적용한 참고 분석이다.")
    doc.add_paragraph("작업 식별자: "+str(job_id))
    doc.add_page_break()
    doc.add_paragraph("배출량과 탄소집약도", "Heading 1")
    table(["항목","결과","기준"],[
        ("DM 소비량",fmt(result["fuel_breakdown_mt"]["DM"]),"t · 분류 가능 구간"),
        ("RM 180 소비량",fmt(result["fuel_breakdown_mt"]["RM 180"]),"t · 분류 가능 구간"),
        ("RM 380 소비량",fmt(result["fuel_breakdown_mt"]["RM 380"]),"t · 분류 가능 구간"),
        ("CO₂ 배출량",fmt(result["co2_emissions_mt"]),"tCO₂ · 연료별 계수 적용"),
        ("기간 CII",fmt(result["attained_cii"],6),result["cii_unit"]),
        ("요구 CII",fmt(result["required_cii"],6),str(result["cii_reference_year"])+"년 비교 기준"),
        ("기간 참고등급",result["cii_rating"] or "미산출","보정 전 기간 비교"),
        ("CII 공통 CO₂",fmt(result["cii_co2_emissions_mt"]),"tCO₂ · 공통 유효 구간"),
        ("CII 공통 거리",fmt(result["cii_distance_nm"]),"nm · 공통 유효 구간"),
        ("CII 공통 유효율",fmt(result["cii_coverage_percent"],2),"% · 선택 기간 대비"),
        ("ETS 참고 배출권",fmt(result["eu_ets_allowance_eua"]),"EUA · 입력한 항로 가정 적용"),
        ("ETS 참고 비용",fmt(result["eu_ets_cost_eur"],2),"EUR · 단가 입력 시"),
        ("EEOI",fmt(result["eeoi"],6),result["eeoi_unit"]),
        ("EEXI 등록값",fmt(result["eexi_attained"]),"기술파일 출처의 값"),
        ("기술파일 요구 EEXI",fmt(result["eexi_required"]),"기술파일 출처의 값"),
    ])
    p=result["calculation_profile"]
    doc.add_paragraph(f"비교연도 {p['reference_year']} · GT {p['gt']:,.0f} · DM CF {p['cf_dm']} · RM 180 CF {p['cf_rm180']} · RM 380 CF {p['cf_rm380']}")
    doc.add_paragraph(p["fuel_mapping_basis"])
    doc.add_paragraph(p["ets_scope_basis"])
    doc.add_paragraph("설정 식별자: "+result["calculation_profile_id"])
    if result["eexi_source_ref"]:doc.add_paragraph("EEXI 기술파일 출처: "+result["eexi_source_ref"])
    if report_type=="EU MRV 항차 초안":
        doc.add_page_break()
        doc.add_paragraph("MRV 검토 항목", "Heading 1")
        table(["항목","내용"],[("출항항",result["voyage_details"]["departure_port"] or "미입력"),
            ("입항항",result["voyage_details"]["arrival_port"] or "미입력"),
            ("CO₂ t",fmt(result["co2_emissions_mt"])),("CH₄ t",fmt(result["ch4_emissions_mt"])),
            ("N₂O t",fmt(result["n2o_emissions_mt"])),("CO₂e t",fmt(result["co2e_emissions_mt"])),
            ("추가 자료 출처",result["voyage_details"]["source_ref"] or "미입력")])
        doc.add_paragraph("연간 제출서나 검증증서가 아닌 공개 운항기록 기반 검토 초안이다. 가스 질량·항차 정보의 미입력 항목은 실제 0과 구분한다.")
    if len(daily) <= 32:
        doc.add_page_break()
        doc.add_paragraph("일별 실적", "Heading 1")
        table(["표시용 날짜", "연료 t", "거리 nm", "연료 유효율 %", "속력 유효율 %"], [
            (r["display_date"], fmt(r["fuel_t"]), fmt(r["distance_nm"]), fmt(r["fuel_coverage_percent"], 1), fmt(r["distance_coverage_percent"], 1)) for r in daily])
    doc.add_paragraph("자료 출처와 검토", "Heading 1")
    doc.add_paragraph(SOURCE_URL)
    doc.add_paragraph("원본 파일 SHA256: " + result["source_sha256"])
    doc.add_paragraph("산정 근거: IMO MEPC.352(78), MEPC.353(78), MEPC.354(78), MEPC.364(79), MEPC.400(83). 적용 계수와 항로 가정은 위 설정에 기록하였다.")
    doc.add_paragraph("라이선스: CC BY-NC-ND 4.0. 원본 파일과 제공기관의 README를 함께 보관한다.")
    doc.add_paragraph("검토자 ____________________    검토일 ____________________")
    directory = Path(output_dir).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"FuelCast_ANALYSIS_DISPLAY_DATES_{uuid.uuid4().hex}.docx"
    # Build off-path, then publish without overwriting an existing report.
    fd, name = tempfile.mkstemp(prefix="fuelcast_report_", suffix=".docx", dir=directory)
    os.close(fd)
    temporary = Path(name)
    try:
        doc.save(temporary)
        try:
            os.link(temporary, target)
        except OSError as exc:
            if isinstance(exc, FileExistsError):
                raise
            with target.open("xb") as out:
                out.write(temporary.read_bytes())
                out.flush()
                os.fsync(out.fileno())
    finally:
        temporary.unlink(missing_ok=True)
    return str(target)


def _is_english_query(query):
    import re
    text = (query or "").strip()
    if not text or re.search(r"[가-힣ㄱ-ㅎㅏ-ㅣ]", text):
        return False
    return len(re.findall(r"[A-Za-z]{2,}", text)) >= 2


def briefing(result, query="", *, period_note=""):
    """도구 결과만으로 수치 브리핑을 만든다. LLM이 다시 계산하지 않는다."""
    import re
    en = _is_english_query(query)
    na = "Not provided" if en else "미제공"
    def f(v, n=3):
        return na if v is None else f"{v:,.{n}f}"

    head = (
        f"Query window: {result['start_time']} to {result['end_time']} (display calendar)"
        if en else
        f"조회 기간: {result['start_time']} ~ {result['end_time']} (표시용 날짜)"
    )
    if period_note:
        head = head + "\n" + period_note

    stats = result.get("stats") or {}
    latest = result.get("latest_telemetry") or {}
    asks_minmax = bool(re.search(r"최대|최소|범위|최고|최저|\b(?:max|maximum|min|minimum|range|peak)\b", query, re.I))
    asks_latest = bool(re.search(r"최신|현재|마지막|\b(?:latest|current|last\s+recorded)\b", query, re.I))
    asks_telemetry = bool(
        re.search(
            r"출력|회전수|RPM|속력|선속|풍속|파고|기온|온도|침로|위도|경도|선위|위치"
            r"|\b(?:sog|stw|speed|power|rpm|wind|wave|temp(?:erature)?|heading|course|latitude|longitude|position|telemetry)\b",
            query,
            re.I,
        )
    )
    asks_ets = bool(re.search(r"ETS|배출권|비용|\b(?:ets|allowance|eua|cost|carbon\s+price)\b", query, re.I))

    def _telemetry_block():
        if en:
            lines = [
                f"Average SOG: {f(result.get('average_sog_kn'))} kn, average total generator power: {f(result.get('average_power_kw'), 1)} kW, "
                f"average generator 1 RPM: {f((stats.get('generator1_rpm') or {}).get('mean'), 1)} rpm.",
                f"Average wind speed: {f((stats.get('wind_m_s') or {}).get('mean'))} m/s, "
                f"average wave height: {f((stats.get('wave_height_m') or {}).get('mean'))} m, "
                f"average air temperature: {f((stats.get('air_temperature_c') or {}).get('mean'), 1)} °C.",
            ]
            if asks_minmax:
                sog_s = stats.get("sog_kn") or {}
                pwr_s = stats.get("power_kw") or {}
                rpm_s = stats.get("generator1_rpm") or {}
                wnd_s = stats.get("wind_m_s") or {}
                wav_s = stats.get("wave_height_m") or {}
                lines.append(
                    f"Min / Max ranges — SOG: {f(sog_s.get('min'))}~{f(sog_s.get('max'))} kn, "
                    f"Power: {f(pwr_s.get('min'), 1)}~{f(pwr_s.get('max'), 1)} kW, "
                    f"Gen 1 RPM: {f(rpm_s.get('min'), 1)}~{f(rpm_s.get('max'), 1)} rpm, "
                    f"Wind: {f(wnd_s.get('min'))}~{f(wnd_s.get('max'))} m/s, "
                    f"Wave: {f(wav_s.get('min'))}~{f(wav_s.get('max'))} m."
                )
            if asks_latest and latest:
                lines.append(
                    f"Latest sample ({latest.get('timestamp_utc')}): SOG {f(latest.get('sog_kn'))} kn, "
                    f"Power {f(latest.get('power_kw'), 1)} kW, Fuel flow {f(latest.get('fuel_flow_t_h'), 4)} t/h, "
                    f"Gen 1 RPM {f(latest.get('generator1_rpm'), 1)} rpm, Wind {f(latest.get('wind_m_s'))} m/s, Wave {f(latest.get('wave_height_m'))} m."
                )
            return " ".join(lines)
        lines = [
            f"평균 속력 {f(result.get('average_sog_kn'))} kn, 평균 발전기 총출력 {f(result.get('average_power_kw'), 1)} kW, "
            f"발전기 1 평균 회전수 {f((stats.get('generator1_rpm') or {}).get('mean'), 1)} rpm입니다.",
            f"평균 풍속 {f((stats.get('wind_m_s') or {}).get('mean'))} m/s, "
            f"평균 파고 {f((stats.get('wave_height_m') or {}).get('mean'))} m, "
            f"평균 기온 {f((stats.get('air_temperature_c') or {}).get('mean'), 1)} °C입니다.",
        ]
        if asks_minmax:
            sog_s = stats.get("sog_kn") or {}
            pwr_s = stats.get("power_kw") or {}
            rpm_s = stats.get("generator1_rpm") or {}
            wnd_s = stats.get("wind_m_s") or {}
            wav_s = stats.get("wave_height_m") or {}
            lines.append(
                f"최소~최대 범위 — 속력 {f(sog_s.get('min'))}~{f(sog_s.get('max'))} kn, "
                f"출력 {f(pwr_s.get('min'), 1)}~{f(pwr_s.get('max'), 1)} kW, "
                f"발전기 1 회전수 {f(rpm_s.get('min'), 1)}~{f(rpm_s.get('max'), 1)} rpm, "
                f"풍속 {f(wnd_s.get('min'))}~{f(wnd_s.get('max'))} m/s, "
                f"파고 {f(wav_s.get('min'))}~{f(wav_s.get('max'))} m."
            )
        if asks_latest and latest:
            lines.append(
                f"최신 표본({latest.get('timestamp_utc')}): 속력 {f(latest.get('sog_kn'))} kn, "
                f"출력 {f(latest.get('power_kw'), 1)} kW, 연료 유량 {f(latest.get('fuel_flow_t_h'), 4)} t/h, "
                f"발전기 1 회전수 {f(latest.get('generator1_rpm'), 1)} rpm, 풍속 {f(latest.get('wind_m_s'))} m/s, 파고 {f(latest.get('wave_height_m'))} m."
            )
        return " ".join(lines)

    if re.search(r"EEXI", query, re.I):
        if en:
            body = (
                f"Registered technical file EEXI is {f(result['eexi_attained'])} vs. required EEXI {f(result['eexi_required'])}. Source: {result['eexi_source_ref']}"
                if result["eexi_attained"] is not None else
                "EEXI is not back-calculated from operational time-series data. Register the vessel technical file EEXI value and source in the Calculation Basis panel."
            )
        else:
            body = (
                f"기술파일 EEXI 등록값은 {f(result['eexi_attained'])}이고 요구값은 {f(result['eexi_required'])}입니다. 출처: {result['eexi_source_ref']}"
                if result["eexi_attained"] is not None else
                "EEXI는 이 운항기록에서 역산하지 않습니다. 계산 기준 패널에 선박 기술파일의 EEXI 값과 출처를 등록하면 조회·보고서에 연결됩니다."
            )
    elif re.search(r"EEOI", query, re.I):
        if en:
            body = (
                f"EEOI: {f(result['eeoi'], 6)} {result['eeoi_unit']}."
                if result["eeoi"] is not None else
                "Enter transport work, source reference, and unit for the selected period in the Calculation Basis panel to compute EEOI."
            )
        else:
            body = (
                f"EEOI: {f(result['eeoi'], 6)} {result['eeoi_unit']}."
                if result["eeoi"] is not None else
                "선택 기간의 수송작업량을 계산 기준 패널에 입력하면 EEOI를 계산합니다. 자료 출처와 단위도 함께 입력하세요."
            )
    else:
        rating = result.get("cii_rating") or ("Not calculated" if en else "미산출")
        ets_status = (result.get("ets") or {}).get("status")
        if en:
            core_summary = (
                f"Total fuel consumption is {f(result['total_fuel_mt'])} t, distance is {f(result['total_distance_nm'])} nm, "
                f"and fuel-based CO₂ emissions are {f(result['co2_emissions_mt'])} tCO₂.\n\n"
                f"Period attained CII is {f(result['attained_cii'], 6)} {result['cii_unit']} against the "
                f"{result['cii_reference_year']} required CII of {f(result['required_cii'], 6)} (provisional reference rating: {rating}; "
                f"common CO₂/distance coverage: {f(result['cii_coverage_percent'], 2)}%)."
            )
            ets_block = (
                f"ETS reference allowance is withheld because fuel-type carbon coverage is {f(result.get('carbon_coverage_percent'), 2)}% (< 100%). "
                f"Select a fully classified sub-period or inspect the partial CO₂ total ({f(result['co2_emissions_mt'])} tCO₂) below."
                if ets_status == "INCOMPLETE_CARBON_COVERAGE" else
                f"ETS reference allowance is {f(result['eu_ets_allowance_eua'])} EUA and reference cost is "
                f"{f(result['eu_ets_cost_eur'], 2)} EUR. {result['calculation_profile']['ets_scope_basis']}"
            )
        else:
            core_summary = (
                f"총연료 {f(result['total_fuel_mt'])} t, 운항 거리 {f(result['total_distance_nm'])} nm, "
                f"연료 기반 CO₂ {f(result['co2_emissions_mt'])} tCO₂입니다.\n\n"
                f"기간 CII는 {f(result['attained_cii'], 6)} {result['cii_unit']}이며, "
                f"{result['cii_reference_year']}년 요구 CII {f(result['required_cii'], 6)} 대비 참고등급은 {rating}입니다. "
                f"CO₂와 거리의 공통 유효율은 {f(result['cii_coverage_percent'], 2)}%입니다."
            )
            ets_block = (
                f"선택 기간 내 연료 미분류 구간이 포함되어(탄소 분류 유효율 {f(result.get('carbon_coverage_percent'), 2)}%) 전체 기간 ETS 참고량 산출을 보류했습니다. "
                f"분류 완료 구간으로 기간을 좁히거나 아래 표의 분류 가능 구간 CO₂({f(result['co2_emissions_mt'])} tCO₂)를 확인하세요."
                if ets_status == "INCOMPLETE_CARBON_COVERAGE" else
                f"ETS 참고량 {f(result['eu_ets_allowance_eua'])} EUA, 참고비용 {f(result['eu_ets_cost_eur'], 2)} EUR. "
                f"{result['calculation_profile']['ets_scope_basis']}"
            )
        if asks_telemetry:
            body = _telemetry_block() + "\n\n" + core_summary
            if asks_ets:
                body += "\n\n" + ets_block
        elif asks_ets:
            body = ets_block + "\n\n" + core_summary
        else:
            body = core_summary

    footer = (
        "All calculations were executed deterministically by the Python engine. Review fuel factor assumptions and data coverage in the table below."
        if en else
        "계산은 Python 도구가 수행했습니다. 연료 계수의 가정과 데이터 유효율은 아래 표에서 함께 확인하세요."
    )
    return head + "\n\n" + body + "\n\n" + footer

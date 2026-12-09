"""FuelCast용 분석 조건과 CII·배출량 계산. 값과 가정을 함께 반환한다."""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
from decimal import Decimal, localcontext

DEFAULT_PROFILE = {
    "version": "fuelcast-analysis/2.0", "reference_year": 2025, "gt": 70000.0,
    "cf_dm": 3.206, "cf_rm180": 3.114, "cf_rm380": 3.114,
    "fuel_mapping_basis": "분석 가정: DM=Diesel/Gas Oil, RM 180·380=HFO. RM 등급의 상세 규격은 공개되지 않음.",
    "ets_scope_fraction": 0.5, "ets_scope_basis": "분석 가정: EU 역외 연결 항차 50%. 실제 항로 판정 아님.",
    "eua_price_eur": None, "period_inputs": {},
    "eexi_attained": None, "eexi_required": None, "eexi_source_ref": "",
}
CII_Z = {2023: 5, 2024: 7, 2025: 9, 2026: 11, 2027: 13.625, 2028: 16.250, 2029: 18.875, 2030: 21.500}
SOURCES = {
    "CII_G1": "https://wwwcdn.imo.org/localresources/en/KnowledgeCentre/IndexofIMOResolutions/MEPCDocuments/MEPC.352(78).pdf",
    "CII_G2": "https://wwwcdn.imo.org/localresources/en/KnowledgeCentre/IndexofIMOResolutions/MEPCDocuments/MEPC.353(78).pdf",
    "CII_G3": "https://wwwcdn.imo.org/localresources/en/KnowledgeCentre/IndexofIMOResolutions/MEPCDocuments/MEPC.400(83).pdf",
    "CII_G4": "https://wwwcdn.imo.org/localresources/en/KnowledgeCentre/IndexofIMOResolutions/MEPCDocuments/MEPC.354(78).pdf",
    "CF": "https://wwwcdn.imo.org/localresources/en/KnowledgeCentre/IndexofIMOResolutions/MEPCDocuments/MEPC.364(79).pdf",
    "ETS": "https://climate.ec.europa.eu/areas-action/transport-decarbonisation/reducing-emissions-shipping-sector/faq-maritime-transport-eu-emissions-trading-system-ets_en",
}


def _number(value, name, low=0, high=1e12, optional=False):
    if optional and value in (None, ""):
        return None
    if isinstance(value, bool):
        raise ValueError(f"{name}: 수치가 필요합니다.")
    try:
        value = float(value)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{name}: 수치가 필요합니다.") from exc
    if not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"{name}: {low} ~ {high} 범위의 유한한 수치가 필요합니다.")
    return value


def normalize_profile(profile=None):
    if profile is not None and not isinstance(profile, dict):
        raise ValueError("분석 설정 형식 오류")
    p = copy.deepcopy(DEFAULT_PROFILE)
    p.update(copy.deepcopy(profile or {}))
    if set(p) != set(DEFAULT_PROFILE):
        raise ValueError("지원하지 않는 분석 설정 필드가 있습니다.")
    if p["version"] != DEFAULT_PROFILE["version"]:
        raise ValueError("지원하지 않는 분석 설정 버전입니다.")
    year = _number(p["reference_year"], "비교연도", 2023, 2030)
    if year != int(year):
        raise ValueError("비교연도는 정수여야 합니다.")
    p["reference_year"] = int(year)
    p["gt"] = _number(p["gt"], "GT", 1, 1e7)
    for key in ("cf_dm", "cf_rm180", "cf_rm380"):
        p[key] = _number(p[key], key, .001, 10)
    p["ets_scope_fraction"] = _number(p["ets_scope_fraction"], "ETS 범위", 0, 1)
    if p["ets_scope_fraction"] not in (0, .5, 1):
        raise ValueError("ETS 범위는 0%, 50%, 100% 중 선택합니다.")
    for key in ("eua_price_eur", "eexi_attained", "eexi_required"):
        p[key] = _number(p[key], key, 0, 1e9, optional=True)
    for key in ("fuel_mapping_basis", "ets_scope_basis", "eexi_source_ref"):
        if not isinstance(p[key], str) or len(p[key]) > 2000:
            raise ValueError("설정 근거는 2,000자 이하의 문자열이어야 합니다.")
    if not p["fuel_mapping_basis"].strip() or not p["ets_scope_basis"].strip():
        raise ValueError("연료 계수와 ETS 항로 가정의 근거를 입력하세요.")
    if any(p[k] is not None for k in ("eexi_attained", "eexi_required")) and not p["eexi_source_ref"].strip():
        raise ValueError("EEXI 값을 등록할 때 기술파일 출처를 입력하세요.")
    if not isinstance(p["period_inputs"], dict) or len(p["period_inputs"]) > 1000:
        raise ValueError("기간별 추가 입력 형식 또는 개수를 확인하세요.")
    for key, entry in p["period_inputs"].items():
        if not isinstance(key, str) or not isinstance(entry, dict) or set(entry) - {"transport_work", "transport_unit", "ch4_mt", "n2o_mt", "departure_port", "arrival_port", "source_ref"}:
            raise ValueError("기간별 추가 입력 필드 오류")
        for field in ("transport_work", "ch4_mt", "n2o_mt"):
            if field in entry:
                entry[field] = _number(entry[field], field, 0, 1e12, optional=True)
        if entry.get("transport_unit", "passenger·nm") not in ("passenger·nm", "t·nm"):
            raise ValueError("EEOI 수송작업량 단위를 확인하세요.")
        for field in ("departure_port", "arrival_port", "source_ref"):
            if field in entry and (not isinstance(entry[field], str) or len(entry[field]) > 1000):
                raise ValueError("추가 입력의 출처·항만 문자열 형식 오류")
        if any(entry.get(k) is not None for k in ("transport_work", "ch4_mt", "n2o_mt")) and not entry.get("source_ref", "").strip():
            raise ValueError("수송작업량·가스 질량을 입력할 때 자료 출처도 입력하세요.")
    return p


def profile_id(profile):
    return hashlib.sha256(json.dumps(normalize_profile(profile), sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def settings_path(db):
    return Path(db).with_suffix(".analysis.json")


def load_profile(db):
    path = settings_path(db)
    return normalize_profile(json.loads(path.read_text(encoding="utf-8"))) if path.exists() else normalize_profile()


def save_profile(db, profile):
    p = normalize_profile(profile)
    path = settings_path(db)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(p, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush(); os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
    return p


def period_key(start, end):
    return start + "|" + end


def reference_cii(co2_mt, distance_nm, profile):
    p = normalize_profile(profile)
    with localcontext() as ctx:
        ctx.prec = 34
        gt = Decimal(str(p["gt"]))
        reference = Decimal("930") * gt ** Decimal("-0.383")
        required = reference * (1 - Decimal(str(CII_Z[p["reference_year"]])) / 100)
        attained = None if co2_mt is None or distance_nm is None or distance_nm <= 0 else Decimal(str(co2_mt)) * 1000000 / (gt * Decimal(str(distance_nm)))
        vectors = [Decimal(v) for v in ("0.87", "0.95", "1.06", "1.16")]
        boundaries = [required * x for x in vectors]
        grade = None if attained is None else next((g for g, edge in zip("ABCD", boundaries) if attained <= edge), "E")
        return {"attained_cii": None if attained is None else float(attained),
                "reference_cii": float(reference), "required_cii": float(required),
                "cii_rating": grade, "cii_rating_status": "PERIOD_REFERENCE_COMPARISON",
                "cii_unit": "gCO₂/(GT·nm)", "cii_capacity": p["gt"], "cii_capacity_basis": "GT",
                "cii_reference_year": p["reference_year"], "cii_reduction_percent": CII_Z[p["reference_year"]],
                "cii_boundaries": [float(x) for x in boundaries], "is_verified_annual_cii": False,
                "cii_exact": {"attained_cii": None if attained is None else str(attained), "required_cii": str(required)}}


def complete_metrics(result, co2_total, co2_common, distance_common, common_hours, carbon_hours, fuel_breakdown, profile):
    p = normalize_profile(profile)
    seconds = result["requested_hours"] * 3600
    result.update(reference_cii(co2_common, distance_common, p))
    result.update(co2_emissions_mt=co2_total, cii_co2_emissions_mt=co2_common,
                  cii_distance_nm=distance_common, cii_common_hours=common_hours,
                  cii_coverage_percent=common_hours / result["requested_hours"] * 100,
                  carbon_coverage_percent=carbon_hours / result["requested_hours"] * 100,
                  fuel_breakdown_mt=fuel_breakdown, calculation_profile=p, calculation_profile_id=profile_id(p),
                  coefficient_version="MEPC.364(79)-CF;RM-as-HFO-analysis-assumption-v2",
                  analysis_scope="PERIOD_REFERENCE", analysis_ready=co2_common is not None and distance_common is not None and distance_common > 0,
                  regulatory_sources=SOURCES, regulatory_eligible=False)
    extra = p["period_inputs"].get(period_key(result["start_time"], result["end_time"]), {})
    ch4, n2o = extra.get("ch4_mt"), extra.get("n2o_mt")
    # 선언한 가스 질량은 전체 선택 기간에 해당하므로 CO2도 전체 기간일 때만 결합한다.
    carbon_complete = co2_total is not None and abs(carbon_hours - result["requested_hours"]) < 1e-8
    gases_complete = carbon_complete and ch4 is not None and n2o is not None
    co2e = co2_total + ch4 * 28 + n2o * 265 if gases_complete else None
    year = p["reference_year"]
    phase = 0.0 if year < 2024 else .4 if year == 2024 else .7 if year == 2025 else 1.0
    ets_mass = (co2_total if carbon_complete else None) if year < 2026 else co2e
    if p["ets_scope_fraction"] == 0 or phase == 0:
        eua = 0.0
        ets_status = "REFERENCE_ESTIMATE"
    elif not carbon_complete:
        eua = None
        ets_status = "INCOMPLETE_CARBON_COVERAGE"
    elif ets_mass is None:
        eua = None
        ets_status = "ADDITIONAL_GAS_INPUT_REQUIRED"
    else:
        eua = ets_mass * p["ets_scope_fraction"] * phase
        ets_status = "REFERENCE_ESTIMATE"
    result.update(ch4_emissions_mt=ch4, n2o_emissions_mt=n2o, co2e_emissions_mt=co2e,
                  eu_ets_allowance_eua=eua, eu_ets_cost_eur=None if eua is None or p["eua_price_eur"] is None else eua * p["eua_price_eur"],
                  ets={"status": ets_status,
                       "reference_year": year, "surrender_year": year + 1, "phase_in_fraction": phase,
                       "scope_fraction": p["ets_scope_fraction"], "scope_basis": p["ets_scope_basis"],
                       "co2_emissions_mt": co2_total, "ch4_emissions_mt": ch4, "n2o_emissions_mt": n2o,
                       "co2e_emissions_mt": co2e, "ghg_complete": gases_complete, "is_official_submission": False})
    work = extra.get("transport_work")
    result["eeoi"] = None if not work or not carbon_complete or co2_total is None else co2_total * 1e6 / work
    result["eeoi_unit"] = "gCO₂/(" + extra.get("transport_unit", "passenger·nm") + ")"
    result["eeoi_status"] = "CALCULATED_FROM_DECLARED_TRANSPORT_WORK" if result["eeoi"] is not None else "PERIOD_TRANSPORT_WORK_REQUIRED"
    result["eexi_attained"] = p["eexi_attained"]
    result["eexi_required"] = p["eexi_required"]
    result["eexi_source_ref"] = p["eexi_source_ref"]
    result["eexi_status"] = "TECHNICAL_FILE_VALUE" if p["eexi_attained"] is not None else "TECHNICAL_FILE_REQUIRED"
    result["voyage_details"] = {k: extra.get(k, "") for k in ("departure_port", "arrival_port", "source_ref")}
    result["explanation_context"] = {
        "assessment": "공개 실측자료의 기간 참고 비교",
        "cii_grade": result["cii_rating"],
        "cii_vs_required": "높음" if result["attained_cii"] is not None and result["attained_cii"] > result["required_cii"] else "낮거나 같음" if result["attained_cii"] is not None else "거리 부족",
        "coverage": "전체" if abs(common_hours-result["requested_hours"]) < 1e-8 else "유효 구간 부분집계",
        "fuel_factors": p["fuel_mapping_basis"], "ets_scope": p["ets_scope_basis"],
        "calendar": "표시용 날짜이며 실제 운항일 아님", "official_grade": False,
    }
    return result

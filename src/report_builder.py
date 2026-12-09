"""MaritimeOps 정오보고서와 MRV 항차 검토 초안 생성기.

설치: python -m pip install python-docx
배치: 프로젝트의 src/report_builder.py. 네트워크·LLM·DB 접근은 하지 않는다.
WordReportBuilder(output_dir=...).build_noon_report(data, filename) 및
build_mrv_voyage_report(data, filename)은 저장한 DOCX의 절대 경로를 반환한다.

입력은 app.py가 결합한 계산 엔진 반환값 + vessel/voyage 메타데이터다.
ship_id, start_time, end_time이 필요하다. naive ISO 시각은 기존 도구 계약에
따라 UTC로 해석한다. 다른 시간대는 UTC로 변환한다. 임의의 정오를 만들지 않는다.
exact_values가 있으면 float 출력과 일치하는지 확인하고 정확한 문자열을 쓴다.
None은 미제공, 0은 실제 전달된 0으로 구분한다. 계산·계수·등급은 만들지 않는다.

MRV는 항차 전체 구간, 실측 선언, 완전성, ets의 CO2/CH4/N2O/CO2e 및
ghg_complete=True를 요구한다. 이 파일은 입력 선언을 확인하며 독립 검증기관의
검증을 수행하지 않는다. 생성 문서는 연간 MRV 제출 서식이나 적합성 증서가 아니다.
입력 부족·실패·부분 집계·수치 충돌·경로 이탈·동일 파일명은 예외로 보류한다.
출력 파일은 임시 파일로 작성 후 hard link로 원자적으로 공개하며 덮어쓰지 않는다.
반환 경로의 DOCX 바이트 해시는 호출자가 최종 저장 후 계산한다.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import tempfile
import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path, PureWindowsPath

from docx import Document
from docx.enum.table import WD_ALIGN_VERTICAL, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor

CONTRACT_VERSION = "maritime-report/2.0"
UTC = timezone.utc
MISSING = "미제공"
FONT = "Malgun Gothic"
NUMERIC_FIELDS = (
    "total_distance_nm", "total_vlsfo_mt", "total_lsmgo_mt", "total_lng_mt",
    "total_fuel_mt", "co2_emissions_mt", "cii_co2_emissions_mt", "attained_cii",
    "required_cii", "reference_cii", "eu_ets_allowance_eua", "ch4_emissions_mt",
    "n2o_emissions_mt", "co2e_emissions_mt", "cii_capacity", "cii_reduction_percent",
)


class ReportValidationError(ValueError):
    """보고서 입력 또는 저장 조건을 만족하지 못했을 때의 사용자 표시용 오류."""


def _text(value, limit=4096):
    if value is None or value == "":
        return MISSING
    if isinstance(value, (dict, list, tuple)):
        raise ReportValidationError("문자 필드에 객체나 목록을 넣을 수 없습니다.")
    value = str(value)
    if len(value) > limit or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]", value):
        raise ReportValidationError("입력 문자열의 길이 또는 문서에 허용되지 않는 문자를 확인해 주세요.")
    return value


def _decimal(value, label):
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise ReportValidationError(f"{label}: 유효한 수치를 입력해 주세요.")
    if len(str(value)) > 160:
        raise ReportValidationError(f"{label}: 수치 문자열이 너무 깁니다.")
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ReportValidationError(f"{label}: 숫자 형식을 확인해 주세요.") from exc
    if not number.is_finite() or number < 0 or (number and abs(number.adjusted()) > 100):
        raise ReportValidationError(f"{label}: 음수·비유한 수치·과도한 자릿수는 사용할 수 없습니다.")
    return number


def _number(data, key, exact=None):
    """정확 문자열을 우선하고 충돌한 공개 값은 숨기지 않는다."""
    exact = exact if exact is not None else data.get("exact_values", {})
    raw, precise = data.get(key), exact.get(key)
    if raw is None and precise is None:
        return MISSING
    if raw is None and key in data and precise is not None:
        raise ReportValidationError(f"{key}: 누락 표시와 정확 수치가 충돌합니다.")
    parsed = _decimal(raw, key) if raw is not None else None
    if precise is not None:
        target = _decimal(precise, key + " exact")
        # 엔진은 Decimal을 float로 공개한다. 그 변환에 의한 반올림만 허용한다.
        if parsed is not None:
            same = parsed == target
            if isinstance(raw, float):
                same = math.isfinite(raw) and float(target) == raw
            if not same:
                raise ReportValidationError(f"{key}: 반환값과 exact_values가 일치하지 않습니다.")
        return format(target, "f")
    return format(parsed, "f")


def _utc(value, label):
    try:
        stamp = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        return stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ReportValidationError(f"{label}: ISO 형식의 유효한 시각이 필요합니다.") from exc


def _stamp(value):
    return value.astimezone(UTC).isoformat(sep=" ", timespec="microseconds" if value.microsecond else "seconds")


def _json_default(value):
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("nonfinite Decimal")
        return str(value)
    if isinstance(value, datetime):
        return _stamp(_utc(value, "시각"))
    raise TypeError(type(value).__name__)


def _snapshot(data):
    if not isinstance(data, Mapping):
        raise ReportValidationError("보고서 입력은 dict 형식이어야 합니다.")
    try:
        raw = json.dumps(dict(data), ensure_ascii=False, sort_keys=True, allow_nan=False,
                         separators=(",", ":"), default=_json_default)
        if len(raw.encode("utf-8")) > 1_000_000:
            raise ValueError("payload too large")
        copied = json.loads(raw)
    except (ValueError, TypeError, RecursionError, UnicodeError) as exc:
        raise ReportValidationError("보고서 입력은 1 MB 이하의 유한한 JSON 자료여야 합니다.") from exc
    return copied, hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _mapping(data, key):
    value = data.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ReportValidationError(f"{key}는 dict여야 합니다.")
    return value


def _set_font(run, size=None):
    run.font.name = FONT
    run.font.color.rgb = RGBColor(0, 0, 0)
    fonts = run._element.get_or_add_rPr().get_or_add_rFonts()
    for name in ("ascii", "hAnsi", "eastAsia", "cs"):
        fonts.set(qn("w:" + name), FONT)
    if size:
        run.font.size = Pt(size)


class WordReportBuilder:
    handles_draft_metadata = True
    report_contract_version = CONTRACT_VERSION

    def __init__(self, output_dir: str = "data/reports"):
        self.output_dir = Path(output_dir).expanduser().resolve()
        self.output_dir.mkdir(parents=True, exist_ok=True)
        if not self.output_dir.is_dir():
            raise ReportValidationError("보고서 출력 폴더를 사용할 수 없습니다.")

    def build_noon_report(self, data: dict, output_filename: str | None = None) -> str:
        return self._build(data, output_filename, mrv=False)

    def build_mrv_voyage_report(self, data: dict, output_filename: str | None = None) -> str:
        return self._build(data, output_filename, mrv=True)

    def _validate(self, data, mrv):
        ship_id = _text(data.get("ship_id"), 160)
        if ship_id == MISSING or not ship_id.strip():
            raise ReportValidationError("보고서에 선박 식별자가 필요합니다.")
        start, end = _utc(data.get("start_time"), "집계 시작"), _utc(data.get("end_time"), "집계 종료")
        if start >= end:
            raise ReportValidationError("집계 종료는 시작보다 뒤여야 합니다.")
        if data.get("report_status", "DRAFT") != "DRAFT":
            raise ReportValidationError("이 생성기는 DRAFT 검토 초안만 만듭니다.")
        state = data.get("status")
        if state is not None and state != "SUCCESS":
            raise ReportValidationError("실패·부분 집계는 보고서로 생성하지 않습니다. 원본 품질을 먼저 확인해 주세요.")
        quality = _mapping(data, "data_quality")
        ui_quality = _mapping(data, "ui_source_quality")
        if any(data.get(key) for key in ("is_telemetry_gap_detected", "gap_detected")):
            raise ReportValidationError("결측 구간이 있어 보고서 생성을 보류합니다.")
        if ("complete" in quality and quality["complete"] is not True) or (
                "complete" in ui_quality and ui_quality["complete"] is not True):
            raise ReportValidationError("기간 완전성 검사 결과가 정상이 아닙니다.")
        if data.get("schema_version") == "maritime-tool/2.0" and (
                state != "SUCCESS" or quality.get("complete") is not True):
            raise ReportValidationError("도구 2.0 결과의 성공 상태와 기간 완전성이 필요합니다.")
        if data.get("is_simulated") is not None and type(data["is_simulated"]) is not bool:
            raise ReportValidationError("is_simulated는 bool 또는 미확인(None)이어야 합니다.")
        for key in ("vessel", "voyage", "exact_values", "ets", "units", "method", "data_provenance", "fuel_factors"):
            _mapping(data, key)
        vessel, voyage = _mapping(data, "vessel"), _mapping(data, "voyage")
        for source in (vessel, voyage):
            if source.get("ship_id") not in (None, ship_id):
                raise ReportValidationError("선박 제원 또는 항차의 ship_id가 요청과 다릅니다.")
            if source.get("is_simulated") == 1 and data.get("is_simulated") is not True:
                raise ReportValidationError("선박 또는 항차의 시험 자료 표기가 결과와 충돌합니다.")
        provenance = _mapping(data, "data_provenance")
        if provenance.get("simulated_samples", 0) and data.get("is_simulated") is not True:
            raise ReportValidationError("시험 표본이 포함된 결과를 실측으로 표시할 수 없습니다.")
        if quality.get("complete") is True:
            for key, expected in (("uncovered_hours", Decimal(0)), ("coverage_fraction", Decimal(1))):
                if quality.get(key) is not None and _decimal(quality[key], key) != expected:
                    raise ReportValidationError("기간 완전성과 집계 범위 값이 충돌합니다.")
        for key in NUMERIC_FIELDS:
            _number(data, key)
        units = _mapping(data, "units")
        for key, expected in (("fuel", "t"), ("total_distance_nm", "nm"), ("co2_emissions_mt", "tCO2"), ("eu_ets_allowance_eua", "EUA")):
            if units.get(key) is not None and units[key] != expected:
                raise ReportValidationError(f"{key}: 단위가 도구 계약({expected})과 다릅니다.")
        if data.get("cii_rating") not in (None, "A", "B", "C", "D", "E"):
            raise ReportValidationError("CII 반환 등급은 A~E 또는 미제공이어야 합니다.")
        if data.get("data_as_of_utc") is not None and _utc(data["data_as_of_utc"], "데이터 기준 시각") != end:
            raise ReportValidationError("데이터 기준 시각이 집계 종료와 다릅니다.")
        warnings = self._warnings(data)
        if not quality or quality.get("complete") is not True:
            warnings.append("기간 완전성 메타데이터가 미제공입니다. 실제 운항 기록과 대조해야 합니다.")
        if data.get("is_simulated"):
            warnings.insert(0, "SIMULATION 시뮬레이션 시험 자료이며 실제 운항 실적이 아닙니다.")
        elif data.get("is_simulated") is None:
            warnings.insert(0, "데이터 출처와 실측 여부가 미확인입니다.")
        if not data.get("fuel_factors_confirmed"):
            warnings.append("연료 분류와 CF의 승인 여부가 확인되지 않았습니다. 배출량은 검토용입니다.")
        if not mrv and (end - start).total_seconds() != 86400:
            warnings.append("집계 구간이 24시간이 아닙니다. 현지 정오와 당직 보고 구간을 확인해 주세요.")
        if mrv:
            self._validate_mrv(data, ship_id, start, end)
        generated = datetime.now(UTC)
        if data.get("generated_at_utc") is not None:
            _utc(data["generated_at_utc"], "UI 요청 시각")
        return start, end, generated, list(dict.fromkeys(warnings))

    @staticmethod
    def _warnings(data):
        warnings = []
        for source in (data, _mapping(data, "ets")):
            for key in (("warnings", "ui_warnings") if source is data else ("warnings",)):
                value = source.get(key, [])
                if not isinstance(value, list) or len(value) > 200:
                    raise ReportValidationError("주의사항은 200개 이하의 목록이어야 합니다.")
                warnings.extend(_text(item) for item in value)
        return warnings

    @staticmethod
    def _validate_mrv(data, ship_id, start, end):
        voyage, ets = _mapping(data, "voyage"), _mapping(data, "ets")
        if not data.get("voyage_id") or voyage.get("voyage_id") != data["voyage_id"]:
            raise ReportValidationError("MRV 초안에는 일치하는 항차 ID와 항차 기록이 필요합니다.")
        if voyage.get("ship_id") != ship_id:
            raise ReportValidationError("MRV 항차의 선박 식별자가 일치하지 않습니다.")
        if (_utc(voyage.get("departure_time"), "출항 시각") != start or
                _utc(voyage.get("arrival_time"), "입항 시각") != end):
            raise ReportValidationError("MRV 초안은 출항부터 입항까지 전체 기간이어야 합니다.")
        if data.get("is_simulated") is not False:
            raise ReportValidationError("MRV 초안에는 실측으로 선언된 자료가 필요합니다. 시험·출처 미확인 자료는 보류합니다.")
        quality = _mapping(data, "data_quality")
        if quality.get("complete") is not True:
            raise ReportValidationError("MRV 초안에는 기간 완전성 메타데이터가 필요합니다.")
        if ets.get("status") != "ESTIMATE" or ets.get("ghg_complete") is not True:
            raise ReportValidationError("MRV 가스별 자료가 연결되지 않았습니다. CO2·CH4·N2O 누락을 0으로 채우지 않습니다.")
        exact = _mapping(ets, "gas_mass_exact")
        for key in ("co2_emissions_mt", "ch4_emissions_mt", "n2o_emissions_mt"):
            if _number(ets, key, exact) == MISSING:
                raise ReportValidationError(f"MRV 가스별 자료 {key}가 없습니다.")
        if _number(ets, "co2e_emissions_mt", {"co2e_emissions_mt": ets.get("co2e_emissions_mt_exact")}) == MISSING:
            raise ReportValidationError("MRV 자료의 CO2e 결과가 없습니다. 보고서에서 GWP를 추정하지 않습니다.")
        if type(ets.get("emissions_year")) is not int or ets["emissions_year"] != start.year or (end - timedelta(microseconds=1)).year != start.year:
            raise ReportValidationError("MRV 자료의 배출연도와 기간을 확인해 주세요. 연도별 자료가 필요합니다.")
        if not ets.get("policy_version") or not ets.get("gwp_version"):
            raise ReportValidationError("MRV 자료의 정책 버전과 GWP 버전이 필요합니다.")
        if ets.get("scope_fraction") is None or _decimal(ets["scope_fraction"], "ETS 범위") not in (Decimal(0), Decimal("0.5"), Decimal(1)):
            raise ReportValidationError("연결된 ETS 범위는 검토된 0, 0.5, 1 중 하나여야 합니다.")
        _number(ets, "allowance_eua", {"allowance_eua": ets.get("allowance_eua_exact")})

    def _build(self, incoming, filename, *, mrv):
        data, fingerprint = _snapshot(incoming)
        start, end, generated, warnings = self._validate(data, mrv)
        document_id = _text(data.get("job_id") or uuid.uuid4().hex, 160)
        prefix = "MRV" if mrv else "Noon"
        if data.get("is_simulated"):
            prefix += "_SIMULATION"
        if filename is None:
            filename = f"{prefix}_DRAFT_{generated.strftime('%Y%m%dT%H%M%S')}_{uuid.uuid4().hex[:12]}.docx"
        target = self._target(filename)
        doc = self._document(mrv, data.get("is_simulated"))
        doc.add_heading("MRV 항차 검토 초안" if mrv else "정오 운항보고서 검토 초안", 0)
        doc.add_paragraph("DRAFT 검토용 초안", style="Subtitle")
        doc.add_paragraph("선택한 선박과 UTC 기간의 도구 반환값을 검토하기 위한 문서이다. "
                          "공식 제출 서식이나 적합성 증서를 대신하지 않으며 수치·원본·적용 범위 확인이 필요하다.")
        if data.get("is_simulated"):
            doc.add_paragraph("SIMULATION 시뮬레이션 시험 문서이며 실제 운항 실적이 아니다.")
        elif data.get("is_simulated") is None:
            doc.add_paragraph("데이터 출처와 실측 여부 미확인")
        vessel = _mapping(data, "vessel")
        hours = Decimal(str((end - start).total_seconds())) / Decimal(3600)
        doc.add_heading("1 선박과 보고 구간", 1)
        self._table(doc, ["항목", "기록"], [
            ("선박명", vessel.get("ship_name") or data.get("ship_name")),
            ("선박 식별자", data["ship_id"]), ("IMO 번호", vessel.get("imo_number") or data.get("imo_number")),
            ("선종", vessel.get("ship_type") or data.get("ship_type")),
            ("집계 시작 UTC", _stamp(start)), ("집계 종료 UTC", _stamp(end)),
            ("집계 기간 시간", format(hours, "f")), ("생성 시각 UTC", _stamp(generated)),
            ("문서 작업 ID", document_id),
        ], [2.0, 4.7])
        if mrv:
            self._voyage(doc, data)
        doc.add_heading("2 운항 집계", 1)
        metrics = [
            ("항해거리 SOG 적분 추정", "total_distance_nm", "nm"),
            ("VLSFO 소비량", "total_vlsfo_mt", "t"),
            ("LSMGO 소비량", "total_lsmgo_mt", "t"),
            ("LNG 소비량", "total_lng_mt", "t"),
            ("활성 연료 소비량 합계", "total_fuel_mt", "t"),
        ]
        self._table(doc, ["항목", "도구 반환값", "단위"],
                    [(label, _number(data, key), unit) for label, key, unit in metrics], [3.0, 2.6, 1.1])
        if mrv:
            self._mrv_metrics(doc, data)
        else:
            self._noon_metrics(doc, data)
        self._quality(doc, data, warnings)
        self._audit(doc, data, fingerprint, document_id)
        return self._save(doc, target)

    def _noon_metrics(self, doc, data):
        doc.add_heading("3 배출량과 CII 참고값", 1)
        unit = data.get("cii_unit") or _mapping(data, "units").get("attained_cii") or "단위 미제공"
        self._table(doc, ["항목", "도구 반환값", "단위"], [
            ("연료 CF 기반 CO2", _number(data, "co2_emissions_mt"), "tCO2"),
            ("기간 달성 CII", _number(data, "attained_cii"), unit),
            ("요구 CII 비교값", _number(data, "required_cii"), unit),
            ("참고 등급 도구 반환", data.get("cii_rating"), "보정 전 참고값"),
            ("비교 연도", data.get("cii_reporting_year"), "연도"),
            ("감축 비율 도구 반환", _number(data, "cii_reduction_percent"), "%"),
        ], [2.7, 2.2, 1.8])
        doc.add_paragraph("CII는 선택 기간의 보정 전 참고 비교이다. 연간 실적·보정·적용 제외조건과 검증 절차를 "
                          "확인한 공식 연간 등급으로 해석하지 않는다. 단위의 DWT 또는 GT 기준은 도구 메타데이터를 따른다.")
        ets = _mapping(data, "ets")
        doc.add_paragraph("ETS 참고 배출권은 " + _number(data, "eu_ets_allowance_eua") + " EUA이다. "
                          "계산 상태는 " + _text(ets.get("status")) + "이며, 미제공은 0을 뜻하지 않는다.")

    def _mrv_metrics(self, doc, data):
        doc.add_heading("3 MRV 가스별 반환값", 1)
        ets = _mapping(data, "ets")
        exact = _mapping(ets, "gas_mass_exact")
        rows = [(label, _number(ets, key, exact), unit) for label, key, unit in (
            ("MRV CO2 질량", "co2_emissions_mt", "tCO2"),
            ("MRV CH4 질량", "ch4_emissions_mt", "tCH4"),
            ("MRV N2O 질량", "n2o_emissions_mt", "tN2O"))]
        rows.append(("MRV CO2 환산량", _number(ets, "co2e_emissions_mt", {"co2e_emissions_mt": ets.get("co2e_emissions_mt_exact")}), "tCO2e"))
        cf_key = "cii_co2_emissions_mt" if "cii_co2_emissions_mt" in data else "co2_emissions_mt"
        # UI가 top-level CO2를 MRV 질량으로 바꾼 경우 CF 원본에는 top-level exact를 쓰지 않는다.
        cf_value = (_number(data, cf_key, {cf_key: data.get("cii_co2_emissions_mt_exact")})
                    if cf_key == "cii_co2_emissions_mt" else _number(data, cf_key))
        rows.append(("CII용 연료 CF 기반 CO2 별도", cf_value, "tCO2"))
        self._table(doc, ["산정 자료", "도구 반환값", "단위"], rows, [3.0, 2.6, 1.1])
        doc.add_paragraph("MRV 가스별 질량은 연결된 ets 자료에서 옮긴다. CII용 연료 CF 계산값으로 대체하거나 "
                          "LNG 소비량에서 CH4 슬립을 추정하지 않는다. CO2e와 EUA도 도구 반환값을 기록한다.")
        self._table(doc, ["ETS 검토 항목", "연결된 자료"], [
            ("참고 EUA", _number(ets, "allowance_eua", {"allowance_eua": ets.get("allowance_eua_exact")})),
            ("배출연도", ets.get("emissions_year")), ("배출권 제출연도 도구 반환", ets.get("surrender_year")),
            ("지리적 적용 비율", _number(ets, "scope_fraction", {})),
            ("단계 적용 비율", _number(ets, "phase_in_fraction", {})),
            ("정책 버전", ets.get("policy_version")), ("GWP 버전", ets.get("gwp_version")),
            ("연결 MRV 구간 ID", ets.get("period_id")),
            ("가스 질량 자료 참조", ets.get("measurement_source_ref")),
            ("항로 범위 자료 참조", ets.get("scope_source_ref")),
        ], [2.6, 4.1])
        doc.add_paragraph("이 문서는 항차 자료 검토용이다. MRV 적용 여부·모니터링 계획·회사 및 검증기관 절차와 "
                          "연간 자료 취합을 별도로 확인해야 한다. 서명만으로 제출 승인이나 법적 효력이 생기지 않는다.")

    def _voyage(self, doc, data):
        voyage = _mapping(data, "voyage")
        self._table(doc, ["항차 항목", "기록"], [
            ("항차 ID", data.get("voyage_id")), ("출항 항구", voyage.get("departure_port")),
            ("입항 항구", voyage.get("arrival_port")),
            ("선사 또는 회사", data.get("company_name")),
            ("화물 또는 여객 자료", data.get("transport_work_source_ref")),
            ("모니터링 계획 참조", data.get("monitoring_plan_ref")),
        ], [2.6, 4.1])

    def _quality(self, doc, data, warnings):
        doc.add_heading("4 품질과 검토 사항", 1)
        quality, provenance = _mapping(data, "data_quality"), _mapping(data, "data_provenance")
        sources = provenance.get("data_sources", quality.get("data_sources"))
        if sources is not None and not isinstance(sources, list):
            raise ReportValidationError("data_sources는 목록이어야 합니다.")
        self._table(doc, ["확인 항목", "반환된 상태"], [
            ("계산 상태", data.get("status")),
            ("기간 완전성", "검사 통과" if quality.get("complete") is True else "미확인"),
            ("요청 시간", quality.get("requested_hours")), ("유효 집계 시간", quality.get("covered_hours")),
            ("제외 또는 누락 시간", quality.get("uncovered_hours")),
            ("표본 수", quality.get("sample_count")),
            ("계측 출처", ", ".join(_text(s) for s in sources) if sources else None),
            ("실측 선언", "시험 자료" if data.get("is_simulated") else "실측으로 선언됨" if data.get("is_simulated") is False else "미확인"),
            ("연료 CF 승인 여부", "확인됨" if data.get("fuel_factors_confirmed") is True else "미확인"),
        ], [2.6, 4.1])
        for warning in warnings:
            doc.add_paragraph(warning, style="List Bullet")
        doc.add_paragraph("검토자와 서명은 자동으로 입력하지 않는다. 누락 자료를 원본과 대조하고 "
                          "회사 승인 절차에 따라 확인한다. 입력의 검증 선언을 이 생성기가 독립적으로 인증하지 않는다.")
        self._table(doc, ["검토 역할", "성명 및 서명", "확인 일시 UTC"], [
            ("작성자", "미기재", "미기재"), ("검토 책임자", "미기재", "미기재")], [2.0, 2.8, 1.9])

    def _audit(self, doc, data, fingerprint, document_id):
        doc.add_heading("5 산정 자료 추적", 1)
        self._table(doc, ["추적 항목", "입력 메타데이터"], [
            ("보고서 계약", CONTRACT_VERSION), ("도구 스키마", data.get("schema_version")),
            ("계수 버전", data.get("coefficient_version") or data.get("factor_version")),
            ("연료 프로필 ID", data.get("fuel_profile_id")),
            ("CII 프로필 버전", data.get("cii_profile_version")),
            ("CII 반환 상태", data.get("cii_rating_status")),
            ("도구 계산 시각 UTC", data.get("calculated_at_utc")),
            ("UI 생성 요청 시각 UTC", data.get("generated_at_utc")),
            ("문서 작업 ID", document_id),
        ], [2.6, 4.1])
        for key, label in (("fuel_factors", "연료별 CF"), ("method", "집계 방법")):
            values = _mapping(data, key)
            if values:
                caption = doc.add_paragraph(label)
                caption.paragraph_format.keep_with_next = True
                self._table(doc, ["메타데이터", "입력값"], [
                    (_text(k), json.dumps(v, ensure_ascii=False, allow_nan=False) if isinstance(v, (list, dict)) else _text(v))
                    for k, v in values.items()], [2.6, 4.1])
        doc.add_paragraph("보고서 입력 SHA256  " + fingerprint, style="Report Small")
        doc.add_paragraph("도구 결과 SHA256  " + _text(data.get("result_sha256")), style="Report Small")
        doc.add_paragraph("입력 해시는 생성기에 전달한 JSON 스냅샷을 식별한다. 원본의 진위, 전자서명, "
                          "문서 파일 무결성 인증을 뜻하지 않는다.", style="Report Small")

    @staticmethod
    def _document(mrv, simulated):
        doc = Document()
        section = doc.sections[0]
        section.page_width, section.page_height = Inches(8.5), Inches(11)
        section.top_margin = section.bottom_margin = Inches(0.7)
        section.left_margin = section.right_margin = Inches(0.9)
        section.header_distance = section.footer_distance = Inches(0.3)
        for name, size in (("Normal", 10.5), ("Title", 22), ("Subtitle", 11), ("Heading 1", 13), ("List Bullet", 10.5)):
            style = doc.styles[name]
            style.font.name = FONT
            style.font.size = Pt(size)
            style.font.color.rgb = RGBColor(0, 0, 0)
            fonts = style.element.get_or_add_rPr().get_or_add_rFonts()
            fonts.set(qn("w:eastAsia"), FONT)
            style.paragraph_format.space_after = Pt(6)
            style.paragraph_format.line_spacing = 1.15
        small = doc.styles.add_style("Report Small", 1)
        small.base_style = doc.styles["Normal"]
        small.font.size = Pt(9)
        doc.styles["Title"].font.bold = False
        for style in doc.styles:
            for border in list(style.element.iter(qn("w:pBdr"))):
                border.getparent().remove(border)
        doc.styles["Heading 1"].paragraph_format.space_before = Pt(13)
        footer = section.footer.paragraphs[0]
        footer.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        _set_font(footer.add_run("DRAFT 검토용 초안" + ("  SIMULATION" if simulated else "") + "   |   "), 8)
        field = OxmlElement("w:fldSimple")
        field.set(qn("w:instr"), "PAGE")
        footer._p.append(field)
        doc.core_properties.title = "MRV 항차 검토 초안" if mrv else "정오 운항보고서 검토 초안"
        doc.core_properties.author = "MaritimeOps"
        doc.core_properties.subject = "DRAFT 검토용 초안"
        return doc

    @staticmethod
    def _table(doc, headers, rows, widths):
        table = doc.add_table(rows=1, cols=len(headers))
        table.alignment = WD_TABLE_ALIGNMENT.CENTER
        table.autofit = False
        for column, width in zip(table.columns, widths):
            column.width = Inches(width)
        borders = OxmlElement("w:tblBorders")
        for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
            border = OxmlElement("w:" + side)
            for key, value in (("val", "single"), ("sz", "4"), ("color", "D9D9D9")):
                border.set(qn("w:" + key), value)
            borders.append(border)
        table._tbl.tblPr.append(borders)
        for index, values in enumerate([headers, *rows]):
            row = table.rows[0] if index == 0 else table.add_row()
            trpr = row._tr.get_or_add_trPr()
            trpr.append(OxmlElement("w:cantSplit"))
            if index == 0:
                trpr.append(OxmlElement("w:tblHeader"))
            for col_index, (cell, value) in enumerate(zip(row.cells, values)):
                cell.width = Inches(widths[col_index])
                cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
                cell.text = _text(value)
                tcpr = cell._tc.get_or_add_tcPr()
                shading = OxmlElement("w:shd")
                shading.set(qn("w:fill"), "E8EDF2" if index == 0 else "FFFFFF")
                tcpr.append(shading)
                margins = OxmlElement("w:tcMar")
                for side, size in (("top", "70"), ("bottom", "70"), ("left", "100"), ("right", "100")):
                    margin = OxmlElement("w:" + side)
                    margin.set(qn("w:w"), size)
                    margin.set(qn("w:type"), "dxa")
                    margins.append(margin)
                tcpr.append(margins)
                for paragraph in cell.paragraphs:
                    paragraph.paragraph_format.space_after = Pt(0)
                    paragraph.paragraph_format.line_spacing = 1.1
                    paragraph.paragraph_format.keep_with_next = index == 0
                    paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT if col_index == 0 or len(headers) == 2 else WD_ALIGN_PARAGRAPH.CENTER
                    for run in paragraph.runs:
                        _set_font(run, 10)
        gap = doc.add_paragraph()
        gap.paragraph_format.space_after = Pt(2)
        gap.paragraph_format.space_before = Pt(0)
        gap.paragraph_format.line_spacing = 0.3
        return table

    def _target(self, filename):
        if not isinstance(filename, str) or not filename or len(filename) > 180:
            raise ReportValidationError("180자 이하의 DOCX 파일명이 필요합니다.")
        if (filename in (".", "..") or re.search(r'[\\/:*?"<>|\x00-\x1f]', filename) or
                filename.endswith((".", " ")) or PureWindowsPath(filename).is_absolute() or
                Path(filename).suffix.lower() != ".docx"):
            raise ReportValidationError("출력 폴더 안의 단일 DOCX 파일명만 사용할 수 있습니다.")
        if filename.split(".", 1)[0].upper() in {"CON", "PRN", "AUX", "NUL", *[f"COM{i}" for i in range(1, 10)], *[f"LPT{i}" for i in range(1, 10)]}:
            raise ReportValidationError("Windows 예약 파일명은 사용할 수 없습니다.")
        path = self.output_dir / filename
        if path.exists() or path.is_symlink():
            raise ReportValidationError("동일한 보고서 파일명이 이미 있습니다. 다른 이름을 사용해 주세요.")
        return path

    @staticmethod
    def _save(doc, target):
        temporary = None
        try:
            buffer = io.BytesIO()
            doc.save(buffer)
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".report-", suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(buffer.getvalue())
                stream.flush()
                os.fsync(stream.fileno())
            # os.link는 기존 목적지를 교체하지 않는다. 지원하지 않는 파일시스템(exFAT 등)에서는 xb로 원자적 생성한다.
            try:
                os.link(temporary, target)
            except OSError as exc:
                if isinstance(exc, FileExistsError):
                    raise
                with target.open("xb") as out:
                    out.write(buffer.getvalue())
                    out.flush()
                    os.fsync(out.fileno())
        except FileExistsError as exc:
            raise ReportValidationError("동일 이름의 보고서가 생성되었습니다. 기존 파일을 덮어쓰지 않습니다.") from exc
        except OSError as exc:
            raise ReportValidationError("DOCX 저장에 실패했습니다. 출력 폴더 권한·공간·hard link 지원을 확인해 주세요.") from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return str(target)

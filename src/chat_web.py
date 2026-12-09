"""Same-origin, offline chat UI over the MaritimeOps engines."""

import base64
import binascii
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
from typing import Literal, Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
import plotly

from . import chat_history as h
from . import chat_scope as wording
from . import chat_sources as sources
from . import standard_efficiency

ASSETS = Path(__file__).resolve().parents[1] / "web"
REPORTS = ["공개 운항자료 분석", "정오보고서 초안", "EU MRV 항차 초안"]
PROFILE_FIELDS = [
    "reference_year",
    "gt",
    "cf_dm",
    "cf_rm180",
    "cf_rm380",
    "ets_scope_fraction",
    "eua_price_eur",
    "eexi_attained",
    "eexi_required",
    "eexi_source_ref",
]
EXTRA_FIELDS = [
    "transport_work",
    "transport_unit",
    "ch4_mt",
    "n2o_mt",
    "departure_port",
    "arrival_port",
    "source_ref",
]


class Scope(BaseModel):
    ship_id: Optional[str] = None
    voyage_id: Optional[str] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None


class ThreadCreate(BaseModel):
    id: str = Field(min_length=32, max_length=36, pattern=r"^[0-9a-f-]+$")
    scope: Scope


class ThreadEdit(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=100)
    scope: Optional[Scope] = None
    expected_scope: Optional[Scope] = None


class ThreadDeletion(BaseModel):
    ids: list[str] = Field(min_length=1)


class Send(BaseModel):
    token: str = Field(min_length=16, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    query: str = Field(default="", max_length=4000)
    kind: Literal["copilot", "search", "report"] = "copilot"
    mode: Literal["자동 분류", "규정 검색", "운항 분석", "규정 + 운항"] = "자동 분류"
    org: Literal["전체", "KR", "IMO", "DNV", "ABS", "LR"] = "전체"
    review_ack: bool = False
    report_type: Literal[
        "공개 운항자료 분석", "정오보고서 초안", "EU MRV 항차 초안"
    ] = "공개 운항자료 분석"
    source_turn: Optional[str] = None
    scope: Scope


class LibrarySearch(BaseModel):
    query: str = Field(min_length=1, max_length=4000)
    org: Literal["전체", "KR", "IMO", "DNV", "ABS", "LR"] = "전체"
    top_k: int = Field(default=15, ge=5, le=30)
    scope: Scope = Field(default_factory=Scope)


class ReportGenerate(BaseModel):
    report_type: Literal[
        "공개 운항자료 분석", "정오보고서 초안", "EU MRV 항차 초안"
    ] = "공개 운항자료 분석"
    review_ack: bool = False
    scope: Scope
    query: str = Field(default="", max_length=4000)


class ReportDeletion(BaseModel):
    ids: list[str] = Field(min_length=1)


def norm(s):
    return {k: (getattr(s, k) or None) for k in h.SCOPE_KEYS}


def create_app(core):
    app = FastAPI(title="MaritimeOps", docs_url=None, redoc_url=None, openapi_url=None)
    user, pw = (
        os.getenv("MARITIME_AUTH_USER", ""),
        os.getenv("MARITIME_AUTH_PASSWORD", ""),
    )
    host = os.getenv("MARITIME_HOST", "127.0.0.1")
    try:
        local = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = False
    if bool(user) != bool(pw) or (not local and not user):
        raise RuntimeError(
            "선내 LAN 접속에는 MARITIME_AUTH_USER와 MARITIME_AUTH_PASSWORD가 모두 필요합니다."
        )
    credential = (user + ":" + pw).encode()
    profile_lock = threading.Lock()

    @app.middleware("http")
    async def local_session(req: Request, call_next):
        if local and req.url.hostname not in {"localhost", "127.0.0.1", "::1", host}:
            return JSONResponse({"detail": "허용되지 않는 호스트입니다."}, 403)
        if user:
            method, _, value = req.headers.get("authorization", "").partition(" ")
            try:
                supplied = base64.b64decode(value, validate=True)
            except (binascii.Error, ValueError):
                supplied = b""
            if method.lower() != "basic" or not hmac.compare_digest(
                supplied, credential
            ):
                return JSONResponse(
                    {"detail": "선내 사용자 인증이 필요합니다."},
                    401,
                    headers={
                        "WWW-Authenticate": 'Basic realm="MaritimeOps", charset="UTF-8"'
                    },
                )
        req.state.owner = "user:" + user if user else "local-operator"
        if req.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = req.headers.get("origin")
            if (
                origin and urlsplit(origin).netloc != req.url.netloc
            ) or req.headers.get("x-maritime-client") != "workspace":
                return JSONResponse(
                    {"detail": "같은 화면에서 다시 요청해 주세요."}, 403
                )
        response = await call_next(req)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self' 'unsafe-eval'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
        )
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = (
            "no-store" if not req.url.path.startswith("/assets/") else "no-cache"
        )
        return response

    @app.exception_handler(core.UserError)
    @app.exception_handler(ValueError)
    async def invalid(req, exc):
        return JSONResponse({"detail": str(exc)}, 422)

    @app.exception_handler(KeyError)
    async def missing(req, exc):
        return JSONResponse({"detail": "요청한 기록을 찾을 수 없습니다."}, 404)

    @app.exception_handler(h.ActiveConversation)
    async def active_conversation(req, exc):
        return JSONResponse({"detail": str(exc)}, 409)

    @app.exception_handler(sqlite3.Error)
    async def db_error(req, exc):
        core.LOG.exception("database request failed")
        return JSONResponse(
            {"detail": "데이터베이스 연결 또는 잠금 상태를 확인해 주세요."}, 503
        )

    @app.get("/")
    def home():
        return FileResponse(ASSETS / "index.html")

    @app.get("/plotly.js")
    def plotly_script():
        return FileResponse(
            Path(plotly.__file__).parent / "package_data/plotly.min.js",
            media_type="application/javascript",
            headers={"Cache-Control": "private,max-age=3600"},
        )

    app.mount("/assets", StaticFiles(directory=str(ASSETS)), name="workspace_assets")

    def normalized_scope(scope, *, strict=False):
        if not scope.get("ship_id"):
            if strict or any(scope.get(k) for k in h.SCOPE_KEYS[1:]):
                raise core.UserError("상단에서 선박과 조회 기간을 선택해 주세요.")
            return h.selection({})
        if not scope.get("start_time") and not scope.get("end_time") and not strict:
            return {
                **h.selection(scope),
                "vessel": core.selected_vessel(scope["ship_id"]),
            }
        return core.validated_context(
            scope["ship_id"],
            scope.get("voyage_id"),
            scope.get("start_time"),
            scope.get("end_time"),
        )

    def owned_job(req, job_id):
        job = core.jobs().get(req.state.owner, job_id)
        if not job:
            raise KeyError(job_id)
        return job

    def file_at(root, relative, extension):
        base = Path(root).resolve()
        path = (base / relative).resolve()
        if (
            not path.is_relative_to(base)
            or path.suffix.lower() != extension
            or not path.is_file()
        ):
            raise HTTPException(404, "요청한 원본 파일을 찾을 수 없습니다.")
        return path

    def pack(job):
        result = json.loads(job["result"] or "{}")
        payload = json.loads(job["payload"])
        context = payload.get("context") or {}
        hits = result.get("hits") or []
        tool = result.get("tool_result")
        warnings = list(result.get("warnings") or [])
        try:
            unit_rows = core.calculation_table(tool).values.tolist() if tool else []
        except (KeyError, TypeError, ValueError):
            # Older releases did not retain all v2 fields. Show only recorded values.
            units = tool.get("units") or {}
            unit_rows = [
                [k, str(v), units.get(k, "저장 당시 단위 미기록")]
                for k, v in tool.items()
                if isinstance(v, (float, int, str)) and not isinstance(v, bool)
            ]
            warnings.append(
                "이전 버전에서 저장한 작업입니다. 당시 기록된 수치와 단위를 표시합니다."
            )
        if any(hit.get("retrieval_mode") == "bundled_reference" for hit in hits):
            warnings.append(
                "이 기록은 이전 버전의 내장 자료를 사용했습니다. 로컬 PDF 원문이 필요하면 새로 질문해 주세요."
            )
        return {
            "id": job["id"],
            "kind": job["kind"],
            "state": job["state"],
            "status": job["message"],
            "created": job["created"],
            "query": payload.get("query") or payload.get("report_type", ""),
            "answer": result.get("answer", ""),
            "answer_state": result.get("answer_state"),
            "scope": h.selection(context),
            "ship_name": (context.get("vessel") or {}).get("ship_name"),
            "profile_id": context.get("analysis_profile_id"),
            "org": payload.get("org"),
            "intent": result.get("intent"),
            "warnings": warnings,
            "trace": result.get("trace", []),
            "hits": hits,
            "documents": sources.document_groups(hits),
            "cited": result.get("cited_citations") or [],
            "sent": result.get("sent_citations") or [],
            "table": unit_rows,
            "comparison": result.get("comparison"),
            "has_plot": bool(
                tool
                and (
                    tool.get("attained_cii") is not None
                    and tool.get("required_cii") is not None
                    or tool.get("time_basis") == "DISPLAY_OFFSET"
                    and all(
                        key in tool
                        for key in (
                            "fuel_coverage_percent",
                            "distance_coverage_percent",
                        )
                    )
                )
            ),
            "report_type": result.get("report_type"),
            "download": "/api/jobs/" + job["id"] + "/document"
            if result.get("path")
            else None,
        }

    @app.get("/api/bootstrap")
    def bootstrap(req: Request):
        try:
            ships = core.vessels()
            notice = ""
        except (core.UserError, sqlite3.Error) as exc:
            ships, notice = [], str(exc)
        scope = h.selection({})
        if len(ships) == 1:
            ship = ships[0]
            a, b = core.preset_period(
                ship["ship_id"],
                "전체 기간"
                if ship.get("time_basis") == "DISPLAY_OFFSET"
                else "최근 24시간",
            )
            scope.update(
                ship_id=ship["ship_id"], start_time=a or None, end_time=b or None
            )
        with core.jobs().connect() as conn:
            return {
                "ships": ships,
                "scope": scope,
                "threads": h.threads(conn, req.state.owner),
                "prefs": h.get_prefs(conn, req.state.owner),
                "notice": notice,
                "operator": user or "로컬 사용자",
            }

    @app.post("/api/preferences")
    def prefs(req: Request, changes: dict):
        with core.jobs().connect() as conn:
            return h.update_prefs(conn, req.state.owner, changes)

    @app.post("/api/validate-scope")
    def validate_scope(body: Scope):
        return h.selection(normalized_scope(norm(body)))

    @app.get("/api/ships/{ship_id}")
    def ship_options(ship_id: str):
        ship = core.selected_vessel(ship_id)
        presets = {
            k: core.preset_period(ship_id, k)
            for k in (
                "전체 기간",
                "최근 24시간",
                "최근 7일",
                "최근 30일",
                "원본 전체 기록",
            )
        }
        return {
            "voyages": core.voyages(ship_id),
            "presets": presets,
            "default": "전체 기간"
            if ship.get("time_basis") == "DISPLAY_OFFSET"
            else "최근 24시간",
        }

    @app.get("/api/threads")
    def list_threads(req: Request, q: str = ""):
        with core.jobs().connect() as conn:
            return h.threads(conn, req.state.owner, q[:300])

    @app.post("/api/threads")
    def create_thread(req: Request, body: ThreadCreate):
        scope = normalized_scope(norm(body.scope))
        with core.jobs().connect() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            if conn.execute(
                "SELECT 1 FROM chat_threads WHERE id=?", (body.id,)
            ).fetchone():
                return h.get_thread(conn, req.state.owner, body.id)
            return h.create(conn, req.state.owner, scope, body.id)

    @app.post("/api/threads/delete")
    def delete_threads(req: Request, body: ThreadDeletion):
        with core.jobs().connect() as conn:
            return {"deleted": h.delete_threads(conn, req.state.owner, body.ids)}

    @app.get("/api/threads/{tid}")
    def open_thread(req: Request, tid: str):
        with core.jobs().connect() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN")
            thread = h.get_thread(conn, req.state.owner, tid)
            thread["turns"] = [pack(j) for j in h.turn_rows(conn, req.state.owner, tid)]
            return thread

    @app.patch("/api/threads/{tid}")
    def edit_thread(req: Request, tid: str, body: ThreadEdit):
        scope = h.selection(normalized_scope(norm(body.scope))) if body.scope else None
        with core.jobs().connect() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            old = h.get_thread(conn, req.state.owner, tid)
            if body.expected_scope and old["scope"] != norm(body.expected_scope):
                raise HTTPException(
                    409,
                    "다른 창에서 조회 조건을 변경했습니다. 대화를 다시 열어 주세요.",
                )
            if body.title is not None and not body.title.strip():
                raise ValueError("대화 이름을 입력해 주세요.")
            conn.execute(
                "UPDATE chat_threads SET title=?,scope=?,updated=? WHERE id=? AND owner=?",
                (
                    (body.title or old["title"]).strip(),
                    json.dumps(scope or old["scope"]),
                    h.now(),
                    tid,
                    req.state.owner,
                ),
            )
            return h.get_thread(conn, req.state.owner, tid)

    @app.post("/api/threads/{tid}/turns")
    def submit(req: Request, tid: str, body: Send):
        owner = req.state.owner
        with core.jobs().connect() as conn:
            thread = h.get_thread(conn, owner, tid)
            duplicate = conn.execute(
                "SELECT job_id FROM chat_turns WHERE thread_id=? AND token=?",
                (tid, body.token),
            ).fetchone()
            if duplicate:
                return {"id": duplicate[0], "scope": thread["scope"]}
            if thread["scope"] != norm(body.scope):
                raise HTTPException(
                    409, "조회 조건이 변경되었습니다. 대화를 다시 열어 주세요."
                )
            conn.row_factory = sqlite3.Row
            last = conn.execute(
                """SELECT j.* FROM chat_turns t JOIN ui_jobs j ON j.id=t.job_id
                WHERE t.thread_id=? AND j.owner=? AND j.state='done' AND j.kind='copilot'
                ORDER BY j.created DESC,j.rowid DESC LIMIT 4""",
                (tid, owner),
            ).fetchall()
            source = None
            if body.source_turn:
                source = conn.execute(
                    """SELECT j.* FROM ui_jobs j JOIN chat_turns t ON j.id=t.job_id
                    WHERE t.thread_id=? AND j.owner=? AND j.id=? AND j.state='done' AND j.kind='copilot'""",
                    (tid, owner, body.source_turn),
                ).fetchone()
                if not source:
                    raise KeyError(body.source_turn)
        query = body.query.strip()
        kind = body.kind
        scope = norm(body.scope)
        query_for_tool = query
        comparison = None
        prior = []
        for row in reversed(last):
            previous = json.loads(row["payload"])
            result = json.loads(row["result"] or "{}")
            if h.selection(previous.get("context", {})) == scope:
                prior.append(
                    {
                        "question": previous["query"][:500],
                        "answer": result.get("answer", "")[:550],
                        "topic": result.get("resolved_query") or previous["query"],
                    }
                )
        if (
            kind == "copilot"
            and body.mode == "자동 분류"
            and wording.report_requested(query)
        ):
            kind = "report"
        if kind in {"copilot", "search"} and not query:
            raise ValueError("질문 또는 검색어를 입력해 주세요.")
        if kind != "search" and not source:
            base_scope = dict(scope)
            scope, comparison, query_for_tool = wording.apply_period(
                query,
                scope,
                mode=body.mode,
                previous_query=prior[-1]["topic"] if prior else "",
            )
            period_note = wording.describe_resolved_period(query, base_scope, scope, comparison)
        else:
            period_note = ""
        default_report_type = (
            "공개 운항자료 분석"
            if scope.get("ship_id") and (core.selected_vessel(scope["ship_id"]).get("time_basis") == "DISPLAY_OFFSET")
            else "정오보고서 초안"
        )
        inferred_template = (
            "EU MRV 항차 초안"
            if re.search("MRV", query, re.I)
            else "정오보고서 초안"
            if re.search(r"정오|\bnoon\b", query, re.I)
            else (body.report_type if body.report_type != "공개 운항자료 분석" or default_report_type == "공개 운항자료 분석" else default_report_type)
        )
        if kind == "report" and not body.review_ack:
            attach = (
                last[0]["id"]
                if last
                and prior
                and h.selection(json.loads(last[0]["payload"])["context"]) == scope
                else None
            )
            normalized_scope(scope, strict=True)
            return {
                "review": True,
                "report_type": inferred_template,
                "scope": scope,
                "source_turn": attach,
            }
        context = normalized_scope(
            scope, strict=kind == "report" or body.mode in {"운항 분석", "규정 + 운항"}
        )
        p = {
            "query": query or body.report_type,
            "routing_query": query_for_tool,
            "context": context,
            "mode": body.mode,
            "org": body.org,
            "report_type": body.report_type,
            "review_ack": body.review_ack,
        }
        if period_note:
            p["period_note"] = period_note
        if kind == "copilot":
            p["prior_turns"] = [
                {k: entry[k] for k in ("question", "answer")} for entry in prior
            ]
            if comparison:
                other = normalized_scope(comparison, strict=True)
                other["analysis_profile"] = context.get("analysis_profile")
                p["comparison_context"] = other
        if source and kind == "report":
            original = json.loads(source["payload"])
            r = json.loads(source["result"] or "{}")
            orig_ctx = original.get("context") or {}
            validated_orig = normalized_scope(orig_ctx, strict=True)
            if "analysis_profile" in orig_ctx:
                validated_orig["analysis_profile"] = orig_ctx["analysis_profile"]
                validated_orig["analysis_profile_id"] = orig_ctx.get("analysis_profile_id")
            p["context"] = validated_orig
            if isinstance(r.get("tool_result"), dict) and r.get("tool_result"):
                p["saved_tool_result"] = r["tool_result"]
            hits = r.get("hits") or []
            p["attachment"] = {
                "question": original["query"],
                "answer": r.get("answer", ""),
                "comparison": r.get("comparison"),
                "references": [
                    {
                        "number": n,
                        **{k: hits[n - 1][k] for k in ("source", "page", "content")},
                    }
                    for n in dict.fromkeys(r.get("cited_citations") or [])
                    if type(n) is int and 1 <= n <= len(hits)
                ],
            }
        next_scope = (
            norm(body.scope)
            if source and kind == "report"
            else h.selection(p["context"])
        )
        jid = core.jobs().submit(
            owner,
            kind,
            p,
            thread_id=tid,
            token=body.token,
            expected_scope=norm(body.scope),
            next_scope=next_scope,
            attach_thread=(kind != "search"),
        )
        return {"id": jid, "scope": next_scope}

    @app.post("/api/library/search")
    def library_search(req: Request, body: LibrarySearch):
        query = body.query.strip()
        if not query:
            raise ValueError("검색어를 입력해 주세요.")
        context = normalized_scope(norm(body.scope), strict=False)
        payload = {
            "query": query,
            "routing_query": query,
            "context": context,
            "mode": "규정 검색",
            "org": body.org,
            "top_k": body.top_k,
            "report_type": REPORTS[0],
            "review_ack": False,
        }
        jid = core.jobs().submit(
            req.state.owner,
            "search",
            payload,
            attach_thread=False,
        )
        return {"id": jid, "scope": h.selection(context)}

    @app.post("/api/reports/generate")
    def generate_report(req: Request, body: ReportGenerate):
        if not body.review_ack:
            raise ValueError("선박과 조회 기간 확인에 동의해 주세요.")
        context = normalized_scope(norm(body.scope), strict=True)
        query = body.query.strip() or f"{body.report_type} 생성"
        payload = {
            "query": query,
            "routing_query": query,
            "context": context,
            "mode": "자동 분류",
            "org": "전체",
            "report_type": body.report_type,
            "review_ack": True,
            "standalone": True,
        }
        jid = core.jobs().submit(
            req.state.owner,
            "report",
            payload,
            attach_thread=False,
        )
        return {"id": jid, "scope": h.selection(context)}

    @app.get("/api/reports")
    def report_history(req: Request):
        with core.jobs().connect() as conn:
            rows = conn.execute(
                """SELECT j.id,j.created,j.state,j.payload,t.thread_id FROM ui_jobs j
                LEFT JOIN chat_turns t ON t.job_id=j.id
                WHERE j.owner=? AND j.kind='report'
                ORDER BY j.created DESC, j.rowid DESC""",
                (req.state.owner,),
            )
            labels = {
                "done": "완료",
                "queued": "대기",
                "running": "처리 중",
                "failed": "실패",
                "interrupted": "중단",
            }
            out = []
            for j, d, status, raw, tid in rows:
                payload = json.loads(raw or "{}")
                ctx = payload.get("context") or {}
                ship_name = (ctx.get("vessel") or {}).get("ship_name") or ctx.get("ship_id") or ""
                start = (ctx.get("start_time") or "")[:10]
                end = (ctx.get("end_time") or "")[:10]
                period = f"{start} ~ {end}" if start and end else ""
                standalone = bool(payload.get("standalone"))
                out.append(
                    {
                        "id": j,
                        "date": d,
                        "state": labels.get(status, status),
                        "raw_state": status,
                        "title": payload.get("report_type") or "보고서 초안",
                        "ship_name": ship_name,
                        "period": period,
                        "thread_id": None if standalone else tid,
                        "ready": status == "done",
                    }
                )
            return out

    @app.post("/api/reports/delete")
    def delete_reports(req: Request, body: ReportDeletion):
        with core.jobs().connect() as conn:
            return {
                "deleted": h.delete_reports(
                    conn, req.state.owner, body.ids, core.OUTPUT_DIR
                )
            }

    @app.get("/api/jobs/{jid}")
    def get_job(req: Request, jid: str):
        return pack(owned_job(req, jid))

    @app.get("/api/jobs/{jid}/chart")
    def chart(req: Request, jid: str):
        r = json.loads(owned_job(req, jid)["result"] or "{}")
        if not r.get("tool_result"):
            raise KeyError(jid)
        return json.loads(core.cii_comparison(r["tool_result"]).to_json())

    @app.get("/api/jobs/{jid}/document")
    def document(req: Request, jid: str):
        job = owned_job(req, jid)
        p = json.loads(job["result"] or "{}").get("path")
        if not p or job["kind"] != "report":
            raise KeyError(jid)
        path = file_at(core.OUTPUT_DIR, p, ".docx")
        return FileResponse(path, filename=path.name)

    def source_hits(req, jid, n):
        hits = json.loads(owned_job(req, jid)["result"] or "{}").get("hits") or []
        if not 1 <= n <= len(hits):
            raise KeyError(n)
        return hits

    def pdf_root():
        return (core.ROOT / os.getenv("MARITIME_PDF_DIR", "data/raw_pdfs")).resolve()

    def original(req, jid, n):
        hits = source_hits(req, jid, n)
        doc, page = sources.locate(hits, n)
        path, stamp = sources.resolve_pdf(pdf_root(), doc, hits[n - 1].get("source_sha256"))
        return path, stamp, page["page"]

    @app.get("/api/jobs/{jid}/sources/{n}/page")
    def source_page(req: Request, jid: str, n: int):
        return sources.read_page(pdf_root(), source_hits(req, jid, n), n)

    @app.get("/api/jobs/{jid}/sources/{n}/image")
    def source_image(req: Request, jid: str, n: int):
        path, stamp, number = original(req, jid, n)
        try:
            image = sources.page_image(path, stamp, number)
        except (ImportError, OSError, RuntimeError) as exc:
            raise HTTPException(422, "해당 쪽의 지면을 불러올 수 없습니다.") from exc
        return Response(content=image, media_type="image/png")

    @app.get("/api/jobs/{jid}/sources/{n}/pdf")
    def pdf(req: Request, jid: str, n: int):
        path, _, _ = original(req, jid, n)
        return FileResponse(path, media_type="application/pdf")

    @app.get("/api/diagnostics")
    def diagnostics():
        return {"html": core.diagnostics()}

    @app.post("/api/dashboard")
    def dashboard(body: Scope, interval: str = "자동"):
        if interval not in h.OPTIONS["interval"]:
            raise ValueError("차트 간격을 확인해 주세요.")
        c = normalized_scope(norm(body), strict=True)
        _, metrics, notice, summary, fig, caption, daily = core.period_dashboard(
            c["ship_id"], c["start_time"], c["end_time"], interval
        )
        return {
            "metrics": metrics,
            "notice": notice,
            "summary": summary,
            "figure": json.loads(fig.to_json()),
            "caption": caption,
            "daily": daily,
        }

    @app.post("/api/csv")
    def csv_export(body: Scope):
        c = normalized_scope(norm(body), strict=True)
        if c.get("data_adapter") != "fuelcast":
            raise ValueError("CSV 내보내기는 FuelCast 자료에서 지원합니다.")
        p = core.fuelcast_backend().export_csv(
            core.DB_PATH,
            c["ship_id"],
            c["start_time"],
            c["end_time"],
            core.OUTPUT_DIR / "exports",
            c["analysis_profile"],
        )
        path = file_at(core.OUTPUT_DIR, p, ".csv")
        return FileResponse(path, filename=path.name, media_type="text/csv")

    @app.post("/api/profile")
    def read_profile(body: Scope):
        c = normalized_scope(norm(body), strict=True)
        if c.get("data_adapter") != "fuelcast":
            with core.read_db() as conn:
                return standard_efficiency.read_inputs(
                    conn, c["ship_id"], c["start_time"], c["end_time"]
                )
        p = c["analysis_profile"]
        extra = p["period_inputs"].get(
            core.fuelcast_backend().period_key(c["start_time"], c["end_time"]), {}
        )
        return {
            "adapter": "fuelcast",
            "profile": {k: p[k] for k in PROFILE_FIELDS},
            "extra": extra,
            "id": c["analysis_profile_id"],
        }

    @app.put("/api/profile")
    def write_profile(body: dict):
        scope = Scope(**body.get("scope", {}))
        with profile_lock:
            current = read_profile(scope)
            if current["id"] != body.get("id"):
                raise HTTPException(
                    409, "계산 기준이 변경되었습니다. 설정을 다시 열어 주세요."
                )
            if current.get("adapter") == "standard":
                c = normalized_scope(norm(scope), strict=True)
                p_std = {**current["profile"], **(body.get("profile") or {})}
                extra_std = {**current["extra"], **(body.get("extra") or {})}
                return standard_efficiency.save_inputs(
                    core.DB_PATH, c, p_std, extra_std, current["id"]
                )
            p = {**current["profile"], **body.get("profile", {})}
            extra = body.get("extra") or {}
            if set(p) != set(PROFILE_FIELDS) or set(extra) - set(EXTRA_FIELDS):
                raise ValueError("계산 기준 항목이 올바르지 않습니다.")
            feedback = core.save_analysis_settings(
                scope.ship_id,
                scope.start_time,
                scope.end_time,
                p["reference_year"],
                p["gt"],
                p["cf_dm"],
                p["cf_rm180"],
                p["cf_rm380"],
                str(float(p["ets_scope_fraction"]) * 100) + "%",
                p["eua_price_eur"],
                *(
                    extra.get(k, "passenger·nm" if k == "transport_unit" else None)
                    for k in EXTRA_FIELDS
                ),
                p["eexi_attained"],
                p["eexi_required"],
                p["eexi_source_ref"],
            )
            if "warn" in feedback:
                import html

                raise ValueError(
                    html.unescape(
                        re.sub(
                            r"<!--.*?-->|</?[A-Za-z][A-Za-z0-9:-]*(?:\s[^<>]*)?>",
                            "",
                            feedback,
                            flags=re.S,
                        )
                    ).strip()
                )
            return read_profile(scope)

    return app

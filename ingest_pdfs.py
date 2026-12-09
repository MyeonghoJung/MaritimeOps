"""해사 규정 PDF 전처리 / 오프라인 검색 인덱스 구축 (schema 2.0 / pipeline 2.1.0).

역할: PDF 본문·표를 출처가 있는 청크로 만들고, 동일한 ID로 Chroma와 BM25에 저장.
기존 data/chroma_db의 컬렉션이나 data/bm25_data.pkl은 변경하지 않는다.
새 인덱스는 generations/<id>에 구축한 뒤 검증된 active.json만 원자적으로 교체한다.
검색기는 active.json을 한 번 읽고 그 세대의 manifest/chunks/Chroma/BM25를 함께 열어야 한다.

PowerShell 예시 (모델과 의존성은 육상에서 미리 설치/반입):
  python ingest_pdfs.py --parse-only
  python ingest_pdfs.py --model-path models/bge-m3 --device cpu
  python ingest_pdfs.py --model-path models/bge-m3 --device cuda --batch-size 8
  python ingest_pdfs.py --model-path models/bge-m3 --chunk-chars 1200 --chunk-overlap 180
  python ingest_pdfs.py --check
  python ingest_pdfs.py --write-metadata-template data/pdf_metadata.json
  python ingest_pdfs.py --model-path models/bge-m3 --metadata data/pdf_metadata.json

의존성: PyMuPDF >= 1.23, chromadb, sentence-transformers, torch (parse-only는 PyMuPDF만).
검증 환경: Python 3.12 / PyMuPDF 1.26.6 / Chroma 1.0.15.
실제 BGE-M3 가중치/GPU 추론은 별도의 현장 검증이 필요하다.

메타데이터 JSON 형식 (documents의 키는 PDF 폴더 기준 POSIX 상대 경로):
  {"documents": {"IMO/MEPC.PDF": {
      "issuing_authority": "IMO", "document_id": "MEPC.xxx(xx)",
      "edition": "2026-01", "title": "규정명", "effective_date": "2026-01-01",
      "document_status": "UNVERIFIED", "reviewed_by": "", "reviewed_on": ""
  }}}
VERIFIED_CURRENT에는 edition/reviewed_by/reviewed_on을 반드시 명시한다.
이는 사용자가 선언한 검토 기록이며 이 코드가 법적 유효성을 판정하는 것은 아니다.
미등록 문서는 UNVERIFIED. 파일명 발행기관 추정은 authority_basis=FILENAME_INFERRED.
"""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
import hashlib
import importlib.metadata
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import struct
import sys
import unicodedata
import uuid

SCHEMA_VERSION = "2.0"
PIPELINE_VERSION = "2.1.0"
COLLECTION_NAME = "maritime_rules"
TOKENIZER_VERSION = "nfkc-unicode-word-korean-bigram-v2"
HEADING_LINE = re.compile(
    r"^\s*(?:(?:제\s*)?\d+\s*(?:편|장|절|관)\s*[^\n]{0,60}|"
    r"부록\s*[A-Za-z0-9.\-]+\s*[^\n]{0,60}|"
    r"(?:Part|Chapter|Section|Regulation|Annex|Appendix)\s+[A-Za-z0-9.\-]+\s*[^\n]{0,60}|"
    r"\d+(?:\.\d+){1,3}\s+[^\d\s][^\n]{1,65})$",
    re.I,
)
LOGGER = logging.getLogger("maritime.ingest")


class IndexingError(RuntimeError):
    """입력/품질/무결성 오류. 검색용 active 포인터를 갱신하지 않는다."""


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def file_hash(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def sync_directory(path):
    if os.name != "nt":
        fd = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def atomic_json(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(canonical(value) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def build_lock(root):
    """프로세스 종료 때 OS가 해제하는 잠금. 잔존 파일은 잠금으로 간주하지 않는다."""
    root.mkdir(parents=True, exist_ok=True)
    with (root / "build.lock").open("a+b") as stream:
        stream.seek(0)
        if stream.read(1) == b"":
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise IndexingError("다른 인덱스 구축 작업이 실행 중입니다.") from exc
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def package_versions(parse_only=False):
    names = ["PyMuPDF"] if parse_only else ["PyMuPDF", "chromadb", "sentence-transformers", "torch", "transformers"]
    result = {}
    for name in names:
        try:
            result[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError as exc:
            raise IndexingError(f"필요한 패키지가 없습니다: {name}") from exc
    return result


def discover_pdfs(root):
    root = Path(root).resolve()
    if not root.is_dir():
        raise IndexingError(f"PDF 폴더가 없습니다: {root}")
    files = sorted(
        (p for p in root.rglob("*") if p.is_file() and p.suffix.lower() == ".pdf"),
        key=lambda p: p.relative_to(root).as_posix(),
    )
    if not files:
        raise IndexingError("PDF가 없습니다. 기존 활성 인덱스는 유지합니다.")
    seen = set()
    for path in files:
        resolved = path.resolve()
        if not resolved.is_relative_to(root):
            raise IndexingError(f"PDF 폴더 밖을 가리키는 링크: {path}")
        if resolved in seen:
            raise IndexingError(f"같은 파일의 중복 링크: {path}")
        seen.add(resolved)
    return root, files


def infer_authority(relative_path):
    tokens = re.findall(r"[A-Z]+", relative_path.upper())
    for authority in ("DNV", "ABS", "KR", "LR", "IMO", "MEPC", "MSC"):
        if authority in tokens:
            return "IMO" if authority in ("MEPC", "MSC") else authority
    return "UNKNOWN"


def read_metadata(path, relatives):
    data = json.loads(Path(path).read_text(encoding="utf-8")) if path else {"documents": {}}
    if not isinstance(data, dict) or not isinstance(data.get("documents"), dict):
        raise IndexingError("메타데이터는 {documents: {PDF상대경로: {...}}} 형식이어야 합니다.")
    extra = set(data["documents"]) - set(relatives)
    if extra:
        raise IndexingError(f"존재하지 않는 PDF 메타데이터 키: {sorted(extra)}")
    result = {}
    allowed = {
        "issuing_authority", "document_id", "edition", "title",
        "effective_date", "document_status", "reviewed_by", "reviewed_on",
    }
    for relative in relatives:
        entry = data["documents"].get(relative, {})
        if not isinstance(entry, dict) or set(entry) - allowed:
            raise IndexingError(f"메타데이터 필드 확인 필요: {relative}")
        if any(not isinstance(v, str) for v in entry.values()):
            raise IndexingError(f"메타데이터 값은 문자열이어야 합니다: {relative}")
        meta = {key: entry.get(key, "").strip() for key in allowed}
        meta["issuing_authority"] = meta["issuing_authority"].upper() or infer_authority(relative)
        meta["authority_basis"] = "DECLARED" if entry.get("issuing_authority", "").strip() else "FILENAME_INFERRED"
        if meta["issuing_authority"] == "UNKNOWN":
            meta["authority_basis"] = "UNKNOWN"
        meta["document_status"] = meta["document_status"] or "UNVERIFIED"
        if meta["document_status"] not in {"UNVERIFIED", "VERIFIED_CURRENT", "SUPERSEDED", "WITHDRAWN"}:
            raise IndexingError(f"잘못된 document_status: {relative}")
        for field in ("effective_date", "reviewed_on"):
            if meta[field]:
                date.fromisoformat(meta[field])
        if meta["document_status"] == "VERIFIED_CURRENT" and not all(meta[k] for k in ("edition", "reviewed_by", "reviewed_on")):
            raise IndexingError(f"VERIFIED_CURRENT에는 판본·검토자·검토일이 필요합니다: {relative}")
        meta["title"] = meta["title"] or Path(relative).stem
        result[relative] = meta
    return result


def tokenize(text):
    """검색기에서도 이 함수를 그대로 사용. 한글 단어 + 문자 bigram, 숫자 조항 보존."""
    text = unicodedata.normalize("NFKC", text).casefold()
    tokens = re.findall(r"[^\W_]+(?:[.\-/][^\W_]+)*", text, flags=re.UNICODE)
    result = []
    for token in tokens:
        result.append(token)
        if re.fullmatch(r"[가-힣]+", token) and len(token) >= 2:
            result.extend("__ko__" + token[i:i + 2] for i in range(len(token) - 1))
    return result


def _detect_heading(text, current=""):
    for line in text.splitlines():
        cleaned = " ".join(line.split())
        if 3 <= len(cleaned) <= 85 and HEADING_LINE.match(cleaned):
            return cleaned
    return current


def text_parts(text, limit, overlap=180):
    """문단/문장/공백을 우선 분할하며 이전 문맥을 overlap만큼 보존한다."""
    text = text.strip()
    if not text:
        return
    if len(text) <= limit:
        yield text
        return
    step_overlap = max(0, min(int(overlap), limit // 4))
    pos = 0
    length = len(text)
    while pos < length:
        if length - pos <= limit:
            part = text[pos:].strip()
            if part:
                yield part
            break
        window_end = pos + limit
        candidates = [
            text.rfind(delimiter, pos + limit // 2, window_end + 1)
            for delimiter in ("\n\n", "\n", ". ", "; ", " ")
        ]
        end = max(candidates)
        end = end + 1 if end >= pos + limit // 2 else window_end
        part = text[pos:end].strip()
        if part:
            yield part
        if end >= length:
            break
        next_pos = max(pos + 1, end - step_overlap)
        if step_overlap > 0 and next_pos < end:
            snaps = [
                idx
                for idx in (
                    text.find("\n", next_pos, end),
                    text.find(". ", next_pos, end),
                    text.find(" ", next_pos, end),
                )
                if idx != -1
            ]
            if snaps and min(snaps) + 1 < end:
                next_pos = min(snaps) + 1
        pos = next_pos


def issue(kind, page, detail):
    return {"code": kind, "page": page, "detail": detail}


def bbox_json(box):
    return [round(float(x), 3) for x in box] if box is not None else None


def overlaps_center(box, rectangles):
    x = (box[0] + box[2]) / 2
    y = (box[1] + box[3]) / 2
    return any(r[0] <= x <= r[2] and r[1] <= y <= r[3] for r in rectangles)


def table_payload(table):
    """페이지가 유효할 때 결과를 복사. None은 누락/병합 모호성으로 보존."""
    rows = table.extract()
    header = table.header
    cells = [[bbox_json(cell) for cell in row.cells] for row in table.rows]
    return {
        "bbox": bbox_json(table.bbox),
        "rows": rows,
        "cell_bboxes": cells,
        "header": {
            "names": list(header.names),
            "bbox": bbox_json(header.bbox),
            "external": bool(header.external),
        },
        "merged_cells_resolved": False,
        "internal_header_row": rows[0] if rows and not header.external else None,
        "internal_header_cell_bboxes": cells[0] if cells and not header.external else None,
    }


def table_parts(payload, limit):
    names = payload["header"]["names"]
    rows = payload["rows"]
    width = max([len(names)] + [len(row) for row in rows])
    if not width:
        raise IndexingError("빈 표를 발견했습니다.")

    def escape(value):
        if value is None:
            return "[MISSING_OR_MERGED]"
        return str(value).replace("|", "\\|").replace("\n", " / ")

    names = [escape(names[i]) if i < len(names) and names[i] else f"column_{i + 1}" for i in range(width)]
    header = "| " + " | ".join(names) + " |\n| " + " | ".join(["---"] * width) + " |"
    # 내부 헤더는 Markdown에 중복 표시하지 않으며 별도 JSON 필드로 보존한다.
    start = 0 if payload["header"]["external"] else 1
    rendered = [
        (i, "| " + " | ".join(escape(row[c] if c < len(row) else None) for c in range(width)) + " |")
        for i, row in enumerate(rows) if i >= start
    ]
    if not rendered:
        yield header, [0, len(rows)]
        return
    group, first = [], rendered[0][0]
    for row_index, line in rendered:
        if group and len(header) + sum(len(x) + 1 for x in group) + len(line) + 1 > limit:
            yield header + "\n" + "\n".join(group), [first, row_index]
            group, first = [], row_index
        if not group:
            first = row_index
        group.append(line)
    yield header + "\n" + "\n".join(group), [first, rendered[-1][0] + 1]


def nearby_table_text(page, bbox):
    """같은 페이지의 인접 원문을 함께 검색. 캡션/각주라고 확정하거나 숫자를 해석하지 않음."""
    before, after = [], []
    for block in page.get_text("dict", sort=True)["blocks"]:
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            box = line["bbox"]
            if box[2] <= bbox[0] or box[0] >= bbox[2]:
                continue
            text = "".join(span["text"] for span in line["spans"]).strip()
            if not text:
                continue
            if 0 <= bbox[1] - box[3] <= 100:
                before.append((box[1], text))
            elif 0 <= box[1] - bbox[3] <= 60:
                after.append((box[1], text))
    return "\n".join(text for _, text in sorted(before)[-2:] + sorted(after)[:2])


def extract_document(path, relative, sha256, meta, chunk_chars=1200, chunk_overlap=180):
    try:
        try:
            import pymupdf as fitz
        except ImportError:
            import fitz
    except ImportError as exc:
        raise IndexingError("PyMuPDF가 필요합니다.") from exc
    chunks, issues = [], []
    doc_id = digest({"source": relative, "sha256": sha256})
    current_heading = ""

    def emit(page_no, kind, text, location, quality, table=None):
        heading = location.get("page_heading", "")
        source_meta = {
            **meta,
            "source": relative,
            "doc_name": Path(relative).name,
            "source_sha256": sha256,
            "source_document_id": doc_id,
            "page": page_no,
            "page_basis": "PDF_1_BASED",
            "type": kind,
            "quality_status": quality,
            "clause": location.get("clause", ""),
            "page_heading": heading,
        }
        chunk_id = digest({
            "document": doc_id,
            "metadata": meta,
            "page": page_no,
            "type": kind,
            "location": location,
            "text": text,
            "pipeline": PIPELINE_VERSION,
        })
        record = {
            "chunk_id": chunk_id,
            "content": text,
            "metadata": source_meta,
            "document_metadata": meta,
            "structural_location": location,
        }
        if table is not None:
            record["table"] = table
        chunks.append(record)

    with fitz.open(path) as document:
        if not document.is_pdf or document.needs_pass:
            raise IndexingError(f"암호화되었거나 PDF가 아닌 파일: {relative}")
        for page_index in range(len(document)):
            page = document[page_index]
            page_no = page_index + 1
            page_text = page.get_text("text", sort=True).strip()
            flags = []
            if not page_text:
                code = "OCR_REQUIRED" if page.get_images() or page.get_drawings() else "EMPTY_PAGE"
                issues.append(issue(code, page_no, "추출 가능한 텍스트 없음; 원문 대조 필요"))
                continue
            current_heading = _detect_heading(page_text, current_heading)
            image_area = max((fitz.Rect(info["bbox"]).get_area() for info in page.get_image_info()), default=0)
            if image_area > page.rect.get_area() * .55 and len(page_text) < 80:
                flags.append("POSSIBLE_SCAN")
                issues.append(issue("OCR_REQUIRED", page_no, "큰 이미지와 소량 텍스트; 스캔 페이지 의심"))
            if "\ufffd" in page_text:
                flags.append("INVALID_TEXT_ENCODING")
                issues.append(issue("INVALID_TEXT_ENCODING", page_no, "대체 문자 발견"))
            rectangles = []
            try:
                tables = page.find_tables().tables
                for table_index, table in enumerate(tables):
                    payload = table_payload(table)
                    payload["nearby_text"] = nearby_table_text(page, payload["bbox"])
                    ambiguous = (
                        any(cell is None for row in payload["rows"] for cell in row)
                        or any(cell is None for row in payload["cell_bboxes"] for cell in row)
                    )
                    if ambiguous:
                        issues.append(issue("TABLE_REVIEW_REQUIRED", page_no, f"표 {table_index + 1}: 누락/병합 셀, 임의 보간하지 않음"))
                    # 추출된 표를 텍스트 청크에 다시 넣지 않되, 표 외부 캡션·주석은 보존.
                    rectangles.append(payload["bbox"])
                    if payload["header"]["external"]:
                        rectangles.append(payload["header"]["bbox"])
                    heading_prefix = (
                        f"[{current_heading}]\n"
                        if current_heading and current_heading not in payload["nearby_text"]
                        else ""
                    )
                    context = heading_prefix + (
                        "표 주변 원문 (관계 검수 전):\n" + payload["nearby_text"] + "\n\n"
                        if payload["nearby_text"] else ""
                    )
                    for part_index, (text, row_range) in enumerate(table_parts(payload, max(200, chunk_chars - len(context)))):
                        text = context + text
                        quality = "REVIEW_REQUIRED" if ambiguous or flags or len(text) > chunk_chars else "EXTRACTED_UNREVIEWED"
                        if len(text) > chunk_chars:
                            issues.append(issue("TABLE_ROW_TOO_LONG", page_no, f"표 {table_index + 1}: 단일 행 길이 초과"))
                        subset = {
                            **payload,
                            "rows": payload["rows"][row_range[0]:row_range[1]],
                            "cell_bboxes": payload["cell_bboxes"][row_range[0]:row_range[1]],
                            "row_range_0_based_end_exclusive": row_range,
                            "full_row_count": len(payload["rows"]),
                        }
                        emit(
                            page_no,
                            "table",
                            text,
                            {
                                "table_index": table_index,
                                "part_index": part_index,
                                "bbox": payload["bbox"],
                                "row_range": row_range,
                                "page_heading": current_heading,
                            },
                            quality,
                            subset,
                        )
            except Exception as exc:
                # 표의 일부가 추출됐어도 실패한 페이지 전체를 검토 대상으로 표시한다.
                flags.append("TABLE_EXTRACTION_FAILED")
                issues.append(issue("TABLE_EXTRACTION_FAILED", page_no, f"{type(exc).__name__}: {exc}"))
            lines = []
            for block in page.get_text("dict", sort=True)["blocks"]:
                if block.get("type") != 0:
                    continue
                block_lines = []
                for line in block.get("lines", []):
                    # span 단위로 표를 제외해 같은 block의 본문까지 버리지 않도록 한다.
                    spans = [span["text"] for span in line["spans"] if not overlaps_center(span["bbox"], rectangles)]
                    if spans:
                        block_lines.append("".join(spans))
                if block_lines:
                    lines.append("\n".join(block_lines))
            content = "\n\n".join(lines)
            prefix = f"[{current_heading}]\n" if current_heading else ""
            part_limit = max(200, chunk_chars - len(prefix))
            for part_index, part in enumerate(text_parts(content, part_limit, chunk_overlap)):
                part_heading = _detect_heading(part, current_heading)
                if part_heading:
                    current_heading = part_heading
                body = (
                    f"[{current_heading}]\n{part}"
                    if current_heading and current_heading not in part[:120]
                    else part
                )
                clause = re.search(
                    r"(?m)^\s*((?:\d+\.)*\d+(?:\.\d+)*|(?:Regulation|Article|규칙|제)\s*\d+[^\n]{0,35})\s",
                    part,
                )
                emit(
                    page_no,
                    "text",
                    body,
                    {
                        "part_index": part_index,
                        "clause": clause.group(1).strip() if clause else "",
                        "clause_basis": "TEXT_PATTERN_HINT" if clause else "UNKNOWN",
                        "page_heading": current_heading,
                    },
                    "REVIEW_REQUIRED" if flags else "EXTRACTED_UNREVIEWED",
                )
            if flags:
                for record in chunks:
                    if record["metadata"]["page"] == page_no:
                        record["metadata"]["quality_status"] = "REVIEW_REQUIRED"
    if file_hash(path) != sha256:
        raise IndexingError(f"처리 중 PDF가 변경되었습니다: {relative}")
    if not chunks:
        raise IndexingError(f"추출 청크가 없습니다: {relative}; OCR/파일 상태 확인 필요")
    return chunks, issues


def stream_records(path):
    with Path(path).open(encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                yield json.loads(line)


def write_sparse(chunks_path, db_path):
    """pickle 없이 검색 가능한 BM25 통계/역색인을 저장한다."""
    temporary = Path(db_path).with_suffix(".building.sqlite3")
    temporary.unlink(missing_ok=True)
    # Connection 컨텍스트는 트랜잭션만 관리하므로 연결도 명시적으로 닫는다.
    # Commit/rollback first, then close the handle before replacing on Windows.
    with closing(sqlite3.connect(temporary)) as conn, conn:
        conn.executescript("""
            PRAGMA journal_mode=DELETE;
            CREATE TABLE docs(chunk_id TEXT PRIMARY KEY, length INTEGER NOT NULL);
            CREATE TABLE postings(term TEXT NOT NULL, chunk_id TEXT NOT NULL, tf INTEGER NOT NULL, PRIMARY KEY(term, chunk_id));
            CREATE TABLE terms(term TEXT PRIMARY KEY, df INTEGER NOT NULL);
            CREATE TABLE info(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)
        count, total_length = 0, 0
        for record in stream_records(chunks_path):
            tokens = tokenize(record["content"])
            frequencies = Counter(tokens)
            conn.execute("INSERT INTO docs VALUES (?,?)", (record["chunk_id"], len(tokens)))
            conn.executemany(
                "INSERT INTO postings VALUES (?,?,?)",
                [(term, record["chunk_id"], n) for term, n in frequencies.items()],
            )
            count += 1
            total_length += len(tokens)
        conn.execute("INSERT INTO terms SELECT term, COUNT(*) FROM postings GROUP BY term")
        conn.executemany(
            "INSERT INTO info VALUES (?,?)",
            [
                ("count", str(count)),
                ("average_length", str(total_length / max(count, 1))),
                ("tokenizer_version", TOKENIZER_VERSION),
                ("formula", "BM25-positive-IDF;k1=1.5;b=0.75"),
            ],
        )
    os.replace(temporary, db_path)
    sync_directory(Path(db_path).parent)


class BM25Index:
    """검색기용 안전한 SQLite 역색인. 외부 객체 역직렬화/모델 다운로드가 없다."""

    def __init__(self, path):
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        self.conn = sqlite3.connect(uri, uri=True)
        self.conn.execute("PRAGMA query_only=ON")
        info = dict(self.conn.execute("SELECT key, value FROM info"))
        if info["tokenizer_version"] != TOKENIZER_VERSION:
            self.close()
            raise IndexingError("BM25 토크나이저 버전 불일치")
        self.count = int(info["count"])
        self.average_length = float(info["average_length"])

    def close(self):
        self.conn.close()

    def search(self, query, top_k=10):
        if not isinstance(query, str) or len(query) > 10000 or not 1 <= top_k <= 1000:
            raise ValueError("검색어/검색 개수 범위 확인 필요")
        scores = {}
        for term in set(tokenize(query)):
            found = self.conn.execute("SELECT df FROM terms WHERE term=?", (term,)).fetchone()
            if not found:
                continue
            idf = math.log(1 + (self.count - found[0] + .5) / (found[0] + .5))
            rows = self.conn.execute(
                "SELECT p.chunk_id, p.tf, d.length FROM postings p JOIN docs d USING(chunk_id) WHERE term=?",
                (term,),
            )
            for chunk_id, tf, length in rows:
                norm = 1.5 * (1 - .75 + .75 * length / max(self.average_length, 1))
                scores[chunk_id] = scores.get(chunk_id, 0) + idf * tf * 2.5 / (tf + norm)
        return [
            {"chunk_id": key, "score": score}
            for key, score in sorted(scores.items(), key=lambda x: (-x[1], x[0]))[:top_k]
        ]


def model_fingerprint(path):
    path = Path(path).resolve()
    if not path.is_dir() or not (path / "config.json").is_file():
        raise IndexingError("--model-path에 반입한 BGE-M3 모델 폴더(config.json 포함)를 지정하세요.")
    config = json.loads((path / "config.json").read_text(encoding="utf-8"))
    if config.get("hidden_size") != 1024 or config.get("model_type") != "xlm-roberta":
        raise IndexingError("BGE-M3 구성과 맞지 않습니다: xlm-roberta / hidden_size=1024 필요")
    modules_path = path / "modules.json"
    pooling_path = path / "1_Pooling" / "config.json"
    if not modules_path.is_file() or not pooling_path.is_file():
        raise IndexingError("BGE-M3의 modules.json과 1_Pooling/config.json도 반입해야 합니다. 기본 mean pooling으로 대체하지 않습니다.")
    modules = json.loads(modules_path.read_text(encoding="utf-8"))
    expected = [
        (0, "", "sentence_transformers.models.Transformer"),
        (1, "1_Pooling", "sentence_transformers.models.Pooling"),
        (2, "2_Normalize", "sentence_transformers.models.Normalize"),
    ]
    if not isinstance(modules, list) or any(not isinstance(item, dict) for item in modules):
        raise IndexingError("BGE-M3 modules.json 형식 오류")
    if [(item.get("idx"), item.get("path"), item.get("type")) for item in modules] != expected:
        raise IndexingError("BGE-M3 공식 Transformer/CLS Pooling/Normalize 구성과 다릅니다.")
    pooling = json.loads(pooling_path.read_text(encoding="utf-8"))
    if (
        pooling.get("word_embedding_dimension") != 1024
        or pooling.get("pooling_mode_cls_token") is not True
        or any(value for key, value in pooling.items() if key.startswith("pooling_mode_") and key != "pooling_mode_cls_token")
    ):
        raise IndexingError("BGE-M3는 1024차원 CLS pooling이 필요합니다. 다른 pooling을 허용하지 않습니다.")
    files = sorted(p for p in path.rglob("*") if p.is_file() and ".cache" not in p.parts and ".git" not in p.parts)
    if not any(p.suffix in (".safetensors", ".bin") for p in files):
        raise IndexingError("모델 가중치 파일이 없습니다.")
    return path, digest([{"file": p.relative_to(path).as_posix(), "sha256": file_hash(p)} for p in files])


class OfflineBGEEmbedder:
    def __init__(self, path, device="cpu", batch_size=8):
        # 백엔드 import 전에 모델 다운로드와 텔레메트리를 차단한다.
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["TRANSFORMERS_OFFLINE"] = "1"
        os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
        from sentence_transformers import SentenceTransformer
        self.model = SentenceTransformer(
            str(Path(path).resolve()),
            device=device,
            local_files_only=True,
            trust_remote_code=False,
        )
        if self.model.get_sentence_embedding_dimension() != 1024:
            raise IndexingError("BGE-M3 임베딩 차원이 1024가 아닙니다.")
        self.batch_size = batch_size

    def encode(self, texts):
        limit = self.model.max_seq_length
        for text in texts:
            # 저장/질의 모두 무접두사 dense embedding. 묵시적 토큰 잘림을 허용하지 않는다.
            encoded = self.model.tokenizer(text, truncation=False, add_special_tokens=True)
            if len(encoded["input_ids"]) > limit:
                raise IndexingError(f"임베딩 토큰 길이 초과 ({limit}); --chunk-chars를 줄이거나 표를 검수하세요.")
        return self.model.encode(
            texts,
            batch_size=self.batch_size,
            normalize_embeddings=True,
            prompt="",
            convert_to_numpy=True,
            show_progress_bar=False,
        ).tolist()


def open_collection(generation, *, create=False):
    os.environ["ANONYMIZED_TELEMETRY"] = "False"
    import chromadb
    from chromadb.config import Settings
    path = Path(generation) / "chroma"
    if not create and not (path / "chroma.sqlite3").is_file():
        raise IndexingError("Chroma 인덱스 파일이 없습니다.")
    client = chromadb.PersistentClient(path=str(path), settings=Settings(anonymized_telemetry=False))
    if create:
        collection = client.get_or_create_collection(
            name=COLLECTION_NAME,
            embedding_function=None,
            metadata={"hnsw:space": "cosine", "schema_version": SCHEMA_VERSION},
        )
    else:
        collection = client.get_collection(name=COLLECTION_NAME, embedding_function=None)
    return client, collection


def record_batches(path, size):
    batch = []
    for record in stream_records(path):
        batch.append(record)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


def validate_vectors(vectors, count, dimension=1024):
    if len(vectors) != count:
        raise IndexingError("임베딩 개수 불일치")
    for vector in vectors:
        if len(vector) != dimension or not all(math.isfinite(float(v)) for v in vector):
            raise IndexingError("임베딩 차원/유한값 검증 실패")
        norm = math.sqrt(sum(float(v) ** 2 for v in vector))
        if not .99 <= norm <= 1.01:
            raise IndexingError("정규화 임베딩이 아닙니다.")


def vector_hash(vector):
    return hashlib.sha256(vector_bytes(vector)).hexdigest()


def vector_bytes(vector):
    return struct.pack(f"<{len(vector)}f", *map(float, vector))


def has_vector_reference(ledger):
    return any(column[1] == "reference_f32" for column in ledger.execute("PRAGMA table_info(vectors)"))


def vector_matches(vector, entry):
    if entry is None:
        return False
    checksum, reference = entry
    stored = vector_bytes(vector)
    if reference is not None and (
        len(reference) != len(stored) or hashlib.sha256(reference).hexdigest() != checksum
    ):
        return False
    if hashlib.sha256(stored).hexdigest() == checksum:
        return True
    if reference is None:
        return False
    # 허용 오차는 기록된 모델 출력과 Chroma 재조회 값의 성분별 비교에만 적용한다.
    return all(
        math.isclose(actual, expected, rel_tol=1e-5, abs_tol=1e-7)
        for (actual,), (expected,) in zip(struct.iter_unpack("<f", stored), struct.iter_unpack("<f", reference))
    )


def validate_generation(generation, manifest, collection=None):
    generation = Path(generation)
    for name, sha in manifest["artifact_sha256"].items():
        if file_hash(generation / name) != sha:
            raise IndexingError(f"인덱스 파일 체크섬 불일치: {name}")
    sparse = BM25Index(generation / "bm25.sqlite3")
    ledger = None
    ids = set()
    try:
        integrity = sparse.conn.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise IndexingError("BM25 SQLite 무결성 오류")
        if collection is not None and collection.count() != manifest["chunk_count"]:
            raise IndexingError("Chroma 청크 개수 불일치")
        if collection is not None:
            ledger = sqlite3.connect((generation / "vectors.sqlite3").resolve().as_uri() + "?mode=ro", uri=True)
            if ledger.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise IndexingError("임베딩 체크섬 DB 무결성 오류")
            if ledger.execute("SELECT COUNT(*) FROM vectors").fetchone()[0] != manifest["chunk_count"]:
                raise IndexingError("임베딩 체크섬 개수 불일치")
            reference_column = "reference_f32" if has_vector_reference(ledger) else "NULL"
            read_vector_entry = f"SELECT sha256, {reference_column} FROM vectors WHERE chunk_id=?"
        for batch in record_batches(generation / "chunks.jsonl", 128):
            for record in batch:
                chunk_id = record["chunk_id"]
                if chunk_id in ids or not record["content"].strip():
                    raise IndexingError("중복 ID 또는 빈 청크")
                ids.add(chunk_id)
                row = sparse.conn.execute("SELECT length FROM docs WHERE chunk_id=?", (chunk_id,)).fetchone()
                if row is None or row[0] != len(tokenize(record["content"])):
                    raise IndexingError("BM25/청크 ID 또는 토큰 수 불일치")
            if collection is not None:
                found = collection.get(ids=[r["chunk_id"] for r in batch], include=["documents", "metadatas", "embeddings"])
                returned = {chunk_id: i for i, chunk_id in enumerate(found["ids"])}
                for record in batch:
                    if record["chunk_id"] not in returned:
                        raise IndexingError("Chroma ID 누락")
                    i = returned[record["chunk_id"]]
                    if found["documents"][i] != record["content"] or found["metadatas"][i] != record["metadata"]:
                        raise IndexingError("Chroma 본문/메타데이터 불일치")
                    entry = ledger.execute(read_vector_entry, (record["chunk_id"],)).fetchone()
                    if not vector_matches(found["embeddings"][i], entry):
                        raise IndexingError(f"Chroma 임베딩 검증 불일치: chunk_id={record['chunk_id']}")
                validate_vectors(found["embeddings"], len(batch))
        if len(ids) != manifest["chunk_count"] or sparse.count != len(ids):
            raise IndexingError("검색 인덱스와 청크 개수 불일치")
    finally:
        sparse.close()
        if ledger is not None:
            ledger.close()


def load_active_index(index_dir="data/rule_index", verify=True):
    """RAG 연결 규약: 포인터를 한번 읽어 동일 세대 경로와 manifest를 반환.

    반환값: (Path generation, dict manifest). 모델 fingerprint/dimension/tokenizer를
    검색기에 맞춘 뒤 open_collection(generation), BM25Index(...), chunks.jsonl을 사용.
    query_texts 대신 동일 모델의 query_embeddings를 보내야 한다.
    검수 전 청크/폐지 문서의 검색 결과에는 원문 확인 상태를 표시해야 한다.
    """
    root = Path(index_dir).resolve()
    pointer = json.loads((root / "active.json").read_text(encoding="utf-8"))
    identity = pointer.get("generation_id", "")
    if not re.fullmatch(r"[0-9a-f]{64}", identity):
        raise IndexingError("잘못된 인덱스 세대 ID")
    generation = root / "generations" / identity
    if file_hash(generation / "manifest.json") != pointer["manifest_sha256"]:
        raise IndexingError("활성 인덱스 manifest 체크섬 불일치")
    manifest = json.loads((generation / "manifest.json").read_text(encoding="utf-8"))
    if manifest["status"] != "READY" or manifest["schema_version"] != SCHEMA_VERSION or manifest["generation_id"] != identity:
        raise IndexingError("활성 인덱스 상태/버전 오류")
    if verify:
        _, collection = open_collection(generation)
        validate_generation(generation, manifest, collection)
    return generation, manifest


def run_offline_pdf_indexing(
    pdf_dir="data/raw_pdfs",
    chroma_path=None,
    *,
    index_dir="data/rule_index",
    model_path=None,
    device="cpu",
    batch_size=8,
    chunk_chars=1200,
    chunk_overlap=180,
    metadata_path=None,
    parse_only=False,
    allow_review_required=False,
):
    """chroma_path는 기존 호출 호환을 위한 인덱스 루트 별칭. 기존 컬렉션은 건드리지 않음."""
    if chroma_path is not None:
        index_dir = chroma_path
    if (
        not 1 <= batch_size <= 128
        or not 200 <= chunk_chars <= 5000
        or isinstance(chunk_overlap, bool)
        or not 0 <= chunk_overlap <= 500
        or chunk_overlap >= chunk_chars
        or device not in ("cpu", "cuda")
    ):
        raise IndexingError("batch-size(1~128), chunk-chars(200~5000), chunk-overlap(0~500), device(cpu/cuda) 범위 오류")
    root, files = discover_pdfs(pdf_dir)
    relatives = [p.relative_to(root).as_posix() for p in files]
    metadata = read_metadata(metadata_path, relatives)
    versions = package_versions(parse_only)
    model_info = None
    if not parse_only:
        if not model_path:
            raise IndexingError("오프라인 BGE-M3 모델의 --model-path가 필요합니다.")
        model_path, model_sha = model_fingerprint(model_path)
        model_info = {
            "declared_model": "BAAI/bge-m3",
            "files_sha256": model_sha,
            "dimension": 1024,
            "pooling": "CLS",
            "normalized": True,
            "document_prompt": "",
            "query_prompt": "",
        }
    inventory = [
        {"source": relative, "sha256": file_hash(path), "metadata": metadata[relative]}
        for path, relative in zip(files, relatives)
    ]
    settings = {
        "pipeline_version": PIPELINE_VERSION,
        "chunk_chars": chunk_chars,
        "chunk_overlap": chunk_overlap,
        "tokenizer_version": TOKENIZER_VERSION,
        "allow_review_required": allow_review_required,
        "device": device,
        "parse_only": parse_only,
    }
    identity = digest({"documents": inventory, "settings": settings, "model": model_info, "packages": versions})
    index_root = Path(index_dir).resolve()
    if index_root == root or index_root.is_relative_to(root):
        raise IndexingError("인덱스 폴더를 PDF 입력 폴더 밖에 지정하세요.")

    def confirm_inputs():
        _, latest_files = discover_pdfs(root)
        if [p.relative_to(root).as_posix() for p in latest_files] != relatives or any(
            file_hash(p) != i["sha256"] for p, i in zip(files, inventory)
        ):
            raise IndexingError("처리 중 PDF 목록/내용 변경 감지")
        if read_metadata(metadata_path, relatives) != metadata:
            raise IndexingError("처리 중 메타데이터 변경 감지")
        if model_info and model_fingerprint(model_path)[1] != model_info["files_sha256"]:
            raise IndexingError("처리 중 모델 파일 변경 감지")

    with build_lock(index_root):
        generation = index_root / ("previews" if parse_only else "generations") / identity
        generation.mkdir(parents=True, exist_ok=True)
        manifest_path = generation / "manifest.json"
        if manifest_path.exists():
            prior = json.loads(manifest_path.read_text(encoding="utf-8"))
            if prior["status"] in ("READY", "PARSED_ONLY"):
                _, collection = (None, None) if parse_only else open_collection(generation)
                validate_generation(generation, prior, collection)
                confirm_inputs()
                if not parse_only:
                    atomic_json(
                        index_root / "active.json",
                        {
                            "generation_id": identity,
                            "manifest_sha256": file_hash(manifest_path),
                            "activated_at": utc_now(),
                        },
                    )
                LOGGER.info("동일 입력 인덱스 검증 완료: %s", generation)
                return {**prior, "path": str(generation), "reused": True}
        atomic_json(generation / "state.json", {"status": "PARSING", "started_at": utc_now()})
        chunks_path = generation / "chunks.jsonl"
        temporary = generation / "chunks.building.jsonl"
        counts, quality_issues, failures, documents = Counter(), [], [], []
        try:
            with temporary.open("w", encoding="utf-8", newline="\n") as stream:
                for n, (path, item) in enumerate(zip(files, inventory), 1):
                    LOGGER.info("[%d/%d] %s", n, len(files), item["source"])
                    try:
                        records, issues = extract_document(
                            path, item["source"], item["sha256"], item["metadata"], chunk_chars, chunk_overlap
                        )
                        for record in records:
                            stream.write(canonical(record) + "\n")
                            counts[record["metadata"]["type"]] += 1
                        quality_issues.extend({"source": item["source"], **entry} for entry in issues)
                        documents.append({**item, "chunk_count": len(records), "quality_issues": len(issues)})
                    except Exception as exc:
                        failures.append({"source": item["source"], "error": f"{type(exc).__name__}: {exc}"})
                stream.flush()
                os.fsync(stream.fileno())
            atomic_json(generation / "quality.json", {"issues": quality_issues, "failures": failures})
            if failures:
                raise IndexingError(f"PDF {len(failures)}개 처리 실패. quality.json 확인; 활성 인덱스 유지.")
            os.replace(temporary, chunks_path)
            write_sparse(chunks_path, generation / "bm25.sqlite3")
            blockers = [i for i in quality_issues if i["code"] != "EMPTY_PAGE"]
            manifest = {
                "schema_version": SCHEMA_VERSION,
                "generation_id": identity,
                "status": "PARSED_ONLY" if parse_only else "BUILDING",
                "created_at": utc_now(),
                "settings": settings,
                "packages": versions,
                "model": model_info,
                "collection": COLLECTION_NAME,
                "chunk_count": sum(counts.values()),
                "chunk_types": dict(counts),
                "documents": documents,
                "quality_status": "REVIEW_REQUIRED" if blockers else "EXTRACTED_UNREVIEWED",
                "quality_issue_count": len(quality_issues),
                "artifact_sha256": {
                    name: file_hash(generation / name) for name in ("chunks.jsonl", "bm25.sqlite3", "quality.json")
                },
                "sparse": {"file": "bm25.sqlite3", "tokenizer_version": TOKENIZER_VERSION, "k1": 1.5, "b": .75},
            }
            if parse_only:
                validate_generation(generation, manifest)
            else:
                if blockers and not allow_review_required:
                    raise IndexingError(f"품질 검토 항목 {len(blockers)}개. OCR/표 검수 후 재구축하세요. 검토용 허용은 --allow-review-required.")
                atomic_json(generation / "state.json", {"status": "EMBEDDING", "updated_at": utc_now()})
                embedder = OfflineBGEEmbedder(model_path, device, batch_size)
                client, collection = open_collection(generation, create=True)
                client_limit = client.get_max_batch_size() if hasattr(client, "get_max_batch_size") else batch_size
                ledger = sqlite3.connect(generation / "vectors.sqlite3")
                try:
                    ledger.execute("PRAGMA journal_mode=DELETE")
                    ledger.execute("""CREATE TABLE IF NOT EXISTS vectors(
                        chunk_id TEXT PRIMARY KEY, sha256 TEXT NOT NULL, reference_f32 BLOB)""")
                    if not has_vector_reference(ledger):
                        ledger.execute("ALTER TABLE vectors ADD COLUMN reference_f32 BLOB")
                    ledger.commit()
                    for batch_no, records in enumerate(record_batches(chunks_path, min(batch_size, client_limit)), 1):
                        ids = [r["chunk_id"] for r in records]
                        existing = collection.get(ids=ids, include=["documents", "metadatas", "embeddings"])
                        positions = {key: i for i, key in enumerate(existing["ids"])}
                        pending = []
                        for record in records:
                            key = record["chunk_id"]
                            i = positions.get(key)
                            saved = ledger.execute("SELECT sha256, reference_f32 FROM vectors WHERE chunk_id=?", (key,)).fetchone()
                            if (
                                i is None
                                or existing["documents"][i] != record["content"]
                                or existing["metadatas"][i] != record["metadata"]
                                or not vector_matches(existing["embeddings"][i], saved)
                            ):
                                pending.append(record)
                                continue
                            if saved[1] is None:
                                # 이전 버전의 벡터는 해시가 정확히 일치할 때만 기준값으로 복원한다.
                                ledger.execute(
                                    "UPDATE vectors SET reference_f32=? WHERE chunk_id=?",
                                    (vector_bytes(existing["embeddings"][i]), key),
                                )
                        if pending:
                            texts = [r["content"] for r in pending]
                            vectors = embedder.encode(texts)
                            validate_vectors(vectors, len(pending))
                            collection.upsert(
                                ids=[r["chunk_id"] for r in pending],
                                documents=texts,
                                metadatas=[r["metadata"] for r in pending],
                                embeddings=vectors,
                            )
                            entries = []
                            for record, vector in zip(pending, vectors):
                                reference = vector_bytes(vector)
                                entries.append((record["chunk_id"], hashlib.sha256(reference).hexdigest(), reference))
                            ledger.executemany(
                                """INSERT INTO vectors(chunk_id, sha256, reference_f32) VALUES (?,?,?)
                                ON CONFLICT(chunk_id) DO UPDATE SET sha256=excluded.sha256,
                                reference_f32=excluded.reference_f32""",
                                entries,
                            )
                        ledger.commit()
                        reused = len(records) - len(pending)
                        LOGGER.info("임베딩 배치 %d (%d 청크, %d개 재사용)", batch_no, len(records), reused)
                finally:
                    ledger.close()
                manifest["artifact_sha256"]["vectors.sqlite3"] = file_hash(generation / "vectors.sqlite3")
                validate_generation(generation, manifest, collection)
                manifest["status"] = "READY"
            # 처리 후 파일 목록/내용/메타데이터도 다시 확인: 도중 추가/삭제/수정 금지.
            confirm_inputs()
            atomic_json(manifest_path, manifest)
            atomic_json(generation / "state.json", {"status": manifest["status"], "finished_at": utc_now()})
            if not parse_only:
                atomic_json(
                    index_root / "active.json",
                    {
                        "generation_id": identity,
                        "manifest_sha256": file_hash(manifest_path),
                        "activated_at": utc_now(),
                    },
                )
            LOGGER.info("%s: %d개 청크, 품질=%s, %s", manifest["status"], manifest["chunk_count"], manifest["quality_status"], generation)
            return {**manifest, "path": str(generation), "reused": False}
        except BaseException as exc:
            atomic_json(
                generation / "state.json",
                {"status": "FAILED", "updated_at": utc_now(), "error": f"{type(exc).__name__}: {exc}"},
            )
            raise


def main(argv=None):
    parser = argparse.ArgumentParser(description="오프라인 해사 규정 PDF 인덱스 구축/검증")
    parser.add_argument("--pdf-dir", default="data/raw_pdfs")
    parser.add_argument("--index-dir", default="data/rule_index")
    parser.add_argument("--model-path", default=os.getenv("MARITIME_EMBED_MODEL"))
    parser.add_argument("--device", choices=["cpu", "cuda"], default="cpu")
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument("--chunk-chars", type=int, default=1200)
    parser.add_argument("--chunk-overlap", type=int, default=180)
    parser.add_argument("--metadata")
    parser.add_argument("--parse-only", action="store_true")
    parser.add_argument("--allow-review-required", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--write-metadata-template", metavar="PATH")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        if args.check:
            path, manifest = load_active_index(args.index_dir)
            print(canonical({
                "status": "VALIDATED",
                "generation": str(path),
                "chunk_count": manifest["chunk_count"],
                "quality_status": manifest["quality_status"],
            }))
        elif args.write_metadata_template:
            root, files = discover_pdfs(args.pdf_dir)
            target = Path(args.write_metadata_template)
            if target.exists():
                raise IndexingError("메타데이터 템플릿 대상이 이미 있습니다. 덮어쓰지 않습니다.")
            target.parent.mkdir(parents=True, exist_ok=True)
            data = {
                "documents": {
                    p.relative_to(root).as_posix(): {
                        "issuing_authority": "",
                        "document_id": "",
                        "title": p.stem,
                        "edition": "",
                        "effective_date": "",
                        "document_status": "UNVERIFIED",
                        "reviewed_by": "",
                        "reviewed_on": "",
                    }
                    for p in files
                }
            }
            with target.open("x", encoding="utf-8") as stream:
                stream.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            print(f"메타데이터 템플릿 생성: {target}")
        else:
            result = run_offline_pdf_indexing(
                args.pdf_dir,
                index_dir=args.index_dir,
                model_path=args.model_path,
                device=args.device,
                batch_size=args.batch_size,
                chunk_chars=args.chunk_chars,
                chunk_overlap=args.chunk_overlap,
                metadata_path=args.metadata,
                parse_only=args.parse_only,
                allow_review_required=args.allow_review_required,
            )
            print(canonical({key: result[key] for key in ("status", "path", "chunk_count", "chunk_types", "quality_status", "reused")}))
        return 0
    except KeyboardInterrupt:
        LOGGER.error("사용자 중단. 기존 활성 인덱스는 유지합니다.")
        return 130
    except Exception as exc:
        LOGGER.error("%s: %s", type(exc).__name__, exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())

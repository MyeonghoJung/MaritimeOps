"""Present saved retrieval results by document and physical PDF page."""

import hashlib
import re
import threading
import unicodedata
from functools import lru_cache
from pathlib import Path, PurePosixPath

from fastapi import HTTPException


def _fitz():
    try:
        import pymupdf as fitz
    except ImportError:
        import fitz
    return fitz


def physical_page(value):
    raw = str(value).strip()
    return int(raw) if re.fullmatch(r"[0-9]{1,9}", raw) and int(raw) > 0 else None


def document_groups(hits):
    documents = {}
    for ref, hit in enumerate(hits, 1):
        source = str(hit.get("source") or "").replace("\\", "/")
        digest = str(hit.get("source_sha256") or "").lower()
        if re.fullmatch(r"[0-9a-f]{64}", digest):
            key = ("file", digest)
        elif source and source != "문서명 미제공":
            key = ("path", str(PurePosixPath(source)), hit.get("edition") or "")
        else:
            key = ("unknown", ref)
        source = source or "문서명 미제공"
        doc = documents.setdefault(key, {
            "source": source, "edition": hit.get("edition") or "",
            "digest": digest, "paths": [], "pages": {},
        })
        if source not in doc["paths"]:
            doc["paths"].append(source)
        doc["pages"].setdefault(physical_page(hit.get("page")), []).append(ref)
    result = []
    for doc in documents.values():
        pages = doc["pages"]
        ordered = sorted(pages, key=lambda p: (p is None, p or 0))
        result.append({**doc, "pages": [{"page": p, "refs": pages[p]} for p in ordered]})
    return result


def locate(hits, ref):
    if not 1 <= ref <= len(hits):
        raise KeyError(ref)
    for doc in document_groups(hits):
        for page in doc["pages"]:
            if ref in page["refs"]:
                return doc, page
    raise KeyError(ref)


def file_stamp(path):
    s = path.stat()
    return s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_dev, s.st_ino


@lru_cache(maxsize=128)
def file_digest(path, stamp):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    if file_stamp(path) != stamp:
        raise HTTPException(409, "확인하는 동안 원본 PDF가 변경되었습니다. 다시 열어 주세요.")
    return digest.hexdigest()


def resolve_pdf(root, doc, digest):
    root = Path(root).resolve()
    changed = False
    for source in doc["paths"]:
        path = (root / source).resolve()
        if not path.is_relative_to(root) or path.suffix.lower() != ".pdf" or not path.is_file():
            continue
        stamp = file_stamp(path)
        if not digest or file_digest(path, stamp) == digest.lower():
            return path, stamp
        changed = True
    if changed:
        raise HTTPException(409, "현재 PDF와 검색할 때 사용한 PDF의 판본이 다릅니다.")
    raise HTTPException(404, "검색할 때 사용한 원본 PDF를 찾을 수 없습니다.")


_pdf_lock = threading.Lock()


@lru_cache(maxsize=48)
def page_text(path, stamp, page):
    fitz = _fitz()

    with _pdf_lock, fitz.open(path) as pdf:
        if pdf.needs_pass:
            raise ValueError("원본 PDF가 암호화되어 있습니다.")
        if not page or page < 1 or page > len(pdf):
            raise ValueError("기록된 쪽 번호가 원본 PDF의 범위를 벗어납니다.")
        text = pdf[page - 1].get_text("text", sort=True).strip()
    if file_stamp(path) != stamp:
        raise ValueError("확인하는 동안 원본 PDF가 변경되었습니다. 다시 열어 주세요.")
    return unicodedata.normalize("NFC", text)


def page_image(path, stamp, number):
    fitz = _fitz()

    with _pdf_lock, fitz.open(path) as pdf:
        if pdf.needs_pass or not number or number < 1 or number > len(pdf):
            raise ValueError("원본 PDF에서 해당 쪽을 열 수 없습니다.")
        page = pdf[number - 1]
        scale = min(2, 1500 / max(page.rect.width, page.rect.height, 1))
        png = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False).tobytes("png")
    if file_stamp(path) != stamp:
        raise ValueError("확인하는 동안 원본 PDF가 변경되었습니다. 다시 열어 주세요.")
    return png


def normalized(text):
    return " ".join(unicodedata.normalize("NFC", text).split())


def saved_fragments(hits, refs):
    fragments = {}
    for ref in refs:
        value = str(hits[ref - 1].get("content") or "").strip()
        key = normalized(value)
        if key:
            fragments.setdefault(key, {"text": value, "refs": []})["refs"].append(ref)
    return fragments


def index_view(hits, doc, page, reason):
    fragments = saved_fragments(hits, page["refs"])
    # A copied excerpt with conflicting page labels cannot establish a page's text.
    other_pages = {}
    for other in doc["pages"]:
        if other["page"] == page["page"]:
            continue
        for key in saved_fragments(hits, other["refs"]):
            if key in fragments:
                other_pages.setdefault(key, []).append(other["page"])
    return {
        "mode": "index", "page": page["page"], "notice": reason, "pdf": False,
        "fragments": [v for k, v in fragments.items() if k not in other_pages],
        "ambiguous": [{"refs": fragments[k]["refs"], "other_pages": pages}
                      for k, pages in other_pages.items()],
    }


def marked_page(text, fragments):
    # Keep the exact PDF text, including whitespace. Mark spans only when found on this page.
    offsets = {}
    for fragment in fragments.values():
        def find(phrase):
            pattern = r"\s+".join(re.escape(word) for word in phrase.split())
            return [(m.start(), m.end()) for m in re.finditer(pattern, text)] if pattern else []

        phrase = unicodedata.normalize("NFC", fragment["text"])
        matches = find(phrase)
        if not matches:
            for line in phrase.splitlines():
                if "|" not in line and len(line.strip()) >= 16:
                    matches.extend(find(line))
        for start, end in set(matches):
            for pos, delta in ((start, 1), (end, -1)):
                changes = offsets.setdefault(pos, {})
                for ref in fragment["refs"]:
                    changes[ref] = changes.get(ref, 0) + delta
    active, result = {}, []
    last = 0
    for pos in sorted({*offsets, len(text)}):
        if pos > last:
            result.append({"text": text[last:pos], "refs": sorted(active)})
        for ref, delta in offsets.get(pos, {}).items():
            active[ref] = active.get(ref, 0) + delta
            if not active[ref]:
                del active[ref]
        last = pos
    return result


def read_page(root, hits, ref):
    doc, page = locate(hits, ref)
    number = page["page"]
    if number is None:
        return index_view(hits, doc, page, "검색 기록에 PDF 쪽 번호가 없습니다.")
    digest = hits[ref - 1].get("source_sha256") or ""
    try:
        path, stamp = resolve_pdf(root, doc, digest)
        text = page_text(path, stamp, number)
    except HTTPException as exc:
        return index_view(hits, doc, page, exc.detail)
    except ImportError:
        return index_view(hits, doc, page, "원본 쪽을 읽으려면 기존 PDF 추출 환경의 PyMuPDF가 필요합니다.")
    except ValueError as exc:
        return index_view(hits, doc, page, str(exc))
    except (OSError, RuntimeError):
        return index_view(hits, doc, page, "원본 PDF의 해당 쪽을 읽을 수 없습니다.")
    return {
        "mode": "pdf", "pdf": True, "page": number,
        "notice": "" if digest else "검색 당시 판본 정보가 없어 현재 같은 경로의 PDF를 표시합니다.",
        "segments": marked_page(text, saved_fragments(hits, page["refs"])),
    }

r"""활성 규정 인덱스에서 특정 PDF만 GPU 재임베딩 없이 빠르게 제거하는 도구.

설치 위치: 프로젝트 루트 (예: C:\capston\remove_pdf_from_index.py)

동작 방식:
  1. 현재 active.json이 가리키는 READY 세대에서 지정한 PDF의 청크·품질 기록만 제외.
  2. 나머지 PDF의 청크와 기존 임베딩 벡터(vectors.sqlite3 / Chroma)를 그대로 재사용해
     새 세대(generations/<new_id>)를 구축하고 BM25를 재작성.
  3. ingest_pdfs.validate_generation()으로 체크섬·BM25·Chroma·벡터를 전수 검증한 뒤
     통과한 경우에만 active.json을 원자적으로 교체. (실패 시 기존 활성 인덱스 유지)

사용 예시 (PowerShell, .venv 활성화 상태, 앱 종료 후 실행):
  # 1. 인덱스에 등록된 PDF 경로 검색
  python .\remove_pdf_from_index.py --list "검색어"

  # 2. 삭제 대상 미리보기 (변경 없음)
  python .\remove_pdf_from_index.py "KR/삭제할파일.pdf" --dry-run

  # 3. 인덱스에서 제거 + 원본 PDF는 별도 폴더로 안전 이동 (권장)
  python .\remove_pdf_from_index.py "KR/삭제할파일.pdf" --move-pdf-to data\removed_pdfs

  # 4. 인덱스에서 제거 + 원본 PDF 영구 삭제
  python .\remove_pdf_from_index.py "KR/삭제할파일.pdf" --delete-pdf

  # 5. 확인
  python .\ingest_pdfs.py --check
"""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import sys

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import ingest_pdfs as p

LOGGER = logging.getLogger("maritime.remove_pdf")
SQL_VAR_BATCH = 200
REBUILD_BATCH = 512


def _normalize_target(raw: str, pdf_dir: Path) -> str:
    text = raw.strip().strip('"').strip("'")
    if not text:
        return ""
    candidate = Path(text)
    if candidate.is_absolute():
        try:
            return candidate.resolve().relative_to(pdf_dir.resolve()).as_posix()
        except ValueError:
            pass
    posix = text.replace("\\", "/").lstrip("./")
    for prefix in ("data/raw_pdfs/", "raw_pdfs/"):
        if posix.casefold().startswith(prefix.casefold()):
            posix = posix[len(prefix):]
            break
    return posix


def resolve_targets(raw_targets: list[str], indexed_sources: list[str], pdf_dir: Path) -> list[str]:
    source_set = set(indexed_sources)
    by_casefold: dict[str, list[str]] = {}
    by_name: dict[str, list[str]] = {}
    by_name_cf: dict[str, list[str]] = {}
    for src in indexed_sources:
        by_casefold.setdefault(src.casefold(), []).append(src)
        name = Path(src).name
        by_name.setdefault(name, []).append(src)
        by_name_cf.setdefault(name.casefold(), []).append(src)

    resolved: list[str] = []
    seen: set[str] = set()
    for raw in raw_targets:
        norm = _normalize_target(raw, pdf_dir)
        if not norm:
            raise p.IndexingError("빈 PDF 경로가 전달되었습니다.")
        matched = None
        if norm in source_set:
            matched = norm
        elif len(by_casefold.get(norm.casefold(), ())) == 1:
            matched = by_casefold[norm.casefold()][0]
        elif "/" not in norm:
            exact_name = by_name.get(norm, [])
            cf_name = by_name_cf.get(norm.casefold(), [])
            candidates = exact_name or cf_name
            if len(candidates) == 1:
                matched = candidates[0]
            elif len(candidates) > 1:
                listing = "\n  - ".join(candidates)
                raise p.IndexingError(
                    f"같은 이름의 PDF가 여러 폴더에 있습니다: {raw}\n"
                    f"아래 정확한 상대 경로를 지정해 주세요:\n  - {listing}"
                )
        if matched is None:
            hints = [s for s in indexed_sources if norm.casefold() in s.casefold()][:10]
            hint_msg = (
                "\n비슷한 등록 문서:\n  - " + "\n  - ".join(hints)
                if hints
                else "\n`python remove_pdf_from_index.py --list` 로 등록된 경로를 확인하세요."
            )
            raise p.IndexingError(f"활성 인덱스에서 PDF를 찾을 수 없습니다: {raw}{hint_msg}")
        if matched not in seen:
            seen.add(matched)
            resolved.append(matched)
    return resolved


def _read_vectors_from_old_generation(old_gen: Path, old_collection, chunk_ids: list[str]) -> dict[str, tuple[str, bytes]]:
    """기존 세대의 vectors.sqlite3(필요 시 Chroma 보조)에서 검증된 벡터를 읽는다."""
    result: dict[str, tuple[str, bytes]] = {}
    old_vec_path = old_gen / "vectors.sqlite3"
    uri = old_vec_path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as old_ledger:
        old_ledger.execute("PRAGMA query_only=ON")
        has_ref = p.has_vector_reference(old_ledger)
        col = "reference_f32" if has_ref else "NULL"
        missing_ref: list[str] = []
        for start in range(0, len(chunk_ids), SQL_VAR_BATCH):
            batch = chunk_ids[start:start + SQL_VAR_BATCH]
            placeholders = ",".join("?" for _ in batch)
            rows = old_ledger.execute(
                f"SELECT chunk_id, sha256, {col} FROM vectors WHERE chunk_id IN ({placeholders})",
                batch,
            ).fetchall()
            found_map = {row[0]: (row[1], row[2]) for row in rows}
            for cid in batch:
                entry = found_map.get(cid)
                if entry is None:
                    raise p.IndexingError(f"기존 vectors.sqlite3에서 청크 벡터를 찾을 수 없습니다: {cid}")
                sha, ref = entry
                if ref is not None:
                    if hashlib.sha256(ref).hexdigest() != sha:
                        raise p.IndexingError(f"기존 vectors.sqlite3 체크섬 불일치: {cid}")
                    result[cid] = (sha, ref)
                else:
                    missing_ref.append(cid)
        if missing_ref:
            if old_collection is None:
                raise p.IndexingError("reference_f32가 없는 구버전 인덱스입니다. Chroma 컬렉션이 필요합니다.")
            for start in range(0, len(missing_ref), SQL_VAR_BATCH):
                batch = missing_ref[start:start + SQL_VAR_BATCH]
                found = old_collection.get(ids=batch, include=["embeddings"])
                pos = {cid: idx for idx, cid in enumerate(found["ids"])}
                for cid in batch:
                    if cid not in pos:
                        raise p.IndexingError(f"기존 Chroma에서 청크를 찾을 수 없습니다: {cid}")
                    vec = found["embeddings"][pos[cid]]
                    ref = p.vector_bytes(vec)
                    sha = hashlib.sha256(ref).hexdigest()
                    expected = old_ledger.execute("SELECT sha256, NULL FROM vectors WHERE chunk_id=?", (cid,)).fetchone()
                    if not p.vector_matches(vec, expected):
                        raise p.IndexingError(f"기존 Chroma 벡터 해시 불일치: {cid}")
                    result[cid] = (sha, ref)
    return result


def _write_filtered_vectors(old_gen: Path, old_collection, chunks_path: Path, target_db: Path) -> None:
    """남은 청크들의 벡터만 모아 새 vectors.sqlite3를 원자적으로 생성한다."""
    temporary = target_db.with_suffix(".building.sqlite3")
    temporary.unlink(missing_ok=True)
    with closing(sqlite3.connect(temporary)) as new_ledger, new_ledger:
        new_ledger.execute("PRAGMA journal_mode=DELETE")
        new_ledger.execute(
            """CREATE TABLE vectors(
                chunk_id TEXT PRIMARY KEY,
                sha256 TEXT NOT NULL,
                reference_f32 BLOB NOT NULL
            )"""
        )
        for batch in p.record_batches(chunks_path, SQL_VAR_BATCH):
            ids = [r["chunk_id"] for r in batch]
            vec_map = _read_vectors_from_old_generation(old_gen, old_collection, ids)
            entries = [(cid, vec_map[cid][0], vec_map[cid][1]) for cid in ids]
            new_ledger.executemany(
                "INSERT INTO vectors(chunk_id, sha256, reference_f32) VALUES (?,?,?)",
                entries,
            )
    os.replace(temporary, target_db)
    p.sync_directory(target_db.parent)


def _copy_and_delete_chroma(old_gen: Path, new_gen: Path, removed_ids: list[str], expected_count: int):
    """기존 Chroma 폴더를 복제한 뒤 제거 대상 청크 ID만 삭제한다 (초고속 경로)."""
    src_chroma = old_gen / "chroma"
    dst_chroma = new_gen / "chroma"
    if dst_chroma.exists():
        shutil.rmtree(dst_chroma)
    shutil.copytree(src_chroma, dst_chroma)
    client, collection = p.open_collection(new_gen, create=False)
    for start in range(0, len(removed_ids), SQL_VAR_BATCH):
        batch = removed_ids[start:start + SQL_VAR_BATCH]
        collection.delete(ids=batch)
    actual_count = collection.count()
    if actual_count != expected_count:
        raise p.IndexingError(
            f"Chroma 부분 삭제 후 개수 불일치 (기대={expected_count}, 실제={actual_count})"
        )
    return client, collection


def _rebuild_chroma_from_vectors(new_gen: Path, chunks_path: Path, vectors_db: Path, batch_size: int = REBUILD_BATCH):
    """vectors.sqlite3에 저장된 float32 벡터로 새 Chroma 컬렉션을 처음부터 다시 채운다."""
    dst_chroma = new_gen / "chroma"
    if dst_chroma.exists():
        shutil.rmtree(dst_chroma)
    client, collection = p.open_collection(new_gen, create=True)
    client_limit = client.get_max_batch_size() if hasattr(client, "get_max_batch_size") else batch_size
    effective_batch = min(batch_size, client_limit, SQL_VAR_BATCH)
    uri = vectors_db.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as ledger:
        ledger.execute("PRAGMA query_only=ON")
        for batch_no, batch in enumerate(p.record_batches(chunks_path, effective_batch), 1):
            ids = [r["chunk_id"] for r in batch]
            placeholders = ",".join("?" for _ in ids)
            rows = ledger.execute(
                f"SELECT chunk_id, reference_f32 FROM vectors WHERE chunk_id IN ({placeholders})",
                ids,
            ).fetchall()
            ref_map = {row[0]: row[1] for row in rows}
            vectors = []
            for cid in ids:
                blob = ref_map.get(cid)
                if blob is None:
                    raise p.IndexingError(f"vectors.sqlite3에서 벡터 누락: {cid}")
                dim = len(blob) // 4
                vectors.append(list(struct.unpack(f"<{dim}f", blob)))
            p.validate_vectors(vectors, len(batch))
            collection.upsert(
                ids=ids,
                documents=[r["content"] for r in batch],
                metadatas=[r["metadata"] for r in batch],
                embeddings=vectors,
            )
            if batch_no % 50 == 0:
                LOGGER.info("Chroma 재구축 진행: 배치 %d", batch_no)
    return client, collection


def remove_pdfs_from_index(
    targets: list[str],
    *,
    index_dir: str | Path = "data/rule_index",
    pdf_dir: str | Path = "data/raw_pdfs",
    dry_run: bool = False,
    rebuild_chroma: bool = False,
    delete_pdf: bool = False,
    move_pdf_to: str | Path | None = None,
    prune_old: bool = False,
) -> dict:
    if delete_pdf and move_pdf_to:
        raise p.IndexingError("--delete-pdf 와 --move-pdf-to 는 동시에 사용할 수 없습니다.")
    index_root = Path(index_dir).resolve()
    pdf_root = Path(pdf_dir).resolve()

    with p.build_lock(index_root):
        old_gen, old_manifest = p.load_active_index(index_root, verify=False)
        indexed_docs = old_manifest.get("documents", [])
        indexed_sources = [d["source"] for d in indexed_docs]
        resolved_targets = resolve_targets(targets, indexed_sources, pdf_root)
        target_set = set(resolved_targets)

        removed_docs = [d for d in indexed_docs if d["source"] in target_set]
        remaining_docs = [d for d in indexed_docs if d["source"] not in target_set]
        if not remaining_docs:
            raise p.IndexingError("모든 PDF를 제거할 수 없습니다. 최소 1개 이상의 문서가 남아야 합니다.")

        removed_chunks_expected = sum(d.get("chunk_count", 0) for d in removed_docs)
        remaining_chunks_expected = sum(d.get("chunk_count", 0) for d in remaining_docs)

        remaining_inventory = [
            {"source": d["source"], "sha256": d["sha256"], "metadata": d["metadata"]}
            for d in remaining_docs
        ]
        new_identity = p.digest({
            "documents": remaining_inventory,
            "settings": old_manifest["settings"],
            "model": old_manifest["model"],
            "packages": old_manifest["packages"],
        })

        summary = {
            "dry_run": dry_run,
            "old_generation_id": old_manifest["generation_id"],
            "new_generation_id": new_identity,
            "removed_documents": [d["source"] for d in removed_docs],
            "removed_chunk_count": removed_chunks_expected,
            "remaining_document_count": len(remaining_docs),
            "remaining_chunk_count": remaining_chunks_expected,
        }
        if dry_run:
            return summary

        new_gen = index_root / "generations" / new_identity
        new_gen.mkdir(parents=True, exist_ok=True)
        manifest_path = new_gen / "manifest.json"

        # 동일 입력의 READY 세대가 이미 있으면 검증 후 재사용
        removed_sha_map = {d["source"]: d.get("sha256", "") for d in removed_docs}
        if manifest_path.exists():
            prior = json.loads(manifest_path.read_text(encoding="utf-8"))
            if prior.get("status") == "READY":
                _, collection = p.open_collection(new_gen, create=False)
                p.validate_generation(new_gen, prior, collection)
                p.atomic_json(
                    index_root / "active.json",
                    {
                        "generation_id": new_identity,
                        "manifest_sha256": p.file_hash(manifest_path),
                        "activated_at": p.utc_now(),
                    },
                )
                LOGGER.info("기존 동일 세대 검증 및 활성화 완료: %s", new_gen)
                pdf_action_result = _apply_raw_pdf_action(
                    resolved_targets, pdf_root, delete_pdf, move_pdf_to, expected_sha256=removed_sha_map, label=new_identity[:8]
                )
                if prune_old and old_gen != new_gen:
                    shutil.rmtree(old_gen, ignore_errors=True)
                return {**summary, "status": "READY", "reused": True, "path": str(new_gen), "raw_pdf_action": pdf_action_result}

        p.atomic_json(new_gen / "state.json", {"status": "FILTERING", "started_at": p.utc_now()})
        try:
            # 1. chunks.jsonl 필터링
            chunks_path = new_gen / "chunks.jsonl"
            temp_chunks = new_gen / "chunks.building.jsonl"
            counts: Counter = Counter()
            removed_ids: list[str] = []
            with temp_chunks.open("w", encoding="utf-8", newline="\n") as out_stream:
                for record in p.stream_records(old_gen / "chunks.jsonl"):
                    if record["metadata"]["source"] in target_set:
                        removed_ids.append(record["chunk_id"])
                        continue
                    out_stream.write(p.canonical(record) + "\n")
                    counts[record["metadata"]["type"]] += 1
                out_stream.flush()
                os.fsync(out_stream.fileno())
            os.replace(temp_chunks, chunks_path)
            p.sync_directory(new_gen)

            actual_remaining = sum(counts.values())
            if actual_remaining != remaining_chunks_expected or len(removed_ids) != removed_chunks_expected:
                raise p.IndexingError(
                    f"청크 개수 불일치: 남은={actual_remaining}/{remaining_chunks_expected}, "
                    f"제거={len(removed_ids)}/{removed_chunks_expected}"
                )
            LOGGER.info("청크 필터링 완료: %d개 제거, %d개 유지", len(removed_ids), actual_remaining)

            # 2. quality.json 필터링
            old_quality_path = old_gen / "quality.json"
            old_quality = json.loads(old_quality_path.read_text(encoding="utf-8")) if old_quality_path.is_file() else {"issues": [], "failures": []}
            remaining_issues = [entry for entry in old_quality.get("issues", []) if entry.get("source") not in target_set]
            p.atomic_json(new_gen / "quality.json", {"issues": remaining_issues, "failures": []})

            # 3. BM25 역색인 재작성
            p.atomic_json(new_gen / "state.json", {"status": "BUILDING_BM25", "updated_at": p.utc_now()})
            LOGGER.info("BM25 역색인 재작성 중...")
            p.write_sparse(chunks_path, new_gen / "bm25.sqlite3")

            # 4. vectors.sqlite3 재작성 (기존 벡터 그대로 재사용)
            p.atomic_json(new_gen / "state.json", {"status": "COPYING_VECTORS", "updated_at": p.utc_now()})
            LOGGER.info("기존 임베딩 벡터 복사 및 무결성 확인 중...")
            old_collection = None
            old_vec_uri = (old_gen / "vectors.sqlite3").resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(old_vec_uri, uri=True)) as probe:
                has_ref = p.has_vector_reference(probe)
                null_refs = probe.execute("SELECT COUNT(*) FROM vectors WHERE reference_f32 IS NULL").fetchone()[0] if has_ref else 1
            if not has_ref or null_refs > 0:
                _, old_collection = p.open_collection(old_gen, create=False)
            _write_filtered_vectors(old_gen, old_collection, chunks_path, new_gen / "vectors.sqlite3")

            # 5. Chroma 인덱스 갱신 (기본: 초고속 복제+부분삭제, 실패/옵션 시 벡터 기반 재구축)
            p.atomic_json(new_gen / "state.json", {"status": "UPDATING_CHROMA", "updated_at": p.utc_now()})
            collection = None
            chroma_mode = "rebuild" if rebuild_chroma else "copy_delete"
            if not rebuild_chroma:
                try:
                    LOGGER.info("Chroma 인덱스 복제 및 대상 청크 삭제 중...")
                    _, collection = _copy_and_delete_chroma(old_gen, new_gen, removed_ids, actual_remaining)
                except Exception as exc:
                    LOGGER.warning("Chroma 고속 복제·삭제 실패(%s) -> vectors.sqlite3 기반 재구축으로 전환합니다.", exc)
                    chroma_mode = "rebuild_fallback"
            if collection is None:
                LOGGER.info("vectors.sqlite3 기반으로 Chroma 컬렉션 재구축 중...")
                _, collection = _rebuild_chroma_from_vectors(new_gen, chunks_path, new_gen / "vectors.sqlite3")

            # 6. manifest.json 작성 및 전수 무결성 검증
            blockers = [i for i in remaining_issues if i.get("code") != "EMPTY_PAGE"]
            manifest = {
                "schema_version": old_manifest["schema_version"],
                "generation_id": new_identity,
                "status": "BUILDING",
                "created_at": p.utc_now(),
                "settings": old_manifest["settings"],
                "packages": old_manifest["packages"],
                "model": old_manifest["model"],
                "collection": old_manifest["collection"],
                "chunk_count": actual_remaining,
                "chunk_types": dict(counts),
                "documents": remaining_docs,
                "quality_status": "REVIEW_REQUIRED" if blockers else "EXTRACTED_UNREVIEWED",
                "quality_issue_count": len(remaining_issues),
                "artifact_sha256": {
                    name: p.file_hash(new_gen / name)
                    for name in ("chunks.jsonl", "bm25.sqlite3", "quality.json", "vectors.sqlite3")
                },
                "sparse": old_manifest["sparse"],
            }
            p.atomic_json(new_gen / "state.json", {"status": "VALIDATING", "updated_at": p.utc_now()})
            LOGGER.info("새 세대 전수 무결성 검증 중 (ingest_pdfs.validate_generation)...")
            p.validate_generation(new_gen, manifest, collection)

            manifest["status"] = "READY"
            p.atomic_json(manifest_path, manifest)
            p.atomic_json(new_gen / "state.json", {"status": "READY", "finished_at": p.utc_now()})
            p.atomic_json(
                index_root / "active.json",
                {
                    "generation_id": new_identity,
                    "manifest_sha256": p.file_hash(manifest_path),
                    "activated_at": p.utc_now(),
                },
            )
            LOGGER.info("활성 인덱스 전환 완료: %s (%d개 청크)", new_gen, actual_remaining)

            pdf_action_result = _apply_raw_pdf_action(
                resolved_targets, pdf_root, delete_pdf, move_pdf_to, expected_sha256=removed_sha_map, label=new_identity[:8]
            )
            pruned = False
            if prune_old and old_gen != new_gen:
                try:
                    shutil.rmtree(old_gen)
                    pruned = True
                except OSError as exc:
                    LOGGER.warning("이전 세대 폴더 삭제 실패(수동 삭제 가능): %s (%s)", old_gen, exc)

            return {
                **summary,
                "status": "READY",
                "reused": False,
                "chroma_mode": chroma_mode,
                "path": str(new_gen),
                "raw_pdf_action": pdf_action_result,
                "pruned_old_generation": pruned,
            }
        except BaseException as exc:
            p.atomic_json(
                new_gen / "state.json",
                {"status": "FAILED", "updated_at": p.utc_now(), "error": f"{type(exc).__name__}: {exc}"},
            )
            raise


def _retire_pdf(
    pdf_root: Path,
    rel: str,
    expected_digest: str | None,
    dest_root: Path | None,
    label: str = "",
    *,
    delete_pdf: bool = False,
) -> str:
    """제거된 인덱스의 해시와 일치하는 원본 PDF만 삭제/이동하고, 교체된 새 판본은 보존한다."""
    root = Path(pdf_root).resolve()
    src = (root / rel).resolve()
    if not src.is_relative_to(root):
        raise p.IndexingError(f"안전 경로 밖의 파일은 수정할 수 없습니다: {src}")
    if not src.is_file():
        return "not_found"
    if expected_digest and p.file_hash(src) != expected_digest:
        LOGGER.warning("디스크의 PDF가 제거 대상 판본과 달라 보존합니다: %s", src)
        return "kept_new_version"
    if delete_pdf:
        src.unlink()
        return "deleted"
    if dest_root is not None:
        base_dest = Path(dest_root).resolve()
        dst = (base_dest / rel).resolve()
        if not dst.is_relative_to(base_dest):
            raise p.IndexingError(f"이동 대상 경로가 안전 범위를 벗어납니다: {dst}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            suffix = f".{label}" if label else f".{(expected_digest or '')[:8] or 'retired'}"
            dst = dst.with_name(f"{dst.stem}{suffix}{dst.suffix}")
        shutil.move(str(src), str(dst))
        return "moved"
    return "kept"


def _apply_raw_pdf_action(
    resolved_targets: list[str],
    pdf_root: Path,
    delete_pdf: bool,
    move_pdf_to: str | Path | None,
    *,
    expected_sha256: dict[str, str] | None = None,
    label: str = "",
) -> list[dict]:
    actions: list[dict] = []
    if not delete_pdf and not move_pdf_to:
        return actions
    pdf_root = Path(pdf_root).resolve()
    dest_root = Path(move_pdf_to).resolve() if move_pdf_to else None
    sha_map = expected_sha256 or {}
    for rel in resolved_targets:
        src = (pdf_root / rel).resolve()
        outcome = _retire_pdf(
            pdf_root,
            rel,
            sha_map.get(rel),
            dest_root,
            label,
            delete_pdf=delete_pdf,
        )
        entry: dict = {"source": rel, "action": outcome, "path": str(src)}
        if outcome == "moved" and dest_root is not None:
            entry["from"] = str(src)
            entry["to"] = str((dest_root / rel).resolve())
        actions.append(entry)
    return actions


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="활성 규정 인덱스에서 지정한 PDF만 GPU 재임베딩 없이 제거")
    parser.add_argument("targets", nargs="*", help="제거할 PDF 상대 경로 또는 파일명 (예: KR/문서.pdf)")
    parser.add_argument("--index-dir", default=os.getenv("MARITIME_RULE_INDEX", "data/rule_index"))
    parser.add_argument("--pdf-dir", default=os.getenv("MARITIME_PDF_DIR", "data/raw_pdfs"))
    parser.add_argument("--list", nargs="?", const="", metavar="KEYWORD", help="현재 활성 인덱스에 등록된 PDF 목록 출력 (키워드 필터 가능)")
    parser.add_argument("--dry-run", action="store_true", help="실제 변경 없이 제거 대상 문서와 청크 수만 확인")
    parser.add_argument("--rebuild-chroma", action="store_true", help="Chroma 복제 대신 vectors.sqlite3로 처음부터 재구축")
    parser.add_argument("--delete-pdf", action="store_true", help="인덱스 교체 완료 후 data/raw_pdfs 원본 PDF도 삭제")
    parser.add_argument("--move-pdf-to", metavar="DIR", help="인덱스 교체 완료 후 원본 PDF를 지정 폴더로 이동 (예: data\\removed_pdfs)")
    parser.add_argument("--prune-old", action="store_true", help="새 세대 활성화 후 이전 세대 인덱스 폴더 삭제")
    args = parser.parse_args(argv)

    try:
        if args.list is not None:
            _, manifest = p.load_active_index(args.index_dir, verify=False)
            keyword = args.list.strip().casefold()
            docs = manifest.get("documents", [])
            matched = [d for d in docs if not keyword or keyword in d["source"].casefold()]
            for d in matched:
                print(f"{d['source']}  (chunks={d.get('chunk_count', 0)}, authority={d.get('metadata', {}).get('issuing_authority', '')})")
            print(f"--- 총 {len(matched)} / {len(docs)}개 문서 ---")
            return 0

        if not args.targets:
            parser.error("제거할 PDF 경로를 지정하거나 --list 옵션을 사용하세요.")

        result = remove_pdfs_from_index(
            args.targets,
            index_dir=args.index_dir,
            pdf_dir=args.pdf_dir,
            dry_run=args.dry_run,
            rebuild_chroma=args.rebuild_chroma,
            delete_pdf=args.delete_pdf,
            move_pdf_to=args.move_pdf_to,
            prune_old=args.prune_old,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if not args.dry_run and not args.delete_pdf and not args.move_pdf_to:
            print(
                "\n[안내] 검색 인덱스에서는 제거되었습니다. "
                "나중에 ingest_pdfs.py를 다시 돌릴 때 재포함되지 않도록 "
                "data/raw_pdfs의 원본 파일도 삭제하거나 이동해 두세요."
            )
        return 0
    except p.IndexingError as exc:
        LOGGER.error("%s", exc)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

"""배포용 경량·포터블 패키지 생성 도구 (원본 폴더를 수정하거나 삭제하지 않음).

현재 개발 폴더(약 19GB)에서:
  - PC/OS 종속 가상환경(.venv)
  - 비활성 구버전 규정 인덱스(generations/* 중 active.json 이외 세대)
  - 파싱 검수용 미리보기 캐시(data/rule_index/previews)
  - 제거/백업 파일(data/removed_pdfs, data/backups)
  - 개인 대화·작업 기록(data/ui_jobs.db*, outputs/*)
  - 첫 실행 시 원본 parquet에서 자동 생성되는 파생 DB(data/fuelcast_poseidon.db)
를 자동으로 제외하고, 타 PC·타 OS(Windows / Linux / macOS)에서 재색인 없이
즉시 실행 가능한 배포용 ZIP 아카이브를 생성합니다.

사용 예시:
  1) 포함/제외 용량 시뮬레이션만 확인 (파일 생성 안 함):
     python export_release_bundle.py --dry-run

  2) 코드 패키지(초경량) + 인덱스·모델 데이터 패키지 2개로 분할 생성 (Git + 대용량 파일 배포 권장):
     python export_release_bundle.py --mode split --output-dir dist

  3) USB/NAS 전달용 단일 올인원 ZIP 생성:
     python export_release_bundle.py --mode single --output-dir dist
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
import zipfile

CODE_ROOT_FILES = (
    "app.py",
    "check_local_system.py",
    "export_release_bundle.py",
    "import_fuelcast.py",
    "ingest_pdfs.py",
    "remove_pdf_from_index.py",
    "requirements.txt",
    "requirements_fuelcast.txt",
    "start_fuelcast.cmd",
    "start_fuelcast.sh",
    "README.md",
    "README_FuelCast.md",
    "USER_MANUAL.md",
    ".gitignore",
    ".gitattributes",
)

CODE_DIRS = (
    "src",
    "web",
    "tests",
    "templates",
    "data/raw_operational",
)


def iter_clean_files(base: Path):
    if not base.exists():
        return
    if base.is_file():
        yield base
        return
    for path in sorted(base.rglob("*")):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts:
            continue
        if path.suffix.lower() in {".pyc", ".pyo"}:
            continue
        if path.name in {".DS_Store", "Thumbs.db", "build.lock"}:
            continue
        yield path


def resolve_active_generation(root: Path) -> tuple[Path, str]:
    active_file = root / "data" / "rule_index" / "active.json"
    if not active_file.is_file():
        raise RuntimeError(f"활성 인덱스 포인터를 찾을 수 없습니다: {active_file}")
    pointer = json.loads(active_file.read_text(encoding="utf-8"))
    gen_id = str(pointer.get("generation_id") or "").strip()
    if len(gen_id) != 64:
        raise RuntimeError(f"active.json의 generation_id 형식이 올바르지 않습니다: {gen_id!r}")
    gen_dir = root / "data" / "rule_index" / "generations" / gen_id
    manifest_path = gen_dir / "manifest.json"
    if not manifest_path.is_file():
        raise RuntimeError(f"활성 인덱스 세대 폴더를 찾을 수 없습니다: {gen_dir}")
    actual_sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    expected_sha = str(pointer.get("manifest_sha256") or "").strip()
    if expected_sha and actual_sha != expected_sha:
        raise RuntimeError("active.json의 manifest_sha256과 실제 manifest.json 해시가 일치하지 않습니다.")
    return gen_dir, gen_id


def collect_code_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for name in CODE_ROOT_FILES:
        candidate = root / name
        if candidate.is_file():
            files.append(candidate)
    for rel_dir in CODE_DIRS:
        files.extend(iter_clean_files(root / rel_dir))
    return sorted(set(files))


def collect_data_model_files(root: Path, include_raw_pdfs: bool = True) -> tuple[list[Path], str]:
    gen_dir, gen_id = resolve_active_generation(root)
    files: list[Path] = [root / "data" / "rule_index" / "active.json"]
    files.extend(iter_clean_files(gen_dir))
    model_dir = root / "models" / "bge-m3"
    if not (model_dir / "config.json").is_file():
        raise RuntimeError(f"로컬 임베딩 모델 폴더를 찾을 수 없습니다: {model_dir}")
    files.extend(iter_clean_files(model_dir))
    if include_raw_pdfs:
        raw_pdfs = root / "data" / "raw_pdfs"
        if raw_pdfs.is_dir():
            files.extend(iter_clean_files(raw_pdfs))
    return sorted(set(files)), gen_id


def fmt_mb(size_bytes: int) -> str:
    return f"{size_bytes / (1024 * 1024):,.2f} MB ({size_bytes / (1024 ** 3):.2f} GiB)"


def write_zip(zip_path: Path, root: Path, files: list[Path], compress_level: int = 6) -> tuple[int, str]:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(
        zip_path,
        mode="w",
        compression=zipfile.ZIP_DEFLATED,
        allowZip64=True,
        compresslevel=compress_level,
    ) as zf:
        for idx, file_path in enumerate(files, 1):
            arcname = file_path.relative_to(root).as_posix()
            info = zipfile.ZipInfo.from_file(file_path, arcname=arcname)
            info.compress_type = zipfile.ZIP_DEFLATED
            # Linux/macOS에서 start_fuelcast.sh 실행 권한(0755) 보존
            if arcname.endswith(".sh"):
                info.external_attr = (0o100755 & 0xFFFF) << 16
            with file_path.open("rb") as src, zf.open(info, "w", force_zip64=True) as dst:
                while chunk := src.read(8 * 1024 * 1024):
                    dst.write(chunk)
            if idx % 100 == 0 or idx == len(files):
                print(f"  [{zip_path.name}] {idx}/{len(files)} 파일 기록 완료...", flush=True)
    digest = hashlib.sha256()
    with zip_path.open("rb") as stream:
        while block := stream.read(8 * 1024 * 1024):
            digest.update(block)
    return zip_path.stat().st_size, digest.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description="MaritimeOps 배포용 패키지 생성 도구")
    parser.add_argument(
        "--mode",
        choices=("split", "single", "code-only", "data-only"),
        default="split",
        help="split: 코드 ZIP + 데이터·모델 ZIP 분리(기본) | data-only: Google Drive용 데이터·모델 ZIP만 | single: 단일 통합 ZIP | code-only: 코드·운항원본 ZIP만",
    )
    parser.add_argument(
        "--output-dir",
        default="dist",
        help="생성된 ZIP 파일을 저장할 폴더 (기본: dist)",
    )
    parser.add_argument(
        "--without-raw-pdfs",
        action="store_true",
        help="원본 PDF(data/raw_pdfs, 약 1.05 GiB)를 제외하고 검색 인덱스+모델만 패키징 (발췌 텍스트 검색은 가능, 원본 PDF 지면 보기는 비활성)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="실제 ZIP을 생성하지 않고 포함/제외 대상과 예상 용량만 출력",
    )
    args = parser.parse_args()

    root = Path(__file__).resolve().parent
    out_dir = Path(args.output_dir).expanduser()
    if not out_dir.is_absolute():
        out_dir = (root / out_dir).resolve()

    code_files = collect_code_files(root)
    code_bytes = sum(p.stat().st_size for p in code_files)

    data_files: list[Path] = []
    gen_id = "(미포함)"
    if args.mode != "code-only":
        data_files, gen_id = collect_data_model_files(root, include_raw_pdfs=not args.without_raw_pdfs)
    data_bytes = sum(p.stat().st_size for p in data_files)

    print("=== MaritimeOps 배포 번들 구성 요약 ===")
    print(f"- 프로젝트 루트       : {root}")
    print(f"- 활성 인덱스 세대 ID : {gen_id}")
    print(f"- [패키지 A] 코드 + 공개 운항 원본 : {len(code_files):,}개 파일 | {fmt_mb(code_bytes)}")
    if args.mode != "code-only":
        pdf_note = "제외(--without-raw-pdfs)" if args.without_raw_pdfs else "포함(698개 PDF)"
        print(f"- [패키지 B] 활성 인덱스 + BGE-M3 + 원본 PDF({pdf_note}) : {len(data_files):,}개 파일 | {fmt_mb(data_bytes)}")
    print(f"- 합계(무압축 원본)   : {len(code_files) + len(data_files):,}개 파일 | {fmt_mb(code_bytes + data_bytes)}")
    print(
        "- 자동 제외 항목      : .venv(OS 종속 가상환경), 비활성 구버전 generations, previews 캐시,\n"
        "                        data/removed_pdfs, data/backups, data/ui_jobs.db*(개인 대화 기록),\n"
        "                        data/fuelcast_poseidon.db(첫 실행 시 자동 생성), outputs/*"
    )

    if args.dry_run:
        print("\n[DRY-RUN] 파일 생성을 건너뛰었습니다. 실제 생성하려면 --dry-run 없이 실행하세요.")
        return 0

    if out_dir == root:
        raise RuntimeError("--output-dir는 프로젝트 루트가 아닌 하위 폴더(예: dist)나 외부 경로로 지정하세요.")

    manifest_records = []
    if args.mode == "code-only":
        target = out_dir / "MaritimeOps_Code_and_Ops.zip"
        size, sha = write_zip(target, root, code_files)
        manifest_records.append({"file": target.name, "bytes": size, "sha256": sha})
    elif args.mode == "data-only":
        data_zip = out_dir / "MaritimeOps_Data_and_Model.zip"
        size_b, sha_b = write_zip(data_zip, root, data_files)
        manifest_records.append({"file": data_zip.name, "bytes": size_b, "sha256": sha_b})
    elif args.mode == "split":
        code_zip = out_dir / "MaritimeOps_Code_and_Ops.zip"
        size_a, sha_a = write_zip(code_zip, root, code_files)
        manifest_records.append({"file": code_zip.name, "bytes": size_a, "sha256": sha_a})

        data_zip = out_dir / "MaritimeOps_Data_and_Model.zip"
        size_b, sha_b = write_zip(data_zip, root, data_files)
        manifest_records.append({"file": data_zip.name, "bytes": size_b, "sha256": sha_b})
    else:
        single_zip = out_dir / "MaritimeOps_Portable_Bundle.zip"
        all_files = sorted(set(code_files + data_files))
        size, sha = write_zip(single_zip, root, all_files)
        manifest_records.append({"file": single_zip.name, "bytes": size, "sha256": sha})

    checksum_file = out_dir / "SHA256SUMS.txt"
    lines = [f"{rec['sha256']}  {rec['file']}  # {fmt_mb(rec['bytes'])}" for rec in manifest_records]
    checksum_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    print("\n=== 생성 완료 ===")
    for rec in manifest_records:
        print(f"- {out_dir / rec['file']} : {fmt_mb(rec['bytes'])} (SHA256: {rec['sha256'][:16]}...)")
    print(f"- 체크섬 파일: {checksum_file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

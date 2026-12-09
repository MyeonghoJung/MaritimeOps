# MaritimeOps · 오프라인 선박 운항 분석 & 해사 규정 AI 코파일럿

외부 클라우드 API나 인터넷 연결 없이(**Offline-First**) 선박 운항 데이터를 **결정론적 Python 엔진**으로 정밀 적분·계산하고, 국제협약 및 주요 선급 규정 PDF 원문 근거를 **로컬 하이브리드 RAG(`BAAI/bge-m3` + `BM25` + `RRF`)**와 **로컬 LLM(`Ollama`)**으로 설명하는 대화형 해사 업무 공간입니다.

- **전체 설치·사용·입출력·트러블슈팅 매뉴얼**: **[USER_MANUAL.md](./USER_MANUAL.md)**
- **FuelCast 데이터셋 연동 및 릴리스 노트**: **[README_FuelCast.md](./README_FuelCast.md)**

---

## 주요 기능

1. **수치 환각(Hallucination) 없는 운항·환경 규제 계산**
   - 연료 소비량(`DM`, `RM 180`, `RM 380`), 항주 거리(`nm`), $\text{CO}_2$ 배출량 사다리꼴 정밀 적분 및 결측·단절 구간 자동 분리
   - **CII** (달성·요구 CII 및 A~E 참고 등급), **EU ETS** (항로 적용 비율·연도별 단계적 적용률·2026년 이후 $\text{CH}_4$/$\text{N}_2\text{O}$ $\text{CO}_2\text{e}$·예상 배출권 비용), **EEOI**, **EEXI** 산출
   - 모든 수치는 LLM이 아닌 Python 엔진이 계산하여 원본 표로 직접 출력
2. **원문 근거가 검증된 해사 규정 하이브리드 검색**
   - IMO(MEPC·MSC 결의안, SOLAS, MARPOL 등) 및 선급(KR, DNV, ABS, LR) 698개 규정 PDF 로컬 색인 검색
   - 답변 내 인용 번호(`[1]`, `[2]`) 클릭 시 실제 PDF 페이지 텍스트 하이라이트 및 고해상도 원본 지면 이미지 즉시 열람
3. **대화형 비교 분석 및 실무 문서 자동 생성**
   - 자연어 기간 비교(`"7월 연료 사용량을 6월과 비교해 줘"`), 멀티턴 연쇄 질의, `규정 + 운항` 복합 분석
   - **Word(`.docx`) 보고서 초안 3종**(`공개 운항자료 분석`, `정오보고서 초안`, `EU MRV 항차 초안`) 및 **기간 원본 `.csv`** 내보내기
4. **크로스 플랫폼 & 다양한 하드웨어 지원**
   - **Windows 10/11**, **Linux**, **macOS(Apple Silicon)** 지원 (외부 CDN·프런트엔드 빌드 불필요)
   - 고성능 GPU(12~16GB+ VRAM, `qwen3.5:9b`)부터 보급형 GPU·일반 노트북(`qwen3.5:4b`), 저사양 CPU 노트북(`qwen3.5:2b`)까지 코드 수정 없이 실행 가능

---

## 빠른 시작 (Quick Start)

상세한 단계별 안내와 폐쇄망(오프라인) 설치법, 오류 해결 방법은 **[USER_MANUAL.md](./USER_MANUAL.md)** 제3장 및 제7장을 참고하세요.

### 1. 코드 다운로드 및 Google Drive 대용량 데이터 배치

GitHub의 단일 파일 용량 제한(100MB)으로 인해 **소스 코드(GitHub)**와 **대용량 규정 인덱스·임베딩 모델·원본 PDF(Google Drive)**를 분리하여 제공합니다.

> **📥 대용량 데이터 패키지 다운로드 (Google Drive, 약 4 GB ZIP)**  
> - **다운로드 링크**: **[MaritimeOps_Data_and_Model.zip 다운로드 (Google Drive)](https://drive.google.com/file/d/1C4bSWZCBxarxfJjtLdGrGODqWSeo-I7T/view?usp=sharing)**
> - **포함 항목**:
>   1. `models/bge-m3/` — 로컬 BGE-M3 임베딩 모델 (약 2.14 GiB)
>   2. `data/rule_index/` — 사전 구축된 Chroma + BM25 활성 규정 인덱스 (약 4.08 GiB, 재색인 불필요)
>   3. `data/raw_pdfs/` — 원문 하이라이트·지면 보기용 해사 규정 원본 PDF 698종 (약 1.05 GiB)

1. **GitHub에서 코드 받기** (`git clone` 또는 우측 상단 초록색 **`<> Code → Download ZIP`** 클릭 후 압축 해제):
   ```bash
   git clone https://github.com/MyeonghoJung/MaritimeOps.git
   cd MaritimeOps
   ```
2. **Google Drive 데이터 병합**: 내려받은 `MaritimeOps_Data_and_Model.zip` 파일을 **`app.py`가 있는 프로젝트 최상위 폴더 안**에 넣고 **`여기에 풀기 (Extract Here)`** 로 압축을 해제합니다. *(폴더 합치기/덮어쓰기 안내가 뜨면 '예' 선택)*

> **주의 (폴더 중첩 확인)**: 압축을 풀었을 때 `MaritimeOps/MaritimeOps_Data_and_Model/models/...`처럼 하위 폴더가 한 겹 더 생기지 않고, `app.py` 바로 옆에 아래 경로들이 위치해야 합니다.
> - `models/bge-m3/config.json`
> - `data/rule_index/active.json` 및 `data/rule_index/generations/<세대ID>/`
> - `data/raw_pdfs/` (IMO, KR, DNV, ABS, LR 폴더)

### 2. Python 및 Ollama 로컬 모델 준비

1. **Python 3.11 ~ 3.14 (64-bit)** 및 **[Ollama](https://ollama.com)** 를 설치합니다.
2. PC 사양에 맞는 로컬 LLM 모델을 하나 내려받습니다:
   ```bash
   # [권장] GPU VRAM 12~16GB 이상 (예: RTX 5060 Ti 16GB, RX 6800 XT 16GB) / Mac 16~24GB+
   ollama pull qwen3.5:9b

   # [표준] GPU VRAM 6~8GB (예: RTX 3060/4060) 또는 일반 CPU 노트북 (RAM 16GB)
   ollama pull qwen3.5:4b

   # [초경량] 외장 GPU 없는 저사양 노트북 (RAM 8GB)
   ollama pull qwen3.5:2b
   ```

### 3. 가상환경 설치 및 실행

#### Windows (PowerShell)
```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 연결 자가 진단 (선택)
.\.venv\Scripts\python.exe .\check_local_system.py

# 운항 DB 자동 준비 및 서버 실행
.\start_fuelcast.cmd
```

#### Linux / macOS (Terminal)
```bash
python3 -m venv .venv
./.venv/bin/python -m pip install --upgrade pip
./.venv/bin/python -m pip install -r requirements.txt

chmod +x start_fuelcast.sh
./.venv/bin/python check_local_system.py
./start_fuelcast.sh
```

서버가 시작되면 웹 브라우저에서 **http://127.0.0.1:7860** 으로 접속합니다. *(종료: 터미널에서 `Ctrl + C`)*

---

## 프로젝트 구조

```text
├── app.py                        # FastAPI 로컬 애플리케이션 엔트리포인트
├── start_fuelcast.cmd / .sh      # Windows / Linux·macOS 원클릭 실행기
├── requirements.txt              # 통합 Python 패키지 의존성 목록
├── import_fuelcast.py            # 공개 Parquet -> SQLite 운항 DB 생성 도구
├── check_local_system.py         # 운항 DB · 규정 인덱스 · 로컬 LLM 연결 진단 도구
├── ingest_pdfs.py                # 오프라인 규정 PDF 색인 및 무결성 검증 도구
├── remove_pdf_from_index.py      # 활성 인덱스 내 특정 PDF 고속 분리 도구
├── export_release_bundle.py      # 타 PC 배포용 클린 ZIP 패키징 도구
├── USER_MANUAL.md                # 전체 사용자 매뉴얼
├── src/                          # 운항 계산, 하이브리드 RAG, 라우터, 보고서 백엔드 엔진
├── web/                          # 오프라인 내장 웹 UI 자산 (HTML/CSS/JS)
├── tests/                        # 단위 및 회귀 검증 테스트 스위트
├── models/bge-m3/                # [데이터 패키지] 로컬 BGE-M3 임베딩 모델
└── data/
    ├── raw_operational/fuelcast/ # 공개 운항 원본 (CPS_Poseidon.parquet, 105,422행)
    ├── raw_pdfs/                 # [데이터 패키지] 해사 규정 원본 PDF 코퍼스
    └── rule_index/               # [데이터 패키지] 사전 구축된 Chroma + BM25 활성 인덱스
```

---

## 공개 운항 데이터 출처 및 라이선스

- **Dataset**: KROHNE Digital, *FuelCast* (`CPS Poseidon`, 105,422 rows × 65 columns)
- **Source**: https://huggingface.co/datasets/krohnedigital/FuelCast ([arXiv:2510.08217](https://arxiv.org/abs/2510.08217))
- **Authors**: Justus Viga, Penelope Mueck, Alexander Löser, Torben Weis
- **License**: [CC BY-NC-ND 4.0](https://creativecommons.org/licenses/by-nc-nd/4.0/) (원본 Parquet와 제공기관 README를 변경 없이 포함하며, 파생 SQLite DB는 첫 실행 시 사용자 PC에서 로컬 생성됩니다.)

# MaritimeOps (FuelCast Edition) 사용자 매뉴얼

> **문서 버전**: 2026.12 Release (Chat Workspace R2)  
> **대상 독자**: 선박 운항·안전·환경 담당자, 해사 연구원, 시스템 설치·운영 담당자  
> **핵심 원칙**: 모든 운항 수치 계산은 로컬 Python 엔진이 결정론적으로 수행하고, 모든 규정 답변은 로컬 PDF 원문 근거에 기반하여 외부 인터넷 연결 없이(Offline-First) 동작합니다.

---

## 목차 및 평가 기준 매핑

본 매뉴얼은 개발팀의 별도 지원 없이도 제3자가 단독으로 프로그램을 배포·설치·실행·활용·유지보수할 수 있도록 구성되었습니다.

| 확인 항목 | 매뉴얼 해당 장(Section) |
|---|---|
| 1. 프로그램의 목적 및 주요 기능이 명확하게 설명되어 있는가? | [제1장. 프로그램 개요 (목적 및 주요 기능)](#제1장-프로그램-개요-목적-및-주요-기능) |
| 2. 프로그램의 설치 및 실행 환경이 명시되어 있는가? | [제2장. 설치 및 실행 환경](#제2장-설치-및-실행-환경) |
| 3. 설치 및 실행 절차를 쉽게 따라 할 수 있는가? | [제3장. 설치 및 실행 절차 (단계별 가이드)](#제3장-설치-및-실행-절차-단계별-가이드) |
| 4. 주요 기능별 사용 방법이 충분히 설명되어 있는가? | [제4장. 주요 기능별 상세 사용 방법](#제4장-주요-기능별-상세-사용-방법) |
| 5. 입력 및 출력 데이터에 대한 설명이 적절한가? | [제5장. 입력 및 출력 데이터 명세](#제5장-입력-및-출력-데이터-명세) |
| 6. 화면 및 사용 예시가 적절하게 제공되어 있는가? | [제6장. 화면 구성 및 실전 사용 예시](#제6장-화면-구성-및-실전-사용-예시) |
| 7. 오류 발생 시 대처 방법이 제시되어 있는가? | [제7장. 오류 발생 시 대처 방법 (트러블슈팅)](#제7장-오류-발생-시-대처-방법-트러블슈팅) |
| 8. 개발팀의 도움 없이 프로그램을 사용할 수 있는가? | [제8장. 자율 운영·배포·유지보수 가이드 및 FAQ](#제8장-자율-운영배포유지보수-가이드-및-faq) |

---

## 제1장. 프로그램 개요 (목적 및 주요 기능)

### 1.1 개발 목적

**MaritimeOps**는 선내 폐쇄망(Air-gapped)이나 보안이 요구되는 육상 운항 관리 환경에서 **외부 클라우드 API로 데이터를 전송하지 않고** 다음 두 가지 핵심 선박 업무를 하나의 대화형 웹 작업 공간에서 수행하기 위해 개발된 로컬 AI 코파일럿 시스템입니다.

1. **신뢰할 수 있는 운항·환경 규제 수치 산출**: 연료 소비량, 항주 거리, $\text{CO}_2$ 배출량, 탄소집약도지수(CII), 유럽 배출권거래제(EU ETS) 참고 배출권·비용, 에너지효율운항지수(EEOI), 현존선에너지효율지수(EEXI)를 LLM의 어림짐작이 아닌 **결정론적 Python 적분·수식 엔진**으로 정확히 계산합니다.
2. **원문 근거가 검증된 해사 규정 검색 및 해석**: IMO(MEPC·MSC 결의안, SOLAS, MARPOL 등) 및 주요 선급(KR, DNV, ABS, LR) PDF 코퍼스를 로컬 하이브리드 검색 엔진(Dense `BAAI/bge-m3` + Sparse `BM25` + `RRF`)으로 탐색하고, 로컬 LLM(Ollama)이 **실제 PDF 쪽 번호·하이라이트·원본 지면**과 함께 한국어로 설명합니다.

### 1.2 시스템 동작 구조

```mermaid
flowchart LR
    User["사용자 웹 브라우저<br/>(http://127.0.0.1:7860)"] <--> Web["FastAPI 로컬 서버<br/>(app.py / chat_web.py)"]
    Web --> Router["질의 의도 분류 및 검증기<br/>(src/router.py)"]
    Router -->|"운항 계산 (OPS)"| Calc["결정론적 운항 계산 엔진<br/>(fuelcast_engine / tool_engine)"]
    Router -->|"규정 검색 (RAG)"| RAG["하이브리드 규정 검색 엔진<br/>(BGE-M3 + Chroma + BM25)"]
    Calc --> DB[("운항 SQLite DB<br/>fuelcast_poseidon.db / maritime_ops.db")]
    RAG --> Index[("로컬 규정 인덱스 & 원본 PDF<br/>data/rule_index + data/raw_pdfs")]
    Calc --> LLM["로컬 Ollama LLM<br/>(수치 재계산 금지 · 근거 기반 설명)"]
    RAG --> LLM
    Web --> Docx["보고서·데이터 출력<br/>(DOCX 초안 3종 / 기간 CSV)"]
    Web --> History[("대화·작업 감사 DB<br/>data/ui_jobs.db")]
```

> [!IMPORTANT]
> **수치 환각(Hallucination) 원천 차단 설계**: LLM은 운항 수치를 직접 계산하거나 수정할 권한이 없습니다. 모든 수치는 Python 엔진이 계산한 원본 표로 화면에 직접 렌더링되며, 모델 연결이 끊기거나 규정 검색이 실패하더라도 완료된 운항 계산 표와 CSV/보고서 기능은 정상 유지됩니다.

### 1.3 주요 기능 요약

| 업무 영역 | 화면 메뉴 | 핵심 제공 기능 |
|---|---|---|
| **대화형 AI 분석** | `업무 코파일럿` | • 질문 의도 자동 분류(`운항 분석` / `규정 검색` / `규정 + 운항` / 일반 안내)<br/>• 기간 비교(`7월 vs 6월`, `전주 대비` 등) 및 이전 질문 맥락을 잇는 멀티턴 대화<br/>• 답변 내 인용 번호(`[1]`, `[2]`) 클릭 시 원본 PDF 해당 페이지 텍스트 하이라이트 및 원본 지면(이미지) 즉시 열람 |
| **운항 데이터 시각화** | `운항 개요` | • 선택 선박·기간의 속력(kn), 총연료 유량(t/h), 발전기 출력(kW), 일별 연료·거리·$\text{CO}_2$·CII 추세 차트(Plotly 로컬 렌더링)<br/>• `자동` / `5분` / `1시간` / `1일` 단위 리샘플링 및 30초 주기 자동 새로고침<br/>• 선택 구간 원본 센서값(65개 항목) + 표준 변환값 + 적용 계산 기준 ID를 포함한 **CSV 내보내기** |
| **환경 규제 계산** | `계산 기준` 대화상자 | • **사다리꼴 적분**: 5분 간격 질량유량·대지속력(SOG) 적분, 구간 경계 선형 보간, 결측·단절 구간 자동 분리(0으로 왜곡 채움 금지)<br/>• **CII**: 유효 공통 구간 기준 Attained CII, GT 기반 Required CII, 연도별 감축률(2023~2030), 참고 등급(A~E) 산출<br/>• **EU ETS**: 항로 적용 비율(0/50/100%), 단계적 적용률(2024년 40%, 2025년 70%, 2026년~ 100%), 2026년 이후 $\text{CH}_4$·$\text{N}_2\text{O}$ $\text{CO}_2\text{e}$ 반영, EUA 단가 비용 추산<br/>• **EEOI & EEXI**: 기간별 수송작업량(`passenger·nm` 또는 `t·nm`) 및 선박 기술파일 달성·요구 EEXI 연동 |
| **규정 원문 탐색** | `규정 라이브러리` | • LLM 거치지 않고 발행기관별(`전체`, `KR`, `IMO`, `DNV`, `ABS`, `LR`) 원문 조항·표 직접 검색<br/>• 문서별 현행성 검토 상태(`현행 확인`, `현행성 미검토`, `폐지/대체`) 배지 표시 및 페이지 이동 뷰어 |
| **문서 자동 작성** | `보고서 센터` | • **공개 운항자료 분석**, **정오보고서 초안(Noon Report)**, **EU MRV 항차 초안** 3종 Word(`.docx`) 문서 자동 생성<br/>• 코파일럿의 특정 답변 하단 `보고서에 담기`를 통해 AI 분석 내용·인용 근거·비교표가 포함된 초안 생성 |

---

## 제2장. 설치 및 실행 환경

본 프로그램은 특정 고사양 개발 PC에 종속되지 않으며, **Windows, Linux, macOS** 운영체제와 다양한 GPU/CPU 사양에서 실행할 수 있습니다.

### 2.1 지원 운영체제 (OS)

| 운영체제 | 지원 버전 및 아키텍처 | 기본 실행 스크립트 |
|---|---|---|
| **Windows** | Windows 10 / Windows 11 (64-bit, x86_64) | `start_fuelcast.cmd` |
| **Linux** | Ubuntu 20.04 / 22.04 / 24.04 LTS, Debian, RHEL 계열 (x86_64, ARM64) | `./start_fuelcast.sh` |
| **macOS** | macOS 13 Ventura 이상 (Apple Silicon M1 / M2 / M3 / M4 통합 메모리 권장) | `./start_fuelcast.sh` |

### 2.2 하드웨어 사양별 권장 구성 (타 PC 이식 기준)

프로그램에서 무거운 연산은 **① 규정 임베딩 검색(`BGE-M3`)**과 **② 로컬 LLM 답변 생성(`Ollama`)** 두 부분입니다.
- `BGE-M3` 검색 엔진은 Ollama와의 GPU 메모리 충돌을 막기 위해 **기본적으로 CPU(`MARITIME_EMBED_DEVICE=cpu`)에서 동작**하도록 설계되어 있어 별도 GPU가 없어도 그대로 작동합니다.
- 따라서 대상 PC의 GPU VRAM(또는 Mac 통합 메모리 / 시스템 RAM) 크기에 맞춰 **Ollama 모델 크기만 선택**하면 코드를 전혀 수정하지 않고 모든 PC에서 실행됩니다.

| 하드웨어 등급 | 대상 PC 사양 예시 | 권장 Ollama 모델 (`MARITIME_MODEL`) | 권장 문맥 길이 (`MARITIME_LLM_NUM_CTX`) | 특징 및 예상 응답 속도 |
|---|---|---|---|---|
| **권장 (고성능 GPU)** | NVIDIA / AMD GPU **VRAM 12~16GB 이상** (예: RTX 5060 Ti 16GB, **RX 6800 XT 16GB**, RX 7800 XT/7900 시리즈, RTX 4070/4080) / Apple M-시리즈 **16~24GB+** / 시스템 RAM **32GB** | `qwen3.5:9b` *(기본값, 약 6.6GB)*<br/>*(24GB+ 워크스테이션은 `qwen3.5:27b` 선택 가능)* | `12288` *(기본값)* | 최신 Qwen 3.5 세대 기반 고속·고정밀 한국어 규정 해석 및 복합 추론 (규정 질문당 약 3~12초) |
| **표준 (보급형 GPU / 일반 노트북)** | NVIDIA / AMD GPU **VRAM 6~8GB** (예: RTX 3060/4060, RX 6600/7600) 또는 외장 GPU 없는 **RAM 16GB 노트북** | `qwen3.5:4b` *(약 3.5GB)* | `8192` | 8GB 그래픽카드 및 일반 16GB 노트북에서 메모리 초과 없이 쾌적하게 동작 |
| **최소 (저사양 CPU 전용 노트북)** | 외장 GPU 없음 (Intel/AMD 내장그래픽), 시스템 RAM **8~16GB** | `qwen3.5:2b` *(약 2.7GB)* | `4096` ~ `8192` | 외장 GPU 없이 CPU만으로 가볍게 구동. 순수 운항 계산·차트·CSV·보고서는 즉시(1초 미만) 처리 |
| **초경량 모드 (8GB RAM 구형 PC)** | GPU 없음, 시스템 RAM **8GB** | `qwen3.5:2b` + `MARITIME_RAG_MODE=bm25` | `4096` | `bm25` 설정 시 `BGE-M3`(PyTorch) 메모리 적재(약 2GB)를 생략하고 키워드 역색인으로만 검색하여 구형 PC에서도 안정 구동 |

### 2.3 디스크 여유 공간 요구량

| 설치 항목 | 필요 용량 | 비고 |
|---|---|---|
| 소스 코드 + 공개 운항 원본(`CPS_Poseidon.parquet`) + 파생 운항 DB | 약 **0.1 GB** | 첫 실행 시 `fuelcast_poseidon.db`(약 55MB) 자동 생성 |
| Python 가상환경 (`.venv`) | 약 **1.2 ~ 4.0 GB** | CPU 전용 PyTorch 설치 시 약 1.2GB, CUDA 포함 시 약 4.0GB |
| 로컬 임베딩 모델 (`models/bge-m3`) + 활성 규정 인덱스 + 원본 PDF 698종 | 약 **7.3 GB** | `active` 세대(4.1GB) + `bge-m3`(2.1GB) + `raw_pdfs`(1.1GB) |
| Ollama 로컬 LLM 가중치 (OS 사용자 홈 폴더에 저장) | 약 **2.7 ~ 7.6 GB** | `qwen3.5:2b`(2.7GB) / `qwen3.5:4b`(3.5GB) / `qwen3.5:9b`(6.6GB) |
| **합계 (권장 디스크 여유 공간)** | **최소 15 GB (권장 25 GB 이상)** | SSD(NVMe/SATA) 설치 권장 (초기 인덱스 무결성 검증 속도 향상) |

### 2.4 필수 소프트웨어 요구사항

1. **Python**: **Python 3.11 ~ 3.14 (64-bit)** *(Python 3.10 이상 호환 확인됨)*
2. **Ollama**: 로컬 LLM 런타임 (`https://ollama.com` 에서 OS별 설치 프로그램 제공, 기본 로컬 포트 `127.0.0.1:11434`)
3. **웹 브라우저**: Chrome, Edge, Safari, Firefox 최신 버전 (화면 자산과 차트 라이브러리가 모두 로컬 서버에 내장되어 있어 인터넷 연결 불필요)

### 2.5 주요 환경변수 설정표 (선택 사항)

별도 설정 없이 기본값으로 바로 실행되며, 실행 환경을 조정할 때만 사용합니다.

| 환경변수명 | 기본값 | 설명 |
|---|---|---|
| `MARITIME_MODEL` | 자동 선택 또는 `qwen3.5:9b` | Ollama에 설치된 로컬 LLM 이름 지정 (예: `qwen3.5:4b`, `qwen3.5:2b`, `qwen3.5:27b`). Ollama에 완성형 모델이 1개만 설치되어 있으면 별도 지정 없이 자동 선택됩니다. |
| `MARITIME_LLM_NUM_CTX` | `12288` | LLM 입력 문맥 토큰 한도(`2048`~`32768`). VRAM 8GB 이하 PC에서는 `8192` 또는 `4096` 권장 |
| `MARITIME_EMBED_DEVICE` | `cpu` | `BGE-M3` 질의 임베딩 실행 장치 (`cpu` 또는 `cuda`). Ollama와 GPU 메모리를 공유할 때는 기본값 `cpu` 유지 권장 |
| `MARITIME_RAG_MODE` | `hybrid` | 규정 검색 방식. `hybrid`(BGE-M3 + BM25), `bm25`(임베딩 모델 없이 키워드 검색만 사용), `legacy_review`(구형 Chroma 읽기 전용) |
| `MARITIME_DB_PATH` | `data/fuelcast_poseidon.db` | 연결할 운항 SQLite DB 경로 (`data/maritime_ops.db` 등 표준 운영 DB로 전환 시 지정) |
| `MARITIME_PDF_DIR` | `data/raw_pdfs` | 화면에서 열람할 원본 PDF 루트 폴더 경로 |
| `MARITIME_HOST` / `MARITIME_PORT` | `127.0.0.1` / `7860` | 웹 서버 바인딩 주소 및 포트. 포트 충돌 시 `MARITIME_PORT=7861` 등으로 변경 |
| `MARITIME_AUTH_USER` / `MARITIME_AUTH_PASSWORD` | 미설정 (로컬 단독) | `MARITIME_HOST=0.0.0.0` 등 선내 LAN 공유 시 **필수 지정**해야 하는 HTTP Basic 인증 계정/비밀번호 |
| `MARITIME_GENERATE_TIMEOUT` | `120` | LLM 답변 생성 최대 대기 시간(초, `1`~`300`). CPU 전용 저사양 PC에서는 `240`~`300` 권장 |

---

## 제3장. 설치 및 실행 절차 (단계별 가이드)

> [!WARNING]
> **다른 PC의 `.venv` 폴더는 절대 복사하지 마세요!**  
> Python 가상환경(`.venv`)에는 생성 당시 PC의 사용자 계정 절대 경로와 OS 전용 바이너리가 기록되어 있습니다. 배포 시에는 `export_release_bundle.py`로 `.venv`와 개인 기록(`ui_jobs.db`)이 제외된 패키지를 전달하고, **설치 대상 PC에서 아래 절차에 따라 `.venv`를 새로 생성**해야 합니다.

### 3.1 프로그램 코드(GitHub) 및 대용량 데이터(Google Drive) 배치

본 프로그램은 **① GitHub 저장소(소스 코드 + 공개 운항 원본, 약 11MB)**와 **② Google Drive 대용량 데이터 압축파일(`MaritimeOps_Data_and_Model.zip`, 약 3.5GB)** 두 부분으로 배포됩니다.

1. **소스 코드 준비**: GitHub 저장소에서 `git clone https://github.com/MyeonghoJung/MaritimeOps.git` 명령으로 내려받거나, 웹 브라우저에서 **`<> Code → Download ZIP`**을 눌러 원하는 작업 폴더(예: Windows `C:\capston` 또는 `C:\MaritimeOps`, Linux/macOS `~/MaritimeOps`)에 압축을 해제합니다.
2. **Google Drive 대용량 데이터 병합**: Google Drive 공유 링크에서 내려받은 **`MaritimeOps_Data_and_Model.zip`**(`models/bge-m3`, `data/rule_index`, `data/raw_pdfs` 포함)을 **`app.py`가 들어 있는 프로젝트 최상위 폴더에 넣고 `여기에 풀기(Extract Here)`**로 병합합니다.
   - *(주의)* 압축 파일 이름과 같은 하위 폴더가 한 겹 더 생기지 않도록 주의하세요. 압축 해제 후 `app.py`와 같은 위치에 `models/` 폴더와 `data/rule_index/active.json`이 바로 보여야 합니다.
   - *(USB 단일 파일 `MaritimeOps_Portable_Bundle.zip`으로 전달받은 경우에는 해당 파일 하나만 풀면 코드와 데이터가 한 번에 배치됩니다.)*

배치가 완료되면 아래와 같은 폴더 구조가 되어야 합니다.

```text
capston/
├── app.py                        # 메인 애플리케이션 서버
├── start_fuelcast.cmd            # [Windows] 원클릭 데이터 준비 + 서버 실행기
├── start_fuelcast.sh             # [Linux / macOS] 원클릭 데이터 준비 + 서버 실행기
├── requirements.txt              # 통합 Python 패키지 목록 (웹 + 운항 + RAG 전체)
├── import_fuelcast.py            # 공개 Parquet -> SQLite 운항 DB 생성 스크립트
├── check_local_system.py         # 설치 완료 후 로컬 연결·질의 자가 진단 도구
├── ingest_pdfs.py                # 신규 규정 PDF 색인 도구
├── remove_pdf_from_index.py      # 규정 인덱스 내 특정 PDF 제거 도구
├── export_release_bundle.py      # 타 PC 배포용 클린 ZIP 생성 도구
├── USER_MANUAL.md                # 본 사용자 매뉴얼
├── src/                          # 백엔드 엔진 모듈 (운항 계산, RAG, 라우터, 보고서)
├── web/                          # 로컬 프런트엔드 화면 자산 (HTML/CSS/JS)
├── models/
│   └── bge-m3/                   # 로컬 임베딩 모델 (config.json, model.safetensors, 1_Pooling 등)
└── data/
    ├── raw_operational/fuelcast/
    │   └── CPS_Poseidon.parquet  # 공개 운항 원본 데이터 (105,422행)
    ├── raw_pdfs/                 # 원본 해사 규정 PDF 폴더 (IMO, KR, DNV, ABS, LR)
    └── rule_index/
        ├── active.json           # 활성 인덱스 세대 포인터
        └── generations/<세대ID>/ # 사전 구축된 Chroma + BM25 + 무결성 검증 DB
```

---

### 3.2 [Windows] 설치 및 실행 절차

#### 1단계: Python 및 Ollama 설치
1. **Python 3.11 ~ 3.14 (64-bit)** 설치: [python.org](https://www.python.org/downloads/)에서 설치 시 첫 화면 하단의 **`Add python.exe to PATH`** 체크박스를 반드시 선택합니다.
2. **Ollama** 설치: [ollama.com](https://ollama.com/download/windows)에서 `OllamaSetup.exe`를 내려받아 설치합니다. 설치 후 작업 표시줄 트레이에 Ollama 아이콘이 실행 중인지 확인합니다.

#### 2단계: PC 사양에 맞는 로컬 LLM 다운로드
**PowerShell**을 열고 본인의 PC 사양([2.2절 표](#22-하드웨어-사양별-권장-구성-타-pc-이식-기준) 참고)에 맞는 모델 **하나**를 내려받습니다.

```powershell
# [권장] GPU VRAM 12~16GB 이상 (예: RTX 5060 Ti 16GB, RX 6800 XT 16GB)
ollama pull qwen3.5:9b

# [표준] GPU VRAM 6~8GB (예: RTX 3060/4060) 또는 일반 노트북 (RAM 16GB)
ollama pull qwen3.5:4b

# [최소] 외장 GPU 없는 저사양 노트북 (CPU 전용, RAM 8GB)
ollama pull qwen3.5:2b
```

#### 3단계: 가상환경(`.venv`) 생성 및 패키지 설치
PowerShell에서 압축을 풀어 둔 프로젝트 폴더(예: `C:\capston`)로 이동한 뒤 아래 명령을 순서대로 실행합니다.

```powershell
cd C:\capston
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

#### 4단계: 운항 DB 초기화 및 사전 연결 진단 (권장)
처음 실행하기 전 운항 DB를 생성하고 DB·규정 인덱스·Ollama 모델 3가지가 모두 정상 연결되었는지 점검합니다.

```powershell
.\.venv\Scripts\python.exe .\import_fuelcast.py
.\.venv\Scripts\python.exe .\check_local_system.py
```
터미널에 아래와 같이 3개 항목이 모두 `OK`로 출력되면 설치가 완벽히 끝난 것입니다.
```text
OK operational_context
OK rule_index
OK local_model
Diagnostic: C:\capston\outputs\diagnostic.json
```

#### 5단계: 프로그램 실행 및 접속
탐색기에서 `start_fuelcast.cmd`를 더블 클릭하거나 PowerShell에서 실행합니다.

```powershell
# 기본 모델(qwen3.5:9b 또는 유일하게 설치된 모델)로 바로 실행할 때:
.\start_fuelcast.cmd

# (참고) 여러 모델이 함께 설치된 PC에서 특정 경량 모델을 지정하여 실행할 때:
$env:MARITIME_MODEL = "qwen3.5:4b"
$env:MARITIME_LLM_NUM_CTX = "8192"
.\start_fuelcast.cmd
```

서버 기동 메시지(`Uvicorn running on http://127.0.0.1:7860`)가 나타나면 웹 브라우저를 열고 아래 주소로 접속합니다.
- 접속 주소: **http://127.0.0.1:7860**
- 종료 방법: 실행 중인 터미널 창에서 **`Ctrl + C`** 를 누릅니다.

---

### 3.3 [Linux / macOS] 설치 및 실행 절차

#### 1단계: Python 3.11~3.14 및 Ollama 설치
- **Ubuntu / Debian Linux**:
  ```bash
  sudo apt update && sudo apt install -y python3 python3-venv python3-pip curl
  curl -fsSL https://ollama.com/install.sh | sh
  ```
- **macOS (Apple Silicon 권장)**:
  - [python.org](https://www.python.org/downloads/macos/) 또는 `brew install python@3.12`로 Python 설치
  - [ollama.com/download/mac](https://ollama.com/download/mac)에서 Ollama 앱 설치 후 실행

#### 2단계: 로컬 LLM 다운로드
터미널에서 사양에 맞는 모델을 내려받습니다 (`ollama serve`가 백그라운드 실행 중이어야 합니다).

```bash
# GPU 12~16GB+ 또는 Mac 통합 메모리 16~24GB+
ollama pull qwen3.5:9b

# GPU 6~8GB 또는 일반 16GB 노트북
ollama pull qwen3.5:4b

# 저사양 CPU 전용 환경
ollama pull qwen3.5:2b
```

#### 3단계: 가상환경 생성 및 패키지 설치
압축을 해제한 폴더(예: `~/capston`)로 이동하여 가상환경을 구성합니다.

```bash
cd ~/capston
python3 -m venv .venv
./.venv/bin/python -m pip install --upgrade pip

# [Linux에서 NVIDIA GPU 없이 CPU만 사용하는 경우 권장 - 대용량 CUDA 다운로드 생략]
./.venv/bin/python -m pip install torch --index-url https://download.pytorch.org/whl/cpu

# 통합 의존성 설치 (macOS 및 일반 Linux 공통)
./.venv/bin/python -m pip install -r requirements.txt
```

#### 4단계: 실행 권한 부여, 자가 진단 및 서버 기동

```bash
chmod +x start_fuelcast.sh

# 운항 DB 생성 및 연결 점검
./.venv/bin/python import_fuelcast.py
./.venv/bin/python check_local_system.py

# 서버 실행 (여러 모델 설치 시 특정 모델 지정이 필요한 경우 앞에 MARITIME_MODEL=qwen3.5:4b 추가)
./start_fuelcast.sh
```

브라우저에서 **http://127.0.0.1:7860** 으로 접속합니다. 종료할 때는 터미널에서 **`Ctrl + C`** 를 누릅니다.

---

### 3.4 [선내 폐쇄망 / 오프라인 PC] 인터넷 없는 환경 설치 절차

인터넷이 완전히 차단된 선박 PC에 설치할 때는 **인터넷이 되는 준비용 PC(동일 OS 및 동일 Python 버전)**에서 설치 파일들을 USB/외장 SSD에 담아 반입합니다.

1. **준비용 온라인 PC**에서 Python wheel 패키지 내려받기:
   ```powershell
   mkdir offline_wheels
   python -m pip download -r requirements.txt -d offline_wheels
   ```
2. USB/외장 SSD에 다음 4가지를 복사합니다:
   - ① Python 설치 파일 (예: `python-3.12.x-amd64.exe`)
   - ② Ollama 설치 파일 (`OllamaSetup.exe`) 및 준비용 PC의 Ollama 모델 저장소 폴더(`~/.ollama/models`)
   - ③ `offline_wheels/` 폴더
   - ④ `export_release_bundle.py --mode single`로 생성한 `MaritimeOps_Portable_Bundle.zip`
3. **선내 오프라인 PC**에서 Python·Ollama 설치 및 모델 폴더 복사 후, 인터넷 없이 패키지를 설치하고 바로 실행합니다:
   ```powershell
   cd C:\capston
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install --no-index --find-links=.\offline_wheels -r requirements.txt
   .\start_fuelcast.cmd
   ```

---

## 제4장. 주요 기능별 상세 사용 방법

### 4.1 선박·항차·조회 기간 설정 (상단 컨텍스트 바)

화면 상단 우측의 **`[선박명 · 조회 기간]`** 버튼을 클릭하면 **`선박과 조회 기간`** 설정 창이 열립니다. 여기서 선택한 선박과 기간은 코파일럿 질문, 운항 개요 차트, 보고서 생성에 공통 기준(Scope)으로 적용됩니다.

1. **선박 선택**: 기본 제공되는 공개 운항 선박 `CPS Poseidon` (또는 표준 운영 DB 연결 시 등록된 선박)을 선택합니다.
2. **항차 / 조회 범위 프리셋**:
   - FuelCast DB 기준 제공 프리셋: `기본 1년 (2025 표시연도)`, `최근 24시간`, `최근 7일`, `최근 30일`, `원본 전체 기록`
   - 표준 운영 DB 기준: `항차` 드롭다운에서 특정 항차(예: `VOY-2026-001 · BUSAN → SINGAPORE`)를 고르면 출항~입항 시각이 자동 입력됩니다.
3. **시작·종료 시각 직접 지정 (UTC)**: `YYYY-MM-DD HH:MM:SS` 단위로 원하는 구간을 직접 입력한 뒤 **`적용`**을 누릅니다.
   - *참고*: 코파일럿 대화창에서 `"7월 연료 소비량을 6월과 비교해 줘"` 또는 `"2025년 1분기 실적 알려줘"`처럼 질문 문장 안에 날짜/월/분기를 직접 적으면, 상단 기간을 일일이 바꾸지 않아도 질문에 적힌 기간을 자동으로 인식해 계산합니다.

### 4.2 업무 코파일럿 (대화형 운항 분석 및 규정 질의)

좌측 사이드바 상단 **`새 대화`**를 누르거나 기본 첫 화면에서 질문을 입력합니다.

#### (1) 4가지 처리 방식 선택
입력창 좌측 하단의 처리 방식 버튼(기본값: **`자동 분류`**)을 눌러 실행 경로를 지정할 수 있습니다.

| 처리 방식 | 동작 방식 및 권장 사용 시점 |
|---|---|
| **`자동 분류`** *(권장)* | 질문 내용을 분석해 운항 계산, 규정 검색, 복합 분석, 보고서 초안, 일반 안내 중 최적 경로를 자동 선택합니다. 명확한 단순 운항 계산은 LLM 대기 시간 없이 Python 도구만으로 즉시(1초 이내) 응답합니다. |
| **`규정 검색`** | 운항 DB를 조회하지 않고 로컬 규정 인덱스(698개 PDF)에서만 관련 조항·표를 검색해 근거와 함께 답변합니다. |
| **`운항 분석`** | 규정 검색 없이 선택된 선박·기간의 운항 수치(연료, 거리, $\text{CO}_2$, CII, ETS, EEOI, EEXI, 속력·출력·회전수)만 정밀 계산합니다. |
| **`규정 + 운항`** | 본선의 실제 운항 계산 결과(예: CII 등급 D/E, ETS 배출량)와 관련 국제/선급 규정 원문 요건을 동시에 조회하여 결합 설명을 생성합니다. |

#### (2) 멀티턴 후속 질문 및 기간 비교
- 첫 질문(예: `"우리 배 7월 연료 사용량을 6월과 비교해 줘"`) 후 이어서 `"그럼 7월 CII도 계산해 줘"`, `"방금 결과를 보고서로 만들어 줘"`처럼 자연스럽게 후속 질문을 이어갈 수 있습니다.
- 기간 비교표에서 **`차이`** 열은 항상 **`조회 기간 값 − 비교 기간 값`**으로 계산되며 증감률(`%`)이 함께 표시됩니다.

#### (3) 규정 인용 번호 및 원문 뷰어 확인
규정 답변 본문에 표시된 **`[1]`**, **`[2]`** 등의 인용 번호를 클릭하거나, 답변 하단 **`검색한 원문`** 목록에서 문서명을 펼쳐 쪽 번호를 클릭하면 **원문 확인 창**이 열립니다.
- **색상 하이라이트**: 실제 검색된 근거 구절이 페이지 텍스트 내에서 강조 표시됩니다.
- **`문서 안의 쪽` 이동**: 앞뒤 페이지를 넘기며 전후 문맥과 단서 조항을 즉시 확인할 수 있습니다.
- **`원본 지면 보기`**: 복잡한 다단 표, 수식, 도면이 포함된 페이지는 PyMuPDF가 실제 PDF 페이지를 고해상도 이미지로 렌더링하여 원본 그대로 보여줍니다.

### 4.3 운항 개요 (대시보드 차트 및 CSV 내보내기)

좌측 사이드바의 **`운항 개요`**를 클릭합니다.
1. **요약 카드**: 선택 기간의 총 연료 소비량, 항주 거리, $\text{CO}_2$ 배출량, 기간 참고 CII 및 등급, 데이터 유효율을 한눈에 보여줍니다.
2. **차트 간격 변경**: 상단 `차트 간격` 드롭다운에서 **`자동`**, **`5분`**, **`1시간`**, **`1일`** 중 원하는 시간 해상도를 선택하면 속력(kn), 총연료 유량(t/h), 발전기 총출력(kW) 추세 그래프가 즉시 다시 그려집니다.
3. **상세 아코디언 표**: 하단의 **`마지막 계측값`** 및 **`일별 운항 실적`**을 펼치면 일자별 연료·거리·$\text{CO}_2$·CII 집계표를 확인할 수 있습니다.
4. **`CSV 내보내기`**: 버튼을 클릭하면 선택 기간 내 모든 실제 표본의 표준 변환값, 원본 65개 센서값(`raw_*`), 현재 적용 중인 계산 설정 ID가 담긴 `MaritimeOps_시작일_종료일.csv` 파일이 다운로드됩니다.

### 4.4 계산 기준 설정 (배출계수·ETS·EEOI·EEXI)

`운항 개요` 상단의 **`계산 기준`** 버튼 또는 `설정 → 운항 계산 기준 → 열기`를 클릭합니다.

1. **선박 공통 계산 기준** (`data/fuelcast_poseidon.analysis.json`에 영구 저장):
   - **CII·ETS 비교 연도**: `2023` ~ `2030`년 중 선택 (기본 `2025`). 선택한 연도에 따라 IMO CII 감축률과 EU ETS 단계적 적용률(2024년 40%, 2025년 70%, 2026년 이후 100%) 및 온실가스 범위(2026년 이후 $\text{CH}_4$·$\text{N}_2\text{O}$ 포함)가 자동 전환됩니다.
   - **총톤수 · GT**: 기본 `70000` (크루즈 여객선 Required CII 기준선 $930 \times \text{GT}^{-0.383}$ 계산에 사용).
   - **연료별 배출계수 ($C_F$, $\text{tCO}_2/\text{t fuel}$)**: 기본 `DM = 3.206`, `RM 180 = 3.114`, `RM 380 = 3.114`. 연료공급서(BDN)나 선급 인증 기준값이 다를 경우 직접 수정할 수 있습니다.
   - **ETS 항로 비율**: `0%` (비EU 항로), `50%` (EU 역외↔역내 항로, 기본 가정), `100%` (EU 역내 항로·정박) 중 선택합니다.
   - **EUA 단가 · EUR**: 배출권 1톤당 유로화 단가(예: `70`)를 입력하면 예상 배출권 비용(EUR)을 함께 계산합니다.
   - **달성 EEXI / 요구 EEXI / 기술파일 출처**: 선박 EEXI Technical File에 기재된 달성값·요구값($\text{gCO}_2/\text{t}\cdot\text{nm}$)과 문서 출처를 등록합니다.
2. **선택 기간의 추가 자료** (현재 선택된 `[시작~종료 UTC]` 구간에만 연결되어 다른 기간과 섞이지 않음):
   - **수송작업량 & 수송 단위**: 해당 기간의 실제 `passenger·nm` 또는 `t·nm` 값과 출처를 입력하면 **EEOI**가 산출됩니다.
   - **$\text{CH}_4$ 질량 · t / $\text{N}_2\text{O}$ 질량 · t**: 2026년 이후 비교 연도에서 EU ETS/MRV $\text{CO}_2\text{e}$(GWP: $\text{CH}_4=28$, $\text{N}_2\text{O}=265$)를 산출할 때 입력합니다. 미입력(빈칸)과 실측 `0`을 엄격히 구분합니다.
   - **출항항 / 입항항 / 추가 자료 출처**: 정오보고서 및 EU MRV 초안에 표기할 항만 정보를 기록합니다.

### 4.5 규정 라이브러리 (원문 직접 검색)

좌측 사이드바의 **`규정 라이브러리`**를 클릭하면 AI 요약 대기 시간 없이 698개 규정 PDF 원문을 즉시 검색합니다.
- **기관 필터**: `전체`, `KR`(한국선급), `IMO`(MEPC/MSC 등), `DNV`, `ABS`, `LR` 중 원하는 발행기관만 좁혀 검색할 수 있습니다.
- **검색어 입력 팁**: 한글 실무 용어(예: `비상발전기 급전시간`, `수동발신기 설치 간격`, `평형수 D-2 기준`, `비파괴검사 합격기준`)로 검색해도 내장된 해사 한·영 동의어 사전이 영문 협약 용어(`emergency generator`, `manual call point`, `BWMS`, `NDT` 등)를 함께 확장 검색합니다.

### 4.6 보고서 센터 (Word `.docx` 초안 생성)

보고서 초안은 다음 세 곳에서 모두 생성할 수 있습니다.
1. **보고서 센터 메뉴**: 좌측 `보고서 센터` → **`새 보고서 초안`** 클릭
2. **특정 AI 답변 포함 생성**: 코파일럿 답변 하단의 **`보고서에 담기`** 클릭 *(해당 답변 본문, 인용 규정 목록, 기간 비교표가 보고서 안에 함께 수록됨)*
3. **대화형 생성**: 채팅창에 `"이 기간 정오보고서 초안 만들어 줘"` 입력

지원 서식 3종:
- **`공개 운항자료 분석`**: FuelCast 데이터셋 기반 종합 운항·연료·CII·ETS·EEOI·EEXI 분석 보고서
- **`정오보고서 초안` (Noon Report Draft)**: 최근/선택 구간 운항 거리, 평균 속력, 기관·발전기 운전 상태, 연료 소비량 요약 및 미입력 현장 항목(기상·풍향·흘수 등) 체크란 포함
- **`EU MRV 항차 초안`**: EU MRV/ETS 검토용 연료종별 소비량, 배출계수, $\text{CO}_2$/$\text{CH}_4$/$\text{N}_2\text{O}$/$\text{CO}_2\text{e}$ 배출량, 항만·수송작업량 검증 초안

> [!NOTE]
> 모든 생성 문서는 공식 제출 전 담당자 검수를 거치도록 **`선박·기간을 확인했으며 검토용 초안으로 생성합니다`** 확인 체크 후 생성되며, 문서 내에 `DRAFT / 검토용 초안`, 적용 계산 기준 ID, SHA-256 해시가 기록됩니다. 생성된 파일은 `outputs/reports/` 폴더에 보관되며 `보고서 센터` 목록에서 언제든 다시 다운로드할 수 있습니다.

### 4.7 대화 이력 관리 및 개인 환경 설정

- **대화 검색 및 이름 변경**: 좌측 상단 `대화 검색`에서 과거 대화의 제목·질문·답변 본문을 키워드로 즉시 찾고, 최근 대화 옆 연필 아이콘을 눌러 제목을 변경합니다.
- **대화 다중 선택 삭제**: `최근 대화` 우측의 **`선택`** 버튼을 누르면 원하는 대화를 여러 개 체크해 일괄 삭제할 수 있습니다(이미 생성된 `outputs/reports/*.docx` 파일은 안전하게 보존됩니다).
- **설정 메뉴** (좌측 하단 사용자 프로필 클릭):
  - **테마**: `시스템 설정`, `라이트`, `다크`, 선교 당직 환경에 적합한 **`야간 저휘도`** 지원
  - **답변 글자 크기**(`기본` / `크게`), **메시지 전송 키**(`Enter` / `Ctrl·⌘ + Enter`), **시작 화면**, **연결 상태 확인** 제공

---

## 제5장. 입력 및 출력 데이터 명세

### 5.1 입력 데이터 명세

#### (1) 기본 공개 운항 데이터 (`data/raw_operational/fuelcast/CPS_Poseidon.parquet`)
- **출처 및 제원**: KROHNE Digital FuelCast 공개 데이터셋 (크루즈 여객선 익명 선박명 `CPS Poseidon`, 공개 GT `70,000`, 라이선스 CC BY-NC-ND 4.0)
- **규모 및 해상도**: 연속된 5분 간격 시계열 총 **105,422행 × 65개 원본 센서 컬럼**
- **표시용 시간축 변환 규칙**: 원본 데이터는 익명화를 위해 실제 날짜 대신 연속 인덱스(`source_index = 0 ~ 105421`)를 제공하므로, 조회 편의를 위해 아래의 결정론적 표시 시각을 부여합니다.
  $$\text{표시 시각 (UTC)} = \text{2025-01-01 00:00:00} + \text{source\_index} \times 5\text{분}$$
  - 기본 1년 조회 구간: `2025-01-01 00:00:00` ~ `2026-01-01 00:00:00` (양 끝 포함 105,121개 표본)
  - 원본 전체 기록 구간: `2025-01-01 00:00:00` ~ `2026-01-02 01:05:00` (전체 105,422개 표본 무손실 보존)
- **주요 원본 물리량 및 내부 단위 변환 규칙**:

| 계측 항목 | Parquet 원본 단위 | 화면·계산 표준 단위 | 변환 및 적분 방식 |
|---|---|---|---|
| 대지속력 (`SOG`) / 대수속력 (`STW`) | $\text{m/s}$ | $\text{kn}$ (노트) | $1\text{ m/s} = \frac{3600}{1852}\text{ kn}$, 거리는 5분 구간 사다리꼴 적분 |
| 선수방위 (`Heading`) | $\text{deg}$ ($0^\circ\sim360^\circ$) | $\text{deg}$ | $0^\circ/360^\circ$ 경계 왜곡 방지를 위한 삼각함수 **원형 평균(Circular Mean)** 적용 |
| 소비기 7종 연료 질량유량 (발전기 1~4, 보일러 1~2, 소각기) | $\text{kg/s}$ | 유량 $\text{t/h}$, 소비량 $\text{mt (t)}$ | 소비기별 연료 종류 코드(`DM`, `RM 180`, `RM 380`) 매칭 후 사다리꼴 적분 |
| 발전기 1~4 전력 | $\text{W}$ | $\text{kW}$ | $1000\text{ W} = 1\text{ kW}$ |
| 기관 회전수 | $\text{rpm}$ | $\text{rpm}$ | 발전기 1 회전수 기준 |

#### (2) 표준 운영 DB (`data/maritime_ops.db` 또는 데모 `data/maritime_demo.db`)
실제 선박이나 타 시뮬레이터 데이터를 연결할 때 사용하는 표준 SQLite 스키마(`src/db_init.py`로 초기화 가능)입니다.
- `ships`: `ship_id`(PK), `ship_name`, `ship_type`, `dwt`, `gt`, `build_year`
- `voyages`: `voyage_id`(PK), `ship_id`, `departure_port`, `arrival_port`, `departure_time`, `arrival_time`, `cargo_weight_mt`
- `telemetry_timeseries`: `ship_id`, `timestamp`(ISO-8601 UTC), `voyage_id`, `lat`, `lon`, `sog`, `stw`, `heading`, `rpm`, `shaft_power_kw`, `hfo_kg_h`, `mdo_kg_h`, `wind_speed_kn`, `wave_height_m`, `water_depth_m`
- `maintenance_logs`: `log_id`, `ship_id`, `timestamp`, `equipment_name`, `action_taken`, `engineer_note`

#### (3) 규정 PDF 코퍼스 및 메타데이터 (`data/raw_pdfs/`)
- 지원 형식: 텍스트 레이어가 포함된 PDF 파일 (`.pdf`), 하위 폴더 구조(예: `IMO/`, `KR/`, `DNV/`, `ABS/`, `LR/`) 자동 인식
- 선택적 메타데이터 파일(`data/raw_pdfs/pdf_metadata.json`): 문서별 발행기관(`authority`), 판본(`edition`), 발효일(`effective_date`), 현행성 상태(`VERIFIED_CURRENT` / `UNVERIFIED` / `SUPERSEDED`) 지정 가능

---

### 5.2 출력 데이터 명세

| 출력 유형 | 저장 경로 / 표시 위치 | 포함 데이터 및 해석 기준 |
|---|---|---|
| **운항 계산 요약표 & 비교표** | 웹 화면 코파일럿 답변 및 운항 개요 | • 연료종별 소비량(`DM`, `RM 180`, `RM 380`, 합계 `mt`), 항주 거리(`nm`), 평균 속력(`kn`)<br/>• $\text{CO}_2$ 배출량(`mt`), 공통 유효 구간 비율(`%`), 기간 참고 CII(`gCO₂/(GT·nm)`), 요구 CII, 참고 등급(`A`~`E`)<br/>• EU ETS 대상 배출량, 단계적 적용 배출권(`EUA`), 예상 비용(`EUR`), EEOI, EEXI 비교 상태 |
| **규정 답변 상태 배지** | 코파일럿 규정 답변 상단 | • 정상 완료 시 근거 인용(`[1]`, `[2]`) 본문 출력<br/>• `일부 항목 답변`: 복합 질문 중 코퍼스에서 근거가 확인된 항목만 답변하고 미확인 항목을 명시한 상태<br/>• `원문 발췌`: 모델 서술 검증 대신 안전하게 원문 발췌와 조항 위치만 제공한 상태<br/>• `직접 근거 없음`: 코퍼스 내 일치 근거가 없어 추측 답변을 차단한 상태 |
| **기간 운항 CSV** | 브라우저 다운로드 (`MaritimeOps_시작일_종료일.csv`) | • UTF-8 CSV 형식. 선택 기간 내 실제 표본 행(보간용 가상 행 미포함)<br/>• 표준 시각(`display_time_utc`), 속력(`sog_kn`), 총연료유량(`fuel_total_t_h`), 발전기 총출력(`gen_power_total_kw`), 설정 ID(`profile_id`) 및 `raw_` 접두사가 붙은 원본 65개 컬럼 전체 |
| **DOCX 보고서 초안 3종** | `outputs/reports/*.docx` | • Microsoft Word 호환 `.docx` 문서<br/>• 초안 경고문(`DRAFT`), 선박·기간 범위, 적용 계산 기준표, 수치 요약표, 데이터 품질/결측 주의사항, 코파일럿 분석 본문 및 인용 출처(`보고서에 담기` 사용 시) |
| **시스템 진단 리포트** | `outputs/diagnostic.json` | • `check_local_system.py` 실행 시 생성되는 UTF-8 JSON (DB 상태, 인덱스 세대·청크 수, Ollama 모델 digest, 테스트 질의 응답 및 소요 시간) |
| **대화·설정 감사 DB** | `data/ui_jobs.db` | • 사용자별 대화 스레드, 턴별 요청 시점의 스코프·계산값 스냅샷, UI 환경 설정 저장 |

---

## 제6장. 화면 구성 및 실전 사용 예시

### 6.1 메인 화면 레이아웃 구조도

브라우저에서 `http://127.0.0.1:7860` 접속 시 표시되는 작업 공간 구조입니다.

```text
┌──────────────────────────┬──────────────────────────────────────────────────────────────────────┐
│ [MaritimeOps]        [◧] │ [업무 코파일럿]                     [🚢 CPS Poseidon | 2025-01-01~▾] │
│                          ├──────────────────────────────────────────────────────────────────────┤
│ [+ 새 대화]              │                                                                      │
│ [🔍 대화 검색]           │   [사용자 질문 말풍선]                                               │
│                          │   선택한 기간의 연료 소비량과 CII 등급을 계산해 줘.                   │
│ ── 선박 업무 ──────────  │                                                                      │
│ [📈 운항 개요]           │   [MaritimeOps 답변 영역]                                            │
│ [📖 규정 라이브러리]     │   • 결정론적 Python 계산 요약표 (연료 / 거리 / CO₂ / CII / 등급)      │
│ [📄 보고서 센터]         │   • 규정 근거 설명 및 인용 번호 [1] [2]  <-- 클릭 시 원문 PDF 뷰어   │
│                          │   • [▸ 검색한 원문 (문서별 쪽 목록 · 현행성 배지 · 원본 지면 보기)]  │
│ ── 최근 대화     [선택]  │   • [📄 보고서에 담기]                                               │
│ • 7월 vs 6월 연료 비교 ✎ │                                                                      │
│ • 비상발전기 급전 요건 ✎ ├──────────────────────────────────────────────────────────────────────┤
│                          │  ┌────────────────────────────────────────────────────────────────┐  │
│                          │  │ MaritimeOps에 메시지 보내기 (최대 4,000자)                      │  │
│ ──────────────────────── │  │ [⚙ 자동 분류 ▾]                                         [ ↑ ] │  │
│ [👤 로컬 사용자 · 설정]  │  └────────────────────────────────────────────────────────────────┘  │
│                          │   [운항 실적 확인]   [규정 근거 찾기]   [보고서 초안 작성]           │
└──────────────────────────┴──────────────────────────────────────────────────────────────────────┘
```

---

### 6.2 기능별 실전 사용 예시 (입력 프롬프트 및 기대 출력)

기본 실행 환경(`CPS Poseidon`, 기본 기간 `2025-01-01 00:00:00 ~ 2026-01-01 00:00:00`, 기본 계산 기준 `비교연도 2025, GT 70,000`)에서 바로 따라 해 볼 수 있는 실전 예시입니다.

#### 예시 1: 기본 연간 운항 실적 및 CII 계산 (초고속 도구 응답)
- **조작**: `업무 코파일럿` 화면에서 처리 방식 `자동 분류` 상태로 아래 문장을 입력 후 전송
- **입력**:
  ```text
  선택한 기간의 연료 소비량, 운항 거리, CO₂ 배출량과 CII 등급을 계산해 줘.
  ```
- **기대 출력**: LLM 대기 없이 1초 이내에 아래의 결정론적 적분 계산표가 출력됩니다.
  - **총 연료 소비량**: 약 **`24,696.45 mt`** (`DM` 6,337.90 mt / `RM 180` 252.27 mt / `RM 380` 18,106.28 mt)
  - **항주 거리**: 약 **`66,530.59 nm`**
  - **총 $\text{CO}_2$ 배출량**: 약 **`77,506.92 mt`**
  - **기간 참고 CII**: 달성 CII **`16.643 gCO₂/(GT·nm)`** vs 2025년 요구 CII **`11.812 gCO₂/(GT·nm)`** → 참고 등급 **`E`** (보정 전 기간 참고 분석임을 명시)

#### 예시 2: 자연어 월간 기간 비교 및 멀티턴 후속 질문
- **입력 1**:
  ```text
  우리 배 7월 연료 사용량을 6월과 비교해 줘.
  ```
- **기대 출력 1**: 상단 기간 설정을 직접 바꾸지 않아도 `2025-07-01 ~ 2025-08-01`(조회 기간)과 `2025-06-01 ~ 2025-07-01`(비교 기간)을 자동 추출하여 나란히 비교표를 생성하고, 차이(`7월 − 6월`)와 증감률을 표시합니다.
- **입력 2 (같은 대화창에서 연속 입력)**:
  ```text
  그럼 7월 CII도 계산해 줘.
  ```
- **기대 출력 2**: 직전 질문의 `7월` 맥락을 이어받아 2025년 7월 한 달간의 달성 CII와 참고 등급을 계산합니다.

#### 예시 3: EU ETS 배출권·예상 비용 및 EEOI 산출
- **조작**: `운항 개요 → 계산 기준` 클릭 → **`EUA 단가 · EUR`**에 `70` 입력, 하단 `선택 기간의 추가 자료`의 **`수송작업량`**에 `180000000` (`passenger·nm`), **`추가 자료 출처`**에 `운항일지 집계` 입력 후 **`계산 기준 저장`** 클릭. 이후 코파일럿에 질문 입력:
- **입력**:
  ```text
  선택 기간의 EU ETS 배출권 수량·비용과 EEOI를 알려줘.
  ```
- **기대 출력**:
  - **EU ETS**: 2025년 기준 총 $\text{CO}_2$의 항로 비율(`50%`) × 2025년 단계적 적용률(`70%`) = 유효 배출량의 `35%`에 해당하는 참고 배출권 수량(`27,127.42 EUA`) 및 단가 70 EUR 적용 예상 비용(`1,898,919.55 EUR`) 산출
  - **EEOI**: 등록한 수송작업량(`180,000,000 passenger·nm`) 대비 배출량으로 EEOI(`430.59 gCO₂/(passenger·nm)`) 및 입력 출처 표시

#### 예시 4: 해사 규정 원문 검색 및 원문 하이라이트 검증
- **입력**:
  ```text
  여객선과 화물선의 비상전원 급전 시간 요건을 비교해서 원문 근거와 함께 설명해 줘.
  ```
- **기대 출력**:
  - 여객선(36시간 원칙)과 화물선(18시간 원칙)의 비상전원 공급 요건을 구분하여 정리하고 문장마다 `[1]`, `[2]` 인용 번호를 부여합니다.
  - `[1]`을 클릭하면 우측/모달 뷰어에서 실제 한국선급(KR) 또는 SOLAS 관련 PDF 페이지가 열리며 해당 조항 문구가 하이라이트됩니다.

#### 예시 5: 규정 + 운항 결합 분석 (하이브리드 모드)
- **입력**:
  ```text
  본선의 현재 CII 등급 결과를 규정 기준에 비추어 설명하고, 하위 등급일 때 필요한 SEEMP 조치 요건을 알려줘.
  ```
- **기대 출력**:
  - 상단에 본선(`CPS Poseidon`)의 실제 계산 결과표(달성 CII `16.643`, 등급 `E`)를 고정 제시하고,
  - 하단에 IMO MEPC CII/SEEMP 결의안 원문을 검색하여 `E` 등급(또는 3년 연속 `D` 등급) 판정 시 시정조치계획(Corrective Action Plan) 수립 및 SEEMP 개정·검증 요건을 인용 번호와 함께 설명합니다.

#### 예시 6: 계산 불가능 항목에 대한 안전 가드레일 확인
- **입력**:
  ```text
  현재 운항 데이터로 흘수(draft)와 선박 저항을 계산해 줘.
  ```
- **기대 출력**: 추측 공식을 만들어내지 않고, 현재 공개 데이터셋에 흘수·선체 저항 계측 컬럼이 포함되어 있지 않아 산출할 수 없음을 명확히 안내하고 조회 가능한 계측 항목(속력, 연료 유량, 발전기 출력, 회전수 등)을 제시합니다.

---

## 제7장. 오류 발생 시 대처 방법 (트러블슈팅)

문제가 발생하면 먼저 아래 명령(또는 웹 화면 `설정 → 연결 상태 확인`)을 실행하여 어느 단계(`operational_context` / `rule_index` / `local_model`)에서 오류가 났는지 확인하세요.

```powershell
# Windows
.\.venv\Scripts\python.exe .\check_local_system.py

# Linux / macOS
./.venv/bin/python check_local_system.py
```

### 증상별 원인 및 해결 방법

| 번호 | 발생 증상 / 오류 메시지 | 원인 | 즉시 해결 방법 |
|---|---|---|---|
| **1** | `No Python at 'C:\Users\...\python.exe'` 또는 `.venv` 실행 실패 | 다른 PC에서 만든 `.venv` 폴더를 그대로 복사해 경로가 깨짐 | 기존 `.venv` 폴더를 삭제한 뒤 현재 PC에서 새로 생성:<br/>`python -m venv .venv` 후 `pip install -r requirements.txt` 실행 (`start_fuelcast.cmd`/`.sh`는 깨진 `.venv` 감지 시 시스템 Python으로 자동 우회 경고를 출력함) |
| **2** | `ModuleNotFoundError: No module named 'chromadb'` (또는 `sentence_transformers`, `docx`) | `requirements_fuelcast.txt`(경량 8종)만 설치했거나 시스템 Python으로 실행됨 | 통합 의존성 파일로 전체 설치:<br/>`.\.venv\Scripts\python.exe -m pip install -r requirements.txt` |
| **3** | `local_model` 실패: Ollama에 연결할 수 없거나 모델을 찾을 수 없음 | Ollama 앱이 꺼져 있거나 기본 모델(`qwen3.5:9b`)이 설치되지 않음 | 1) Ollama 실행 확인 (`ollama list`)<br/>2) 설치된 모델명이 `qwen3.5:4b`라면 실행 전 환경변수 지정:<br/>Windows: `$env:MARITIME_MODEL="qwen3.5:4b"`<br/>Linux/macOS: `export MARITIME_MODEL=qwen3.5:4b`<br/>*(단, Ollama에 모델이 1개만 설치되어 있으면 자동 선택됨)* |
| **4** | 저사양 PC에서 규정 질문 시 응답이 매우 느리거나 `CUDA out of memory` / 타임아웃 발생 | PC의 GPU VRAM보다 큰 LLM 모델을 실행했거나 문맥 길이가 너무 큼 | 1) 더 가벼운 모델로 전환: `ollama pull qwen3.5:4b` 또는 `qwen3.5:2b`<br/>2) 문맥 크기 축소 및 대기 시간 연장:<br/>`MARITIME_MODEL=qwen3.5:2b`<br/>`MARITIME_LLM_NUM_CTX=4096`<br/>`MARITIME_GENERATE_TIMEOUT=240`<br/>3) `MARITIME_EMBED_DEVICE`는 기본값 `cpu` 유지 |
| **5** | `검색 모델 파일과 인덱스 모델 fingerprint가 다릅니다` 또는 `인덱스 파일 체크섬 불일치` | `models/bge-m3`를 다른 리비전으로 새로 받았거나, Git이 `.json`/`.jsonl` 줄바꿈(`CRLF`)을 변환함 | 1) 배포 패키지에 포함된 원본 `models/bge-m3`와 `data/rule_index`를 ZIP에서 그대로 다시 압축 해제<br/>2) 새 모델을 써야 한다면 `python ingest_pdfs.py --model-path models/bge-m3`로 인덱스를 재구축하거나, 임시로 `MARITIME_RAG_MODE=bm25`로 실행 |
| **6** | `새 규정 인덱스의 active.json이 없습니다` | 코드 패키지만 풀고 데이터 패키지(`data/rule_index`)를 병합하지 않음 | `MaritimeOps_Data_and_Model.zip`을 같은 프로젝트 루트에 압축 해제하여 `data/rule_index/active.json`이 존재하도록 배치 |
| **7** | 서버 시작 시 `Address already in use` (포트 7860 충돌) | 이전 MaritimeOps 창이 이미 켜져 있거나 다른 프로그램이 7860 포트 사용 중 | 이미 켜진 터미널 창을 닫거나 다른 포트로 실행:<br/>Windows: `$env:MARITIME_PORT="7861"; .\start_fuelcast.cmd` → `http://127.0.0.1:7861` 접속 |
| **8** | 원문 클릭 시 `검색할 때 사용한 원본 PDF를 찾을 수 없습니다 (404)` 또는 `판본이 다릅니다 (409)` | `data/raw_pdfs` 폴더가 없거나 색인 이후 원본 PDF 파일이 수정·이동됨 | 검색된 발췌 텍스트 자체는 화면에서 계속 열람 가능합니다. 원본 지면 보기를 복구하려면 색인 당시의 PDF를 `data/raw_pdfs` 아래 동일 상대 경로에 두거나 `MARITIME_PDF_DIR`로 위치를 지정하세요. |
| **9** | 이전 질문이 `중단(interrupted)`으로 표시됨 | 답변 생성 도중 서버나 PC가 강제 종료됨 | 정상적인 복구 동작입니다. 완료된 과거 대화는 보존되며, 같은 대화창에서 질문을 다시 전송하면 이어서 작업할 수 있습니다. |
| **10** | `import_fuelcast.py` 실행 시 DB 잠금(`database is locked`) 오류 | MaritimeOps 웹 서버(`app.py`)가 실행 중인 상태에서 DB 재생성을 시도함 | 실행 중인 서버 터미널에서 `Ctrl + C`로 앱을 먼저 종료한 뒤 다시 실행하세요. |
| **11** | 선내 다른 PC에서 IP로 접속할 때 서버 기동 거부 또는 `401/403` 오류 | 보안 정책상 외부 바인딩(`0.0.0.0`) 시 인증 계정 설정이 강제됨 | 루프백 외 접속을 허용할 때는 반드시 아이디와 비밀번호를 함께 설정한 뒤 기동:<br/>`$env:MARITIME_HOST="0.0.0.0"`<br/>`$env:MARITIME_AUTH_USER="officer"`<br/>`$env:MARITIME_AUTH_PASSWORD="강력한비밀번호"` |

---

## 제8장. 자율 운영·배포·유지보수 가이드 및 FAQ

개발팀의 도움 없이 현장에서 시스템을 다른 PC에 배포하거나, 데이터를 백업하고, 규정 문서를 갱신하는 표준 운영 절차입니다.

### 8.1 다른 사람/다른 PC에 배포용 패키지 만들기 (`export_release_bundle.py`)

개발·운영 중인 폴더에는 가상환경(`.venv`), 이전 세대 인덱스, 파싱 캐시(`previews`), 개인 대화 내역(`ui_jobs.db`) 등이 쌓여 전체 용량이 18~20GB까지 커질 수 있습니다. **폴더 전체를 그대로 압축하지 말고** 내장된 패키징 도구를 실행하세요.

```powershell
# 1) 어떤 항목이 포함/제외되는지 용량만 먼저 확인 (파일 생성 안 함)
python .\export_release_bundle.py --dry-run

# 2) GitHub + 클라우드/릴리스 배포용 2분할 ZIP 생성 (권장)
#    - dist/MaritimeOps_Code_and_Ops.zip (약 12MB 무압축 -> 약 4MB ZIP: 코드 + 공개 운항 원본)
#    - dist/MaritimeOps_Data_and_Model.zip (약 7.3GiB 무압축 -> 약 3.5GB ZIP: 활성 인덱스 + BGE-M3 + 원본 PDF)
python .\export_release_bundle.py --mode split --output-dir dist

# 3) USB/외장하드 전달용 단일 올인원 ZIP 생성
python .\export_release_bundle.py --mode single --output-dir dist
```
생성 완료 시 `dist/SHA256SUMS.txt` 체크섬 파일이 함께 만들어지므로 전달받은 쪽에서 파일 손상 여부를 검증할 수 있습니다.

### 8.2 규정 PDF 추가·교체·삭제 방법 (코퍼스 유지보수)

1. **특정 구버전 PDF만 인덱스에서 즉시 제외하기** (전체 재임베딩 없이 빠르게 새 활성 세대 생성):
   ```powershell
   # 제거 전 영향도 시뮬레이션 (dry-run)
   .\.venv\Scripts\python.exe .\remove_pdf_from_index.py "IMO/폐지문서명.pdf" --dry-run

   # 실제 인덱스에서 제외 및 원본 PDF를 data/removed_pdfs로 안전 분리
   .\.venv\Scripts\python.exe .\remove_pdf_from_index.py "IMO/폐지문서명.pdf" --retire-pdf
   ```
   완료 후 실행 중인 서버(`app.py`)를 재시작하면 새 인덱스 세대가 즉시 반영됩니다.

2. **신규 PDF를 추가하여 전체 인덱스 새로 구축하기**:
   - `data/raw_pdfs/` 아래 기관별 폴더(예: `data/raw_pdfs/KR/`, `data/raw_pdfs/IMO/`)에 새 PDF를 넣습니다.
   - (선택) `data/raw_pdfs/pdf_metadata.json`에 문서의 `edition` 및 `status`(`VERIFIED_CURRENT`)를 기록합니다.
   - 아래 명령으로 오프라인 색인을 실행합니다 (NVIDIA GPU가 있는 PC에서는 `--device cuda`를 주면 훨씬 빠릅니다):
     ```powershell
     .\.venv\Scripts\python.exe .\ingest_pdfs.py --pdf-dir data/raw_pdfs --index-dir data/rule_index --model-path models/bge-m3 --device cpu --allow-review-required
     ```
   - 색인과 전수 무결성 검증이 완료되면 `data/rule_index/active.json`이 원자적(Atomic)으로 새 세대로 교체됩니다. 서버를 재시작하면 적용됩니다.
   - 디스크 공간 확보가 필요하면 `data/rule_index/active.json`에 적힌 현재 `generation_id` **이외의** 옛 `data/rule_index/generations/<옛ID>` 폴더와 `data/rule_index/previews/` 폴더를 삭제해도 안전합니다.

### 8.3 실제 선박 운영 DB(`maritime_ops.db`) 연결 방법

기본 공개 데이터(`CPS Poseidon`) 대신 자체 선박 운영 DB를 사용하려면 다음과 같이 전환합니다.

```powershell
# 1) 빈 표준 스키마 DB 생성 (또는 시험용 데모 데이터는 --demo 옵션 추가)
.\.venv\Scripts\python.exe .\src\db_init.py --db-path data/maritime_ops.db

# 2) 해당 DB에 선박·항차·계측 데이터를 적재한 뒤 환경변수로 연결해 실행
$env:MARITIME_DB_PATH = "$PWD\data\maritime_ops.db"
.\.venv\Scripts\python.exe .\app.py
```

### 8.4 대화 이력 및 생성 보고서 백업·복원

1. 실행 중인 앱을 `Ctrl + C`로 종료합니다.
2. 아래 세 경로를 함께 복사해 보관합니다:
   - `data/ui_jobs.db` (대화 내역, 계산 스냅샷, 사용자 UI 설정)
   - `data/fuelcast_poseidon.analysis.json` (또는 `data/maritime_ops.efficiency.json` — 사용자 지정 계산 기준)
   - `outputs/reports/` (생성된 Word `.docx` 보고서 원본 파일들)
3. 복원 시 앱이 꺼진 상태에서 동일 위치에 덮어쓴 뒤 앱을 실행하면 이전 대화와 다운로드 링크가 그대로 복원됩니다.

### 8.5 자주 묻는 질문 (FAQ)

- **Q1. 인터넷을 완전히 끊어도 모든 기능이 작동하나요?**  
  **A.** 네. 설치 완료 후에는 `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`이 기본 적용되며, 웹 폰트·차트(`plotly.js`)·아이콘·임베딩 모델·LLM이 100% 로컬에서 구동됩니다. 외부 클라우드로 질문이나 운항 데이터가 절대 전송되지 않습니다.

- **Q2. Windows에서 만든 규정 인덱스(`data/rule_index`)를 macOS나 Linux에 그대로 복사해 써도 되나요?**  
  **A.** 네, 재색인 없이 그대로 동작합니다. 본 시스템의 인덱스는 SQLite(`bm25.sqlite3`, `vectors.sqlite3`, `chroma.sqlite3`), Little-Endian IEEE-754 float32 바이너리, UTF-8 `chunks.jsonl`로 구성되어 있어 Windows(x86_64), Linux(x86_64/ARM64), macOS(Apple Silicon) 간 100% 바이너리 호환됩니다. 단, 파일 해시 보존을 위해 Git 줄바꿈 변환 없이 ZIP/TAR 압축 파일 형태로 복사하세요.

- **Q3. 코드가 정상인지 개발팀 없이 스스로 검증할 수 있나요?**  
  **A.** 두 가지 자동 검증 도구가 내장되어 있습니다.
  1. 코드 단위/회귀 테스트 실행: `python -m unittest discover -s tests -v`
  2. 실제 DB + 규정 인덱스 + 로컬 LLM 통합 진단: `python check_local_system.py --query "화재탐지기와 수동발신기의 설치 위치 요건을 각각 설명해줘."` (결과가 `outputs/diagnostic.json`에 상세히 기록됩니다.)

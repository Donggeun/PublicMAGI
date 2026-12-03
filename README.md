# MAGI

**Claude, Codex, Gemini(Antigravity) 세 AI가 한 대화방에서 토론하고, 결론을 바로 프로젝트 작업으로 이어가는 로컬 협업 허브 (macOS / Windows 지원)**

별도 패키지 설치 없이 Python 3.9+ 표준 라이브러리만으로 동작하며, 모든 대화 기록과 실행 데이터는 사용자의 **로컬 폴더**에 안전하게 저장됩니다.

---
<img width="420" height="315" alt="Neon Genesis Evangelion Renewal TV 1995 EP13 DVDRip x264 AC3 5 1CH-Shuri avi_000" src="https://github.com/user-attachments/assets/06266af6-7152-4dde-aeb3-a49c7c50fc93" />

## 주요 기능

- **세 AI 동시 협업 (순차 · 동시 응답 모드)**
  - Claude(`claude`), Codex(`codex`), Gemini(`agy`) CLI를 하나의 웹 채팅 화면에서 호출해 토론과 코드 작업을 진행합니다.
  - **순차 모드**: 지정한 순서대로 앞 발언을 읽고 동의·보완·반박하며 이어갑니다.
  - **동시 모드**: 같은 시점의 대화 맥락으로 여러 AI가 동시에 독립적으로 답변합니다 (연속 턴에서는 1턴 동시 계획 → 첫 AI 수정 → 나머지 동시 검토).
  - 화면 버튼 또는 자연어(`"제미나이가 먼저"`, `"@클로드"`, `"클로드, 코덱스 순서로"`)로 발언 대상과 순서를 지정할 수 있습니다.
- **실시간 응답 스트리밍 & 활동 표시**
  - AI가 답변을 작성하거나 도구를 실행하는 과정을 실시간으로 화면에 표시합니다.
- **연속 턴 협업**
  - 입력창에서 턴 수를 지정하면 **1턴 계획·검토 → 중간 턴 수정 및 diff 점검 → 마지막 턴 최종 수정** 순서로 자동 협업합니다.
  - 검토자 전원이 동의(`동의, 추가 없음`)하면 남은 턴을 건너뛰어 시간과 토큰을 아낍니다.
- **안전 가드 & 승인 카드 (`server/guard.py`)**
  - 일반 코드 수정과 조회는 빠르게 진행하되, 위험한 동작 5가지(**파일·에셋 삭제, Unity Play Mode, `git push` 등 원격 변경, 외부 패키지 설치, 프로젝트 밖 파일 쓰기**)는 사전 차단하고 승인 카드로 확인합니다 (`이번 1회` / `이 대화에서 일괄 허용` / `거절`).
  - AI의 직접 `git commit`을 막고 허브가 체크포인트·커밋을 관리합니다.
- **제안서(Proposals) 자동 워크플로 (`server/proposals.py`)**
  - 큰 작업은 제안서(`Docs/Proposals/P-NNN.md`)로 작성 → 참여 AI 선택 및 사용자 승인 → PM 분배 → 담당 제작 → 점검·투표까지 단계적으로 진행할 수 있습니다.
- **대화 관리 · 요약 이어가기 · 첨부파일**
  - 프로젝트별로 대화를 여러 개 관리하고, 대화가 길어지면 AI가 요약해 새 대화로 맥락을 이어갑니다.
  - 입력창 `+`, 드래그 앤 드롭, 붙여넣기로 텍스트·이미지·기타 파일 첨부(최대 25MB)를 지원합니다.
- **100% 로컬 저장**
  - 대화 기록(`logs/`)과 실행 상태(`data/`)는 클론한 로컬 폴더(또는 `config.local.json`으로 지정한 로컬 경로)에 저장되며, `.gitignore`로 git 추적에서 제외됩니다.

---

## 마기로 제작된 게임의 예시
https://store.steampowered.com/app/4812840/

## 사전 준비
설정은 클로드, 코덱스, 안티그래비티에게 설정해달라고 맞기는것이 좋습니다.

- **macOS 또는 Windows** + **Python 3.9 이상** (별도 `pip install` 불필요)
- 사용할 AI CLI 중 1개 이상 설치 및 로그인 (셋 중 일부만 설치돼 있어도 동작합니다):

```bash
claude -p "hello"
codex exec "hello"
agy -p "hello"
```

---

## 빠른 시작

### 1. 저장소 클론

```bash
git clone https://github.com/Donggeun/PublicMAGI.git
cd PublicMAGI
```

### 2. 실행

#### macOS
- **Finder에서 실행**: `MAGI.command` 더블클릭 (또는 `MAGI.app` 실행) → 터미널에서 허브가 켜지고 브라우저가 자동으로 열립니다.
- **터미널에서 실행**:
  ```bash
  python3 server/magi.py
  ```

#### Windows
- **탐색기에서 실행**: `MAGI.bat` 더블클릭 (또는 PowerShell에서 `.\MAGI.ps1`) → 허브가 켜지고 브라우저가 자동으로 열립니다.
- **터미널에서 실행**:
  ```powershell
  py -3 server\magi.py
  # 또는 python server\magi.py
  ```

브라우저에서 `http://127.0.0.1:8765` 에 접속합니다. 종료는 터미널에서 `Ctrl+C`.

#### CLI 없이 UI만 체험하기 (모의 모드)

- **macOS**: `MAGI_MOCK=1 python3 server/magi.py`
- **Windows (PowerShell)**: `$env:MAGI_MOCK="1"; py -3 server\magi.py`

---

## 내 프로젝트 연결 & 로컬 저장 경로 설정

`config.json`을 직접 수정하거나, git에 올라가지 않는 `config.local.json` 파일을 만들어 개인 설정을 덮어쓸 수 있습니다.

`config.local.json` 예시 (macOS / Windows 경로 모두 지원):

```json
{
  "user_name": "내이름",
  "host": "127.0.0.1",
  "port": 8765,
  "logs_dir": "./logs",
  "data_dir": "./data",
  "projects": [
    {
      "name": "MyApp",
      "path": "C:/Projects/MyApp",
      "vcs": "git",
      "rules": ["AGENTS.md", "CLAUDE.md"]
    }
  ]
}
```

- `logs_dir`: 대화 목록(`threads.json`)과 대화별 기록(`.jsonl`)을 저장할 로컬 폴더 (기본 `./logs`, `~` 경로 지원)
- `data_dir`: 세션·사용량·도구 상태 등 실행 데이터를 저장할 로컬 폴더 (기본 `./data`, `~` 경로 지원)
- `host`: 기본값은 `127.0.0.1`(이 컴퓨터에서만 접속). 같은 공유기(LAN)의 다른 기기에서 접속하려면 `"0.0.0.0"`으로 설정하세요 (`"allow": "lan"`이 기본이므로 외부 인터넷 접속은 차단됩니다).
- `CHARTER.md`: 세 AI가 모든 응답 전에 함께 읽는 공통 협업 규칙(MAGI 헌장)입니다.

---

## 선택 연동 기능

- **Google Sheets / Docs 공용 API CLI (`tools/gdoc_tool.py`)**: `data/gcal_client.json`에 Google OAuth 데스크톱 클라이언트 JSON을 두고 `python3 tools/gdoc_tool.py auth`로 1회 승인하면, 세 AI 모두 브라우저 없이 Google Sheets/Docs를 읽고 수정할 수 있습니다.
- **Google Calendar 연동 (`server/gcal.py`)**: 같은 OAuth 클라이언트로 `python3 server/gcal.py auth`를 실행하면 전용 캘린더(`MAGI`)와 일정을 연동할 수 있습니다.

---

## 폴더 구조

```text
server/magi.py         허브 메인 (HTTP/SSE 서버, 순차·동시 실행, CLI 호출, git 체크포인트)
server/live_output.py  실시간 스트리밍 출력 파서 및 파이프 캡처
server/guard.py        위험 동작 차단 및 승인 요청 가드 (PreToolUse 훅)
server/proposals.py    제안서 자동 진행 엔진
server/gcal.py         Google Calendar 연동 (선택)
web/index.html         단일 파일 웹 채팅 UI
tools/gdoc_tool.py     세 AI 공용 Google Sheets/Docs API CLI (선택)
MAGI.command / .app    macOS 실행 런처
MAGI.bat / .ps1        Windows 실행 런처
CHARTER.md             MAGI 헌장 (AI 공통 규칙)
config.json            기본 프로젝트·에이전트 설정
logs/<프로젝트>/        대화 기록 (로컬 저장, git 제외)
data/                  실행 상태·토큰·세션 (로컬 저장, git 제외)
```

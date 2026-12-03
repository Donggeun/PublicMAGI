"""MAGI 제안서 v2 — 승인 뒤 PM 분배, 담당 제작, BP 점검, 완료까지를 기계적으로 진행한다.

원칙
  - 생각은 AI(PM·담당·점검자)가 하고, 이 모듈은 정해진 규칙대로 부르고 기록만 한다.
  - 제안서 파일(Docs/Proposals/P-NNN.md)이 체크리스트 원본이다. 진행 상태는 data/proposals/<프로젝트>/P-NNN.json.
  - 작업은 각 AI가 자기 작업 방에서 동시에 한다(안방 작업자). 분배·점검·투표는 한 명씩. 체크는 MAGI가 한다.
  - 사양: Docs/Proposals/README.md

hub(magi 모듈)는 init()에서 받는다. magi.py가 __main__으로 실행되므로 순환 import를 피하려는 것이다.
"""
from __future__ import annotations

import json
import random
import re
import threading
import time
import uuid
from pathlib import Path

H = None                    # magi 모듈 (init에서 설정)
LOCK = threading.RLock()    # 엔진 상태·제안서 파일 쓰기 보호
TICK_SECONDS = float(__import__('os').environ.get('MAGI_PROPOSAL_TICK', 4))
MAX_ATTEMPTS = 3            # 담당이 자기 항목을 못 끝낸 횟수 → PM 정리
MAX_LAPS = 3                # 점검 바퀴 → 투표
MAX_PM_FIX = 1              # PM 정리 뒤에도 또 막히면 일시정지
DISTRIBUTE_TRIES = 2
RETRY_EXHAUSTED_AFTER = float(__import__('os').environ.get('MAGI_EXHAUSTED_RETRY', 3600))

STATE_DRAFT, STATE_RUN, STATE_DONE, STATE_PAUSE = "초안", "진행 중", "완료", "일시정지"
STATE_ALIASES = {"제작 중": STATE_RUN, "진행중": STATE_RUN, "작성 중": STATE_DRAFT}
HEADER_KEYS = ["상태", "작성", "PM", "PM 추천", "참여 AI", "출처 대화", "만든 날"]

SECTION_RE = re.compile(r"^###\s+(.+?)\s*(?:→|->)\s*(BP\s*\d+)\s*$")
ITEM_RE = re.compile(r"^(\s*-\s*\[)([ xX])(\]\s*\[([A-Za-z]{1,3}\d{1,3})\]\s*)(.*)$")
HEADER_RE = re.compile(r"^(상태|작성|PM 추천|PM|참여 AI|출처 대화|만든 날)\s*:\s*(.*)$")
REVIEW_RE = re.compile(r"^\s*[*_`>]*\s*점검\s*[:：]\s*(통과|고침|보류)\s*(?:[—–\-:：]\s*(.*))?$", re.MULTILINE)
VOTE_RE = re.compile(r"^\s*[*_`>]*\s*투표\s*[:：]\s*(넘어감|보류)\s*(?:[—–\-:：]\s*(.*))?$", re.MULTILINE)
SCORE_RE = re.compile(r"^\s*점수\s*[:：]\s*\+1\s*([^\s—–\-]+)", re.MULTILINE)


# ---------------------------------------------------------------- 파일 위치

def init(hub) -> None:
    global H
    H = hub
    threading.Thread(target=_ticker, daemon=True, name="proposals").start()


def prop_dir(project: str) -> Path | None:
    return H.doc_dir(project, "proposals")


def state_dir(project: str) -> Path:
    d = H.DATA / "proposals" / project
    d.mkdir(parents=True, exist_ok=True)
    return d


def prop_path(project: str, pid: str) -> Path | None:
    d = prop_dir(project)
    if not d or not re.fullmatch(r"P-\d{3,4}", pid or ""):
        return None
    return d / f"{pid}.md"


# ---------------------------------------------------------------- 파싱

def agent_id(word: str) -> str | None:
    w = (word or "").strip()
    return H.agent_by_word(w) if w else None


def parse(text: str) -> dict:
    """제안서 마크다운 → 제목·머리말·구간·항목. 형식 오류는 errors에 모은다."""
    lines = text.splitlines()
    title = next((ln[2:].strip() for ln in lines if ln.startswith("# ")), "")
    header: dict[str, str] = {}
    sections: list[dict] = []
    items: list[dict] = []
    errors: list[str] = []
    in_check = False
    cur = None
    for i, ln in enumerate(lines):
        if not in_check and not sections:
            m = HEADER_RE.match(ln.strip())
            if m and m.group(1) not in header:
                header[m.group(1)] = m.group(2).strip()
        if ln.startswith("## "):
            in_check = ln[3:].strip().startswith("체크리스트")
            cur = None
            continue
        if not in_check:
            continue
        m = SECTION_RE.match(ln.strip())
        if m:
            cur = {"name": m.group(1).strip(), "bp": re.sub(r"\s+", "", m.group(2)).upper(), "items": [], "line": i}
            sections.append(cur)
            continue
        if ln.startswith("### "):
            cur = {"name": ln[4:].strip(), "bp": "", "items": [], "line": i}
            sections.append(cur)
            continue
        m = ITEM_RE.match(ln)
        if m:
            body = m.group(5)
            task, _, meta = body.partition(" — ")
            fields = {}
            for part in meta.split(" · "):
                k, sep, v = part.partition(":")
                if sep:
                    fields[k.strip()] = v.strip()
            owner = fields.get("담당", "")
            item = {"id": m.group(4), "done": m.group(2).lower() == "x", "task": task.strip(),
                    "owner": owner, "owner_id": agent_id(owner),
                    "files": [f.strip() for f in fields.get("파일", "").split(",") if f.strip()],
                    "verify": fields.get("검증", ""), "line": i,
                    "bp": cur["bp"] if cur else "", "section": cur["name"] if cur else ""}
            if cur is None:
                errors.append(f"[{item['id']}] 구간(### 이름 → BPn) 밖에 있습니다.")
            else:
                cur["items"].append(item)
            items.append(item)
    state = header.get("상태", STATE_DRAFT)
    state = STATE_ALIASES.get(state, state)
    seen = set()
    for it in items:
        if it["id"] in seen:
            errors.append(f"항목 ID [{it['id']}]가 겹칩니다.")
        seen.add(it["id"])
    bps = [s["bp"] for s in sections if s["bp"]]
    if len(bps) != len(set(bps)):
        errors.append("BP 이름이 겹치는 구간이 있습니다.")
    participants, participant_errors = parse_participants(header.get("참여 AI", "전체"))
    errors.extend(participant_errors)
    return {"title": title, "header": header, "state": state, "sections": sections, "items": items,
            "participants": participants, "participant_errors": participant_errors, "errors": errors}


def parse_participants(value: str) -> tuple[list[str], list[str]]:
    if value.strip() == "전체":
        return list(H.AGENT_IDS), []
    words = [w.strip() for w in re.split(r"[,/]", value) if w.strip()]
    ids = [agent_id(w) for w in words]
    if not words or any(a not in H.AGENT_IDS for a in ids):
        return [], ["참여 AI는 전체 또는 AI 이름을 쉼표로 구분해 한 명 이상 지정해 주세요."]
    return [a for a in H.AGENT_IDS if a in ids], []


def participant_pool(doc: dict) -> list[str]:
    return [a for a in available() if a in doc["participants"]]


def assignment_errors(doc: dict) -> list[str]:
    """제작에 들어가려면 필요한 것: 구간마다 BP, 항목마다 AI 담당·파일·검증."""
    errs = list(doc["errors"])
    if not doc["items"]:
        errs.append("체크리스트 항목이 없습니다.")
    for s in doc["sections"]:
        if not s["bp"]:
            errs.append(f"구간 '{s['name']}'에 BP가 없습니다 (### 이름 → BP1 형식).")
        if not s["items"]:
            errs.append(f"구간 '{s['name']}'에 항목이 없습니다.")
    for it in doc["items"]:
        if not it["owner_id"]:
            errs.append(f"[{it['id']}] 담당이 AI(클로드·코덱스·제미나이)가 아닙니다: '{it['owner'] or '없음'}'")
        if not it["files"]:
            errs.append(f"[{it['id']}] 파일이 없습니다.")
        if not it["verify"]:
            errs.append(f"[{it['id']}] 검증이 없습니다.")
    return errs


# ---------------------------------------------------------------- 파일 고치기 (엔진 전용, 줄 단위)

def set_header(text: str, key: str, value: str) -> str:
    lines = text.splitlines()
    for i, ln in enumerate(lines):
        m = HEADER_RE.match(ln.strip())
        if m and m.group(1) == key:
            lines[i] = f"{key}: {value}"
            return "\n".join(lines) + ("\n" if text.endswith("\n") else "")
        if ln.startswith("## "):
            break
    # 없으면 제목 다음 머리말 블록 끝에 넣는다.
    insert = 1
    for i, ln in enumerate(lines[1:], 1):
        if HEADER_RE.match(ln.strip()):
            insert = i + 1
        elif ln.startswith("## "):
            break
    if insert == 1 and len(lines) > 1 and not lines[1].strip():
        insert = 2
    lines.insert(insert, f"{key}: {value}")
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


def set_item(text: str, item_id: str, done: bool | None = None, owner: str | None = None) -> str:
    lines = text.splitlines()
    for i, ln in enumerate(lines):
        m = ITEM_RE.match(ln)
        if m and m.group(4) == item_id:
            mark = m.group(2) if done is None else ("x" if done else " ")
            body = m.group(5)
            if owner is not None:
                if re.search(r"담당\s*:\s*[^·]*", body):
                    body = re.sub(r"(담당\s*:\s*)[^·]*?(\s*(?:·|$))", lambda mm: f"{mm.group(1)}{owner}{mm.group(2)}", body, count=1)
                else:
                    body += (" · " if " — " in body else " — ") + f"담당: {owner}"
            lines[i] = f"{m.group(1)}{mark}{m.group(3)}{body}"
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


def append_to_section(text: str, heading: str, line: str) -> str:
    lines = text.rstrip("\n").splitlines()
    idx = next((i for i, ln in enumerate(lines) if ln.strip() == f"## {heading}"), None)
    if idx is None:
        lines += ["", f"## {heading}", "", line]
    else:
        end = next((j for j in range(idx + 1, len(lines)) if lines[j].startswith("## ")), len(lines))
        while end > idx + 1 and not lines[end - 1].strip():
            end -= 1
        if end == idx + 1:
            lines.insert(end, "")
            end += 1
        lines.insert(end, line)
    return "\n".join(lines) + "\n"


def read_text(project: str, pid: str) -> str:
    p = prop_path(project, pid)
    return p.read_text(encoding="utf-8") if p and p.exists() else ""


def write_text(project: str, pid: str, text: str) -> None:
    p = prop_path(project, pid)
    if p:
        H.atomic_write(p, text)


def log_line(project: str, pid: str, msg: str) -> None:
    """제안서 `## 진행 기록`과 엔진 기록 파일(P-NNN.log.jsonl)에 한 줄 남긴다.
    진행 상태 파일(P-NNN.json)은 건드리지 않는다. 호출한 쪽이 들고 있는 run을 덮어쓰지 않게 하려는 것이다."""
    stamp = time.strftime("%m-%d %H:%M")
    with LOCK:
        text = read_text(project, pid)
        if text:
            write_text(project, pid, append_to_section(text, "진행 기록", f"- {stamp} {msg}"))
        with open(state_dir(project) / f"{pid}.log.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": time.time(), "text": msg}, ensure_ascii=False) + "\n")
    H.BUS.emit({"type": "proposals", "project": project})


def read_log(project: str, pid: str, n: int = 80) -> list[dict]:
    f = state_dir(project) / f"{pid}.log.jsonl"
    if not f.exists():
        return []
    out = []
    for ln in f.read_text(encoding="utf-8").splitlines()[-n:]:
        try:
            out.append(json.loads(ln))
        except ValueError:
            pass
    return out


# ---------------------------------------------------------------- 진행 상태 파일

def run_path(project: str, pid: str) -> Path:
    return state_dir(project) / f"{pid}.json"


def load_run(project: str, pid: str) -> dict | None:
    f = run_path(project, pid)
    try:
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else None
    except ValueError:
        return None


def save_run(project: str, pid: str, run: dict) -> None:
    run["updated"] = time.time()
    H.atomic_write(run_path(project, pid), json.dumps(run, ensure_ascii=False, indent=1))


def issued_numbers(project: str) -> set[int]:
    f = state_dir(project) / "issued.json"
    try:
        return set(json.loads(f.read_text(encoding="utf-8"))) if f.exists() else set()
    except ValueError:
        return set()


def next_pid(project: str) -> str:
    d = prop_dir(project)
    used = issued_numbers(project)
    if d:
        used |= {int(m.group(1)) for f in d.glob("P-*.md") if (m := re.fullmatch(r"P-(\d+)\.md", f.name))}
    n = max(used or {0}) + 1
    used.add(n)
    H.atomic_write(state_dir(project) / "issued.json", json.dumps(sorted(used)))
    return f"P-{n:03d}"


# ---------------------------------------------------------------- AI 명단 (소진)

def available() -> list[str]:
    """지금 부를 수 있는 AI. 한도 소진으로 빠진 지 1시간이 지난 AI는 다시 넣어 본다(사용자가 뺀 AI는 제외)."""
    out = []
    for aid in H.AGENT_IDS:
        if not H.PREFS.exhausted(aid):      # 초기화 시각을 알면 그때 저절로 풀린다
            out.append(aid)
            continue
        p = H.PREFS.get(aid)
        if p.get("exhausted_until"):
            continue                          # 정확한 시각을 아니까 그때까지 기다린다
        if p.get("reason") != H.MANUAL_OUT and time.time() - float(p.get("exhausted_at") or 0) > RETRY_EXHAUSTED_AFTER:
            H.PREFS.set(aid, exhausted=False, reason="", exhausted_at=None)
            out.append(aid)
    return out


def name(aid: str) -> str:
    return H.AGENTS.get(aid, {}).get("name", aid)


# ---------------------------------------------------------------- PM 선정

def score_counts(project: str, tid: str) -> dict[str, int]:
    """출처 대화에서 AI가 받은 점수(`점수: +1 이름`, 자기 득점 제외)."""
    counts: dict[str, int] = {}
    if not tid or not H.STORE.thread(project, tid):
        return counts
    for m in H.STORE.all(project, tid):
        if m.get("role") != "agent":
            continue
        tail = m.get("text", "").rsplit("\n---", 1)
        if len(tail) < 2:
            continue
        for w in SCORE_RE.findall(tail[1]):
            aid = agent_id(w)
            if aid and aid != m.get("agent"):
                counts[aid] = counts.get(aid, 0) + 1
    return counts


def choose_pm(project: str, doc: dict, exclude: set[str] | None = None) -> tuple[str | None, str]:
    """PM 칸 → PM 추천 칸 → 출처 대화 점수 → 무작위. 명단에 없는 AI는 건너뛴다."""
    pool = [a for a in participant_pool(doc) if a not in (exclude or set())]
    if not pool:
        return None, "부를 수 있는 AI가 없습니다"
    for key, why in (("PM", "PM 칸 지정"), ("PM 추천", "PM 추천")):
        for w in re.split(r"[,/]", doc["header"].get(key, "")):
            aid = agent_id(w)
            if aid in pool:
                return aid, why
    counts = {a: c for a, c in score_counts(project, doc["header"].get("출처 대화", "")).items() if a in pool}
    if counts:
        top = max(counts.values())
        best = [a for a, c in counts.items() if c == top]
        if len(best) == 1:
            return best[0], f"출처 대화 점수 {top}점"
    return random.choice(pool), "무작위"


# ---------------------------------------------------------------- 목록·조회

def list_all(project: str) -> dict:
    d = prop_dir(project)
    if not d:
        return {"configured": False, "items": []}
    out = []
    for f in sorted(d.glob("P-*.md")):
        try:
            doc = parse(f.read_text(encoding="utf-8"))
        except OSError:
            continue
        pid = f.stem
        run = load_run(project, pid) or {}
        state = STATE_PAUSE if run.get("status") == "paused" else doc["state"]
        done = sum(1 for it in doc["items"] if it["done"])
        out.append({"id": pid, "title": doc["title"] or pid, "state": state, "pm": doc["header"].get("PM", ""),
                    "done": done, "total": len(doc["items"]), "has_run": bool(run),
                    "phase": run.get("phase", ""), "bp": run.get("bp", ""), "updated": f.stat().st_mtime,
                    "started": run.get("started"), "finished": run.get("finished"), "bps": len(doc["sections"])})
    return {"configured": True, "items": out, "agents": [{"id": a, "name": name(a)} for a in H.AGENT_IDS]}


def detail(project: str, pid: str) -> dict | None:
    text = read_text(project, pid)
    if not text:
        return None
    doc = parse(text)
    run = load_run(project, pid) or {}
    state = STATE_PAUSE if run.get("status") == "paused" else doc["state"]
    p = prop_path(project, pid)
    return {"id": pid, "text": text, "title": doc["title"], "state": state, "header": doc["header"],
            "sections": doc["sections"], "errors": doc["errors"], "assign_errors": assignment_errors(doc),
            "run": {k: run.get(k) for k in ("status", "phase", "bp", "lap", "pm", "pm_reason", "rooms",
                                             "paused_reason", "attempts", "votes")}
                   | {"log": read_log(project, pid),
                      "jobs": {a: {"kind": w.get("kind"), "at": w.get("at"), "items": w.get("items", []),
                                   "busy": H.RUNNER.busy(f"{project}/{w.get('room')}")}
                               for a, w in (run.get("jobs") or {}).items()}},
            "path": str(p.relative_to(H.project_path(H.PROJECTS[project]))) if p else "",
            "mtime": p.stat().st_mtime if p else 0, "available": available(), "participants": doc["participants"]}


TEMPLATE = """# {title}

상태: 초안
작성: {author}
PM: {pm}
PM 추천:
참여 AI: 전체
출처 대화: {source}
만든 날: {date}

## 목표

무엇을 왜 만드는지.

## 설계

담당끼리 맞물리는 약속(클래스·데이터 형식·호출 방법). PM이 분배 때 적는다.

## 체크리스트

### 구간 1 → BP1
- [ ] [A1] 할 일 — 담당: · 파일: · 검증:

## 미해결 메모

## 진행 기록
"""


# ---------------------------------------------------------------- 사용자 화면 동작

def handle(project: str, body: dict) -> tuple[int, dict]:
    act = body.get("action")
    pid = body.get("id", "")
    with LOCK:
        if act == "create":
            d = prop_dir(project)
            if not d:
                return 400, {"error": "config.json의 docs.proposals 폴더가 없습니다."}
            title = (body.get("title") or "").strip()[:80] or "새 제안서"
            pid = next_pid(project)
            text = TEMPLATE.format(title=title, author="사용자", pm=pm_label(body.get("pm", "")),
                                   source=body.get("source", ""), date=time.strftime("%Y-%m-%d"))
            write_text(project, pid, text)
            H.BUS.emit({"type": "proposals", "project": project})
            return 200, {"ok": True, "id": pid}
        p = prop_path(project, pid)
        if not p or not p.exists():
            return 404, {"error": "제안서를 찾지 못했습니다."}
        text = p.read_text(encoding="utf-8")
        doc = parse(text)
        run = load_run(project, pid)
        if act == "set_participants":
            selected = body.get("participants")
            if (not isinstance(selected, list) or not selected
                    or any(not isinstance(a, str) or a not in H.AGENT_IDS for a in selected)):
                return 400, {"error": "참여 AI를 한 명 이상 올바르게 선택해 주세요."}
            new = set_header(text, "참여 AI", ", ".join(name(a) for a in H.AGENT_IDS if a in selected))
        elif act == "save":
            new = body.get("text", "")
        else:
            new = None
        if new is not None:
            if not new.strip():
                return 400, {"error": "빈 내용은 저장하지 않습니다."}
            new_doc = parse(new)
            if new_doc["participant_errors"]:
                return 400, {"error": " / ".join(new_doc["participant_errors"])}
            if act == "save" and body.get("mtime") and abs(float(body["mtime"]) - p.stat().st_mtime) > 0.001:
                return 409, {"error": "그사이 다른 곳(AI 등)에서 파일이 바뀌었습니다. 다시 불러온 뒤 고쳐 주세요."}
            if new_doc["participants"] != doc["participants"]:
                if run and (run.get("status") == "running" or any(
                        H.RUNNER.busy(f"{project}/{w.get('room')}") for w in (run.get("jobs") or {}).values())):
                    return 409, {"error": "먼저 일시정지하고 작업자가 멈춘 뒤 참여 AI를 바꿔 주세요."}
                if run and run.get("status") == "paused":
                    # 멈춘 작업은 재개 시 남은 항목부터 다시 맡긴다. 이전 점검·투표는 새 명단에 적용하지 않는다.
                    run.update(jobs={}, reviewed=[], votes={}, hold=None, lap=1, lap_fixes=[], prev_fixes=[])
                    if run.get("pm") not in new_doc["participants"]:
                        run.update(pm=None, pm_reason="참여 AI 변경")
                    if run.get("phase") in ("review", "vote"):
                        run["phase"] = "work"
                    save_run(project, pid, run)
                if agent_id(new_doc["header"].get("PM", "")) not in new_doc["participants"]:
                    new = set_header(new, "PM", "자동")
        if act == "save":
            old_state = doc["header"].get("상태", STATE_DRAFT)
            if parse(new)["header"].get("상태", STATE_DRAFT) != old_state:
                new = set_header(new, "상태", old_state)   # 상태 줄은 MAGI만 바꾼다
            write_text(project, pid, new)
        elif act == "set_participants":
            write_text(project, pid, new)
            log_line(project, pid, "참여 AI 변경: " + ", ".join(name(a) for a in new_doc["participants"]))
        elif act == "set_pm":
            label = pm_label(body.get("pm", ""))
            if agent_id(label) and agent_id(label) not in doc["participants"]:
                return 400, {"error": "PM은 이 제안서의 참여 AI 중에서 선택해 주세요."}
            write_text(project, pid, set_header(text, "PM", label))
            if run and run.get("status") in ("running", "paused") and agent_id(label):
                run.update(pm=agent_id(label), pm_reason="사용자 지정")
                save_run(project, pid, run)
                log_line(project, pid, f"PM을 {label}(으)로 바꿈 (사용자)")
        elif act == "approve":
            return approve(project, pid)
        elif act == "pause":
            if not run or run.get("status") != "running":
                return 409, {"error": "진행 중이 아닙니다."}
            run.update(status="paused", paused_reason="사용자가 일시정지")
            save_run(project, pid, run)
            for w in (run.get("jobs") or {}).values():      # 일하던 작업자도 멈춘다. 재개하면 이어서 맡긴다.
                H.RUNNER.stop(f"{project}/{w.get('room')}")
            log_line(project, pid, "일시정지 (사용자)")
        elif act == "resume":
            if not run or run.get("status") != "paused":
                return 409, {"error": "일시정지 상태가 아닙니다."}
            run.update(status="running", paused_reason="", attempts={}, pm_fixes={},
                       lap=1, reviewed=[], lap_fixes=[], prev_fixes=[], votes={}, hold=None, tries=0)
            if run.get("phase") in ("review", "vote"):
                run["phase"] = "work"
            save_run(project, pid, run)
            write_text(project, pid, set_header(read_text(project, pid), "상태", STATE_RUN))
            log_line(project, pid, "재개 (사용자)")
        elif act == "delete":
            if run and run.get("status") == "running":
                return 409, {"error": "진행 중인 제안서는 먼저 일시정지한 뒤 지워 주세요."}
            p.unlink()
            run_path(project, pid).unlink(missing_ok=True)
        else:
            return 400, {"error": "알 수 없는 동작"}
    H.BUS.emit({"type": "proposals", "project": project})
    return 200, {"ok": True, "id": pid}


def pm_label(v: str) -> str:
    aid = agent_id(v) if v and v != "auto" else None
    return name(aid) if aid else "자동"


def approve(project: str, pid: str) -> tuple[int, dict]:
    text = read_text(project, pid)
    doc = parse(text)
    if doc["state"] not in (STATE_DRAFT, STATE_RUN):
        return 409, {"error": f"'{doc['state']}' 상태는 승인할 수 없습니다."}
    run = load_run(project, pid)
    if run and run.get("status") in ("running", "paused"):
        return 409, {"error": "이미 진행 중입니다."}
    if doc["errors"] or not doc["items"]:
        return 400, {"error": "형식 오류: " + " / ".join(doc["errors"] or ["체크리스트 항목이 없습니다."])}
    pm, why = choose_pm(project, doc)
    if not pm:
        return 409, {"error": "선택한 참여 AI 중 지금 부를 수 있는 AI가 없습니다(소진·참여 제외)."}
    ready = not assignment_errors(doc)
    run = {"pid": pid, "status": "running", "phase": "work" if ready else "distribute", "pm": pm, "pm_reason": why,
           "bp": first_open_bp(doc), "lap": 1, "reviewed": [], "lap_fixes": [], "prev_fixes": [], "votes": {},
           "attempts": {}, "pm_fixes": {}, "tries": 0, "rooms": {}, "jobs": {},
           "started": time.time()}
    save_run(project, pid, run)
    text = set_header(text, "상태", STATE_RUN)
    text = set_header(text, "PM", name(pm))
    write_text(project, pid, text)
    log_line(project, pid, f"승인. PM: {name(pm)} ({why})" + ("" if ready else " — 분배부터 시작"))
    H.BUS.emit({"type": "threads", "project": project})
    return 200, {"ok": True, "id": pid, "pm": pm}


def first_open_bp(doc: dict) -> str:
    for s in doc["sections"]:
        if any(not it["done"] for it in s["items"]):
            return s["bp"]
    return doc["sections"][0]["bp"] if doc["sections"] else ""


# ---------------------------------------------------------------- 엔진
# 일하는 방식
#   - 각 AI는 자기 작업 방("P-NNN · 클로드")에서 자기 몫을 동시에 한다(안방 작업자). MAGI는 띄우고 지켜보기만 한다.
#   - 작업자는 제안서 파일을 고치지 않는다. 끝나면 `완료: A1, A2`로 보고하고, MAGI가 확인해 체크한다.
#   - BP의 항목이 모두 체크되면 MAGI가 한 번 커밋하고 PM에게 보고한다 → PM부터 점검.
#   - 분배·PM 정리·점검·투표는 한 번에 한 명씩(서로의 수정이 엇갈리지 않게) 각자의 방에서 한다.

def _ticker() -> None:
    while True:
        time.sleep(TICK_SECONDS)
        try:
            tick_all()
        except Exception as e:      # 엔진이 죽으면 모든 제안서가 멈추므로 기록만 하고 계속 돈다
            print(f"[제안서 엔진 오류] {e!r}")


def tick_all() -> None:
    for project in list(H.PROJECTS):
        if not prop_dir(project):
            continue
        for f in sorted(state_dir(project).glob("P-*.json")):
            run = load_run(project, f.stem)
            if run and run.get("status") == "running":
                with LOCK:
                    step(project, f.stem)


def section(doc: dict, bp: str) -> dict | None:
    return next((s for s in doc["sections"] if s["bp"] == bp), None)


def next_bp(doc: dict, bp: str) -> str:
    bps = [s["bp"] for s in doc["sections"]]
    return bps[bps.index(bp) + 1] if bp in bps and bps.index(bp) + 1 < len(bps) else ""


def pause(project: str, pid: str, run: dict, reason: str) -> None:
    run.update(status="paused", paused_reason=reason)
    save_run(project, pid, run)
    write_text(project, pid, set_header(read_text(project, pid), "상태", STATE_PAUSE))
    log_line(project, pid, f"일시정지: {reason}")
    H.BUS.emit({"type": "proposals", "project": project, "notice": f"{pid} 일시정지: {reason}"})


def room(project: str, pid: str, run: dict, agent: str) -> str:
    """그 AI의 작업 방(대화). 제안서마다 AI당 하나 — 세션이 이어져 앞 BP에서 읽은 코드를 기억한다."""
    rooms = run.setdefault("rooms", {})
    tid = rooms.get(agent)
    if tid and H.STORE.thread(project, tid):
        return tid
    t = H.STORE.create_thread(project, f"{pid} · {name(agent)}"[:40])
    with H.STORE.lock:
        t["proposal"] = pid
        t["room"] = agent
        H.STORE._save_index(project)
    rooms[agent] = t["id"]
    save_run(project, pid, run)
    H.BUS.emit({"type": "threads", "project": project})
    return t["id"]


def jobs_of(run: dict) -> dict:
    jobs = run.setdefault("jobs", {})
    if run.get("waiting"):          # 예전 형식(한 명씩 기다리던 v2 초기) → 작업 목록으로 옮긴다
        w = run.pop("waiting")
        w.setdefault("room", run.get("thread"))
        jobs[w["agent"]] = w
    run.pop("waiting", None)
    return jobs


def step(project: str, pid: str) -> None:
    """한 번 깨어날 때: 끝난 작업자의 결과를 반영하고, 다음에 할 일을 보낸다."""
    run = load_run(project, pid)
    if not run or run.get("status") != "running":
        return
    for agent in list(jobs_of(run)):
        run = load_run(project, pid) or run
        jobs = jobs_of(run)
        w = jobs.get(agent)
        if not w:
            continue
        if H.RUNNER.busy(f"{project}/{w['room']}"):
            continue
        if pending_approval(project, w["room"], w):
            continue        # 위험 동작 승인 카드가 결정될 때까지 그 작업자만 기다린다
        res = collect(project, w)
        jobs.pop(agent, None)
        save_run(project, pid, run)
        absorb(project, pid, run, w, res)
        run = load_run(project, pid) or run
        if run.get("status") != "running":
            return
    run = load_run(project, pid) or run
    if jobs_of(run) and run.get("phase") != "work":
        return              # 분배·점검·투표는 한 명씩
    text = read_text(project, pid)
    if not text:
        pause(project, pid, run, "제안서 파일이 없습니다")
        return
    decide(project, pid, run, parse(text))


def pending_approval(project: str, tid: str, w: dict) -> bool:
    for m in H.STORE.all(project, tid)[w["from"]:]:
        if m.get("approval") and not H.approval_decided(project, tid, m["id"]):
            return True
    return False


def file_hashes(project: str, files: list[str]) -> dict:
    root = H.project_path(H.PROJECTS[project])
    out = {}
    for f in files:
        try:
            out[f] = H.hashlib.sha1((root / f).read_bytes()).hexdigest()
        except OSError:
            out[f] = None
    return out


def collect(project: str, w: dict) -> dict:
    """작업자가 남긴 답과 실패 여부, 그리고 지켜보던 파일 중 바뀐 것."""
    msgs = H.STORE.all(project, w["room"])[w["from"]:]
    reply = next((m for m in reversed(msgs) if m.get("role") == "agent" and m.get("agent") == w["agent"]), None)
    err = next((m for m in reversed(msgs) if m.get("error") and m.get("agent") == w["agent"]), None)
    if reply and err and msgs.index(err) < msgs.index(reply):
        err = None
    text = reply["text"] if reply else ""
    limit = bool(err and H.LIMIT_RE.search(err.get("text", "")))
    stopped = bool(err and "작업을 멈췄습니다" in err.get("text", ""))
    before = w.get("before") or {}
    after = file_hashes(project, list(before))
    files = [f for f in before if after.get(f) != before[f]]
    return {"ok": bool(reply) and not err, "text": text, "error": err["text"] if err else "", "limit": limit,
            "stopped": stopped, "files": files}


def PROJECT_GIT(project: str) -> bool:
    return H.PROJECTS[project].get("vcs", "git") == "git" and not H.MOCK


def dispatch(project: str, pid: str, run: dict, agent: str, kind: str, text: str, watch: list[str] | None = None,
             **extra) -> bool:
    """그 AI의 작업 방에 지시를 남기고 작업자를 띄운다. 이미 일하고 있으면 False."""
    if agent not in parse(read_text(project, pid))["participants"]:
        return False
    jobs = jobs_of(run)
    if agent in jobs:
        return False
    tid = room(project, pid, run, agent)
    if H.RUNNER.busy(f"{project}/{tid}"):
        return False
    msgs = H.STORE.all(project, tid)
    msg = H.STORE.add(project, tid, {"role": "user", "text": text, "targets": [agent], "mode": "worker",
                                      "magi": "proposal", "proposal": pid})
    H.BUS.emit({"type": "message", "project": project, "thread": tid, "message": msg})
    jobs[agent] = {"kind": kind, "agent": agent, "room": tid, "from": len(msgs), "at": time.time(),
                   "before": file_hashes(project, watch or []), **extra}
    save_run(project, pid, run)
    if not H.RUNNER.start_worker(project, tid, agent):
        jobs.pop(agent, None)
        save_run(project, pid, run)
        return False
    H.BUS.emit({"type": "proposals", "project": project})
    return True


def ensure_pm(project: str, pid: str, run: dict, doc: dict) -> str | None:
    pool = participant_pool(doc)
    if run.get("pm") in pool:
        return run["pm"]
    old = run.get("pm")
    pm, why = choose_pm(project, doc, exclude={old} if old else None)
    if not pm:
        return None
    run.update(pm=pm, pm_reason=f"대리 PM ({why})")
    save_run(project, pid, run)
    write_text(project, pid, set_header(read_text(project, pid), "PM", name(pm)))
    log_line(project, pid, f"PM {name(old) if old else '-'} 소진 → 대리 PM {name(pm)}")
    return pm


# ---------------- 결과 반영

DONE_RE = re.compile(r"^\s*[*_`>]*\s*완료\s*[:：]\s*(.+)$", re.MULTILINE)
ITEM_ID_RE = re.compile(r"\b([A-Za-z]{1,3}\d{1,3})\b")


def claimed_done(text: str) -> set[str]:
    out = set()
    for m in DONE_RE.finditer(text or ""):
        out |= {x.upper() for x in ITEM_ID_RE.findall(m.group(1))}
    return out


def files_present(project: str, it: dict) -> bool:
    """검증의 객관적인 최소선: 항목에 적힌 파일이 하나라도 있으면 통과(폴더·패턴은 따지지 않음)."""
    root = H.project_path(H.PROJECTS[project])
    plain = [f for f in it["files"] if not any(c in f for c in "*?") and f not in ("-", "")]
    return not plain or any((root / f).exists() for f in plain)


def absorb(project: str, pid: str, run: dict, w: dict, res: dict) -> None:
    kind, agent = w["kind"], w["agent"]
    if res["limit"]:
        log_line(project, pid, f"{name(agent)} 사용 한도 소진 — 명단에서 뺌")
    elif not res["ok"]:
        log_line(project, pid, f"{name(agent)}: {(res['error'] or '응답 없음')[:140]}")
    text = read_text(project, pid)
    doc = parse(text)
    if kind == "distribute":
        if not res["limit"]:
            run["tries"] = run.get("tries", 0) + 1
    elif kind == "work":
        claimed = claimed_done(res["text"]) if res["ok"] else set()
        marked, refused = [], []
        for it in doc["items"]:
            if it["id"] in w.get("items", []) and it["id"] in claimed and not it["done"]:
                if files_present(project, it):
                    text = set_item(text, it["id"], done=True)
                    marked.append(it["id"])
                else:
                    refused.append(it["id"])
        if marked:
            write_text(project, pid, text)
            doc = parse(text)
        if refused:
            log_line(project, pid, f"{name(agent)} 완료 보고했지만 파일이 없어 체크 안 함: {', '.join(refused)}")
        done_now = {it["id"] for it in doc["items"] if it["done"]}
        for iid in w.get("items", []):
            if iid in done_now:
                run["attempts"].pop(iid, None)
            elif not res["limit"] and not res.get("stopped"):   # 사용자가 멈춘 것은 실패로 세지 않는다
                run["attempts"][iid] = run["attempts"].get(iid, 0) + 1
        finished = [i for i in w.get("items", []) if i in done_now]
        left = [i for i in w.get("items", []) if i not in done_now]
        if finished:
            log_line(project, pid, f"{name(agent)} 완료: {', '.join(finished)}")
        if left and not res["limit"]:
            log_line(project, pid, f"{name(agent)} 남음: " + ", ".join(f"{i}({run['attempts'].get(i, 0)}/{MAX_ATTEMPTS})" for i in left))
    elif kind == "pm_fix":
        iid = w["item"]
        run["attempts"][iid] = 0
        run["pm_fixes"][iid] = run["pm_fixes"].get(iid, 0) + 1
        log_line(project, pid, f"PM {name(agent)}가 [{iid}] 정리")
    elif kind == "review":
        if res["ok"]:
            m = None
            for m in REVIEW_RE.finditer(res["text"]):
                pass
            verdict = m.group(1) if m else ("고침" if res["files"] else "통과")
            if res["files"] and verdict == "통과":
                verdict = "고침"
            run["reviewed"].append(agent)
            if verdict == "고침":
                run["lap_fixes"].append({"agent": agent, "files": res["files"], "why": (m.group(2) or "") if m else ""})
                log_line(project, pid, f"{run['bp']} 점검 {run['lap']}바퀴: {name(agent)} 고침"
                         + (f" ({', '.join(res['files'][:4])})" if res["files"] else ""))
            elif verdict == "보류":
                run["hold"] = {"agent": agent, "why": (m.group(2) or "") if m else ""}
                log_line(project, pid, f"{run['bp']} 점검: {name(agent)} 보류 — 투표로 넘김")
            else:
                log_line(project, pid, f"{run['bp']} 점검 {run['lap']}바퀴: {name(agent)} 통과")
        elif not res["limit"]:
            run["reviewed"].append(agent)    # 실패한 점검자는 이번 바퀴에서 건너뛴다
    elif kind == "vote":
        m = None
        for m in VOTE_RE.finditer(res["text"] or ""):
            pass
        if m:
            run["votes"][agent] = {"yes": m.group(1) == "넘어감", "why": (m.group(2) or "")[:200]}
        elif not res["limit"]:
            # 투표 줄이 없거나 호출이 실패하면 기권으로 센다 (같은 AI를 계속 부르지 않게).
            run["votes"][agent] = {"abstain": True, "yes": False, "why": "투표 줄 없음" if res["ok"] else "응답 실패"}
    save_run(project, pid, run)


# ---------------- 다음 걸음

def decide(project: str, pid: str, run: dict, doc: dict) -> None:
    if doc["participant_errors"]:
        return pause(project, pid, run, " / ".join(doc["participant_errors"]))
    pool = participant_pool(doc)
    if not pool:
        if run.get("idle_note") != "all_out":
            run["idle_note"] = "all_out"
            save_run(project, pid, run)
            log_line(project, pid, "선택한 참여 AI가 모두 소진·제외 상태 — 참여 AI가 돌아오면 이어 감")
        return
    if run.pop("idle_note", None):
        save_run(project, pid, run)
    phase = run.get("phase")
    if phase == "distribute":
        return do_distribute(project, pid, run, doc)
    sec = section(doc, run.get("bp", ""))
    if not sec:
        run["bp"] = first_open_bp(doc)
        sec = section(doc, run["bp"])
        if not sec:
            return pause(project, pid, run, "체크리스트 구간을 찾지 못했습니다")
    if phase == "work":
        return do_work(project, pid, run, doc, sec, pool)
    if phase == "review":
        return do_review(project, pid, run, doc, sec, pool)
    if phase == "vote":
        return do_vote(project, pid, run, doc, sec, pool)


def rel(project: str, pid: str) -> str:
    p = prop_path(project, pid)
    return str(p.relative_to(H.project_path(H.PROJECTS[project]))) if p else pid


def do_distribute(project: str, pid: str, run: dict, doc: dict) -> None:
    errs = assignment_errors(doc)
    if not errs:
        run.update(phase="work", bp=first_open_bp(doc))
        save_run(project, pid, run)
        log_line(project, pid, "분배 완료 — 작업자 출발")
        return
    if run.get("tries", 0) >= DISTRIBUTE_TRIES:
        return pause(project, pid, run, "PM이 분배를 끝내지 못했습니다: " + "; ".join(errs[:3]))
    pm = ensure_pm(project, pid, run, doc)
    if not pm:
        return
    names = ", ".join(name(a) for a in participant_pool(doc))
    text = (f"[MAGI 제안서 {pid}] 이 제안서의 PM을 맡아 주세요. 지금은 분배 단계입니다.\n"
            f"- 파일: {rel(project, pid)}\n"
            f"- 체크리스트의 모든 항목에 `담당`(지금 쓸 수 있는 AI: {names}), `파일`, `검증`을 적고, "
            f"구간 제목을 `### 이름 → BP1`처럼 정해 주세요. 항목 형식: `- [ ] [A1] 할 일 — 담당: 이름 · 파일: a, b · 검증: 무엇으로 확인`\n"
            f"- 담당들은 각자 자기 방에서 동시에 작업합니다. 그래서 같은 파일을 여러 담당이 나눠 갖지 않게 하고, "
            f"서로 맞물리는 부분(클래스 이름, 데이터 형식, 호출 방법)은 목표 아래 `## 설계` 절에 먼저 적어 주세요.\n"
            f"- 항목 하나는 한 번 맡겨 끝낼 수 있는 크기로, 한 구간(BP)은 함께 점검할 만한 크기로 묶어 주세요. "
            f"사용량을 나누도록 담당을 고르게 배분해 주세요.\n"
            f"- `상태:` 줄과 `## 진행 기록`은 고치지 말아 주세요. 코드는 아직 만들지 않습니다.\n"
            + (f"- 지난번에 남은 문제: {'; '.join(errs[:6])}\n" if run.get("tries") else "")
            + "끝나면 마지막 줄에 `분배: 완료`라고 적어 주세요.")
    dispatch(project, pid, run, pm, "distribute", text)


def bp_checkpoint(project: str, pid: str, run: dict, label: str) -> str:
    cp = H.git_checkpoint(project, f"[MAGI] {pid} {run.get('bp', '')} {label}") if PROJECT_GIT(project) else None
    if cp and cp.get("error"):
        log_line(project, pid, f"커밋 실패: {cp['error'][:160]}")
        return ""
    if cp and cp.get("sha"):
        log_line(project, pid, f"{run.get('bp', '')} {label} 커밋 {cp['short']}")
        return cp.get("text", "")
    return ""


def do_work(project: str, pid: str, run: dict, doc: dict, sec: dict, pool: list[str]) -> None:
    jobs = jobs_of(run)
    todo = [it for it in sec["items"] if not it["done"]]
    if not todo:
        if any(w["kind"] in ("work", "pm_fix") for w in jobs.values()):
            return          # 아직 일하는 작업자가 있다
        report = bp_checkpoint(project, pid, run, "작업")
        run.update(phase="review", lap=1, reviewed=[], lap_fixes=[], prev_fixes=[], votes={}, hold=None,
                   report=report)
        save_run(project, pid, run)
        log_line(project, pid, f"{sec['bp']} 항목 모두 체크 — PM에게 보고, 점검 시작")
        return
    # 소진·명단 밖 담당의 항목은 다른 AI에게 넘긴다 (파일의 담당 칸을 고친다). 일하는 중인 담당은 건드리지 않는다.
    text = read_text(project, pid)
    moved = []
    for it in todo:
        if it["owner_id"] not in pool and it["owner_id"] not in jobs:
            load = {a: sum(1 for x in todo if x["owner_id"] == a) for a in pool}
            to = min(pool, key=lambda a: (load[a], H.AGENT_IDS.index(a)))
            text = set_item(text, it["id"], owner=name(to))
            moved.append(f"[{it['id']}] {it['owner'] or '-'} → {name(to)}")
    if moved:
        write_text(project, pid, text)
        log_line(project, pid, "담당 변경 (소진·담당 없음): " + ", ".join(moved))
        return
    blocked = [it for it in todo if run["attempts"].get(it["id"], 0) >= MAX_ATTEMPTS]
    for it in blocked[:1]:
        iid = it["id"]
        if run["pm_fixes"].get(iid, 0) >= MAX_PM_FIX:
            if not jobs:
                return pause(project, pid, run, f"[{iid}] 항목이 PM 정리 뒤에도 계속 막힙니다")
            break
        pm = ensure_pm(project, pid, run, doc)
        if pm and pm not in jobs:
            msg = (f"[MAGI 제안서 {pid}] PM 요청: 항목 [{iid}]이 담당 {it['owner']}에게 {MAX_ATTEMPTS}번 맡겨졌지만 끝나지 않았습니다.\n"
                   f"- 제안서: {rel(project, pid)} · 항목: {it['task']}\n"
                   f"- 담당의 작업 방 기록과 git diff를 보고, 담당을 바꾸거나 항목을 나누거나 고쳐서 제안서 파일을 수정해 주세요. "
                   f"직접 끝내셔도 됩니다(그러면 그 항목을 `[x]`로 체크).\n"
                   f"끝나면 마지막 줄에 `정리: 완료`라고 적어 주세요.")
            dispatch(project, pid, run, pm, "pm_fix", msg, item=iid)
            return
    skip = {it["id"] for it in blocked}
    notes = memo(read_text(project, pid))
    owners = []
    for it in todo:
        if it["id"] not in skip and it["owner_id"] not in owners:
            owners.append(it["owner_id"])
    for owner in owners:
        if owner in jobs or owner not in pool:
            continue
        mine = [it for it in todo if it["owner_id"] == owner and it["id"] not in skip]
        lines = "\n".join(f"  - [{it['id']}] {it['task']} — 파일: {', '.join(it['files'])} · 검증: {it['verify']}" for it in mine)
        retry = [it["id"] for it in mine if run["attempts"].get(it["id"])]
        others = sorted({name(it["owner_id"]) for it in todo if it["owner_id"] != owner and it["owner_id"]})
        msg = (f"[MAGI 제안서 {pid}] {sec['bp']} '{sec['name']}' 구간에서 맡아 주실 몫입니다.\n{lines}\n"
               f"- 제안서(목표·설계): {rel(project, pid)} — 읽기만 하고 고치지 말아 주세요. 체크는 MAGI가 합니다.\n"
               + (f"- 지금 {', '.join(others)}도 각자 자기 항목을 동시에 작업 중입니다. 맡으신 항목의 파일만 고쳐 주세요.\n" if others else "")
               + "- 구현하고 `검증` 기준으로 직접 확인해 주세요. 오래 걸려도 괜찮으니 끝까지 부탁드립니다.\n"
               + (f"- 이어서 할 항목: {', '.join(retry)}. 이전 시도(다른 AI일 수 있습니다)의 변경을 확인하고 이어서 해 주세요.\n" if retry else "")
               + (f"- 미해결 메모:\n{notes}\n" if notes else "")
               + "마지막에 끝낸 항목을 `완료: A1, A2` 한 줄로, 못 끝낸 항목은 `남음: A3 — 막힌 이유` 줄로 적어 주세요.")
        dispatch(project, pid, run, owner, "work", msg, items=[it["id"] for it in mine])


def memo(text: str) -> str:
    m = re.search(r"^## 미해결 메모\s*\n(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    return m.group(1).strip() if m else ""


def do_review(project: str, pid: str, run: dict, doc: dict, sec: dict, pool: list[str]) -> None:
    if run.get("hold"):
        return start_vote(project, pid, run, "점검자가 보류를 냈습니다")
    if any(not it["done"] for it in sec["items"]):
        # 점검 중 누가 체크를 풀었으면 다시 작업으로 돌아간다.
        run.update(phase="work")
        save_run(project, pid, run)
        log_line(project, pid, f"{sec['bp']} 점검 중 체크가 풀린 항목이 있어 작업으로 돌아감")
        return
    pm = run.get("pm")
    order = ([pm] if pm in pool else []) + [a for a in pool if a != pm]   # PM이 보고를 받고 먼저 점검한다
    left = [a for a in order if a not in run["reviewed"]]
    if left:
        agent = left[0]
        items = "\n".join(f"  - [{it['id']}] {it['task']} — 담당: {it['owner']} · 파일: {', '.join(it['files'])} · 검증: {it['verify']}"
                          for it in sec["items"])
        fixes = "\n".join(f"  - {name(f['agent'])}: {', '.join(f['files']) or '-'} {f['why']}" for f in run["lap_fixes"])
        files = sorted({f for it in sec["items"] for f in it["files"]})
        head = (f"[MAGI 제안서 {pid}] PM 보고: {sec['bp']} '{sec['name']}'의 작업이 모두 끝났습니다. PM으로서 먼저 중간점검을 부탁드립니다.\n"
                if agent == pm and run["lap"] == 1 else
                f"[MAGI 제안서 {pid}] {sec['bp']} '{sec['name']}' 점검 {run['lap']}바퀴째입니다.\n")
        text = (head + f"{items}\n"
                + (f"- 작업 커밋: {run['report']}\n" if run.get("report") else "")
                + f"- 각 항목의 파일을 열어 `검증` 기준으로 확인하고, 항목끼리 제대로 맞물리는지(설계)도 봐 주세요.\n"
                f"- 문제를 찾으면 그 자리에서 직접 고치셔도 됩니다. 단 이 구간의 파일({', '.join(files)})만 고쳐 주세요.\n"
                f"- 크게 갈아엎어야 하는 문제면 고치지 말고 보류로 답해 주세요. 제안서 파일은 고치지 말아 주세요.\n"
                + (f"- 이번 바퀴에 이미 고친 내용:\n{fixes}\n" if fixes else "")
                + "마지막 줄에 정확히 하나를 적어 주세요: `점검: 통과` / `점검: 고침 — 무엇을 왜` / `점검: 보류 — 사유`")
        dispatch(project, pid, run, agent, "review", text, watch=files)
        return
    # 한 바퀴가 끝났다
    if not run["lap_fixes"]:
        return pass_bp(project, pid, run, doc, sec, f"점검 통과 ({run['lap']}바퀴)")
    prev = {f: x["agent"] for x in run.get("prev_fixes", []) for f in x["files"]}
    pingpong = [f for x in run["lap_fixes"] for f in x["files"] if f in prev and prev[f] != x["agent"]]
    if pingpong:
        return start_vote(project, pid, run, f"같은 파일을 번갈아 고침 ({', '.join(sorted(set(pingpong))[:3])})")
    if run["lap"] >= MAX_LAPS:
        return start_vote(project, pid, run, f"{MAX_LAPS}바퀴 동안 고침이 이어짐")
    run.update(lap=run["lap"] + 1, reviewed=[], prev_fixes=run["lap_fixes"], lap_fixes=[])
    save_run(project, pid, run)
    log_line(project, pid, f"{sec['bp']} 고침이 있어 {run['lap']}바퀴째 점검")


def start_vote(project: str, pid: str, run: dict, why: str) -> None:
    run.update(phase="vote", votes={}, vote_reason=why)
    save_run(project, pid, run)
    log_line(project, pid, f"{run['bp']} 투표: {why}")


def do_vote(project: str, pid: str, run: dict, doc: dict, sec: dict, pool: list[str]) -> None:
    left = [a for a in pool if a not in run["votes"]]
    if left:
        agent = left[0]
        fixes = "\n".join(f"  - {name(f['agent'])}: {', '.join(f['files']) or '-'} {f['why']}" for f in run.get("lap_fixes", []))
        hold = run.get("hold") or {}
        text = (f"[MAGI 제안서 {pid}] {sec['bp']} '{sec['name']}' 투표입니다. 사유: {run.get('vote_reason', '')}\n"
                + (f"- 최근 고침:\n{fixes}\n" if fixes else "")
                + (f"- 보류 의견({name(hold.get('agent', ''))}): {hold.get('why', '')}\n" if hold else "")
                + "- 지금 상태로 다음 구간에 넘어가도 되는지 판단해 주세요. 파일은 고치지 말아 주세요.\n"
                  "마지막 줄에 정확히 하나를 적어 주세요: `투표: 넘어감 — 사유` / `투표: 보류 — 사유`")
        return dispatch(project, pid, run, agent, "vote", text)
    votes = {a: v for a, v in run["votes"].items() if a in doc["participants"] and not v.get("abstain")}
    yes = sum(1 for v in votes.values() if v["yes"])
    if not votes:
        return pause(project, pid, run, f"{sec['bp']} 투표에 참여한 AI가 없습니다")
    if yes * 2 > len(votes):
        notes = [f"- {sec['bp']} {name(a)}: {v['why']}" for a, v in votes.items() if not v["yes"] and v["why"]]
        notes += [f"- {sec['bp']} 마지막 고침({name(f['agent'])}): {f['why']}" for f in run.get("lap_fixes", []) if f["why"]]
        if notes:
            text = read_text(project, pid)
            for n in notes:
                text = append_to_section(text, "미해결 메모", n)
            write_text(project, pid, text)
        return pass_bp(project, pid, run, doc, sec, f"투표로 통과 ({yes}/{len(votes)})")
    return pause(project, pid, run, f"{sec['bp']} 투표에서 보류가 과반 ({len(votes) - yes}/{len(votes)})")


def pass_bp(project: str, pid: str, run: dict, doc: dict, sec: dict, how: str) -> None:
    log_line(project, pid, f"{sec['bp']} {how}")
    bp_checkpoint(project, pid, run, "점검")
    nxt = next_bp(doc, sec["bp"])
    if nxt:
        run.update(phase="work", bp=nxt, lap=1, reviewed=[], lap_fixes=[], prev_fixes=[], votes={}, hold=None)
        save_run(project, pid, run)
        return
    run.update(status="done", phase="done", finished=time.time())
    save_run(project, pid, run)
    write_text(project, pid, set_header(read_text(project, pid), "상태", STATE_DONE))
    log_line(project, pid, "모든 BP 통과 — 완료")
    H.BUS.emit({"type": "proposals", "project": project, "notice": f"{pid} 완료",
                "done": {"id": pid, "title": doc.get("title", ""), "items": len(doc.get("items", [])),
                         "bps": len(doc.get("sections", [])), "started": run.get("started"), "finished": run.get("finished")}})

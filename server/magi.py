#!/usr/bin/env python3
"""MAGI 허브 — 1단계 토론방 (+ 대화 나누기·요약 이어가기).

표준 라이브러리만 쓴다 (macOS 기본 python3 3.9 이상에서 동작).
실행: python3 server/magi.py   (MAGI 폴더에서)
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import mimetypes
import os
import socket
import queue
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gcal  # noqa: E402  같은 폴더의 구글 캘린더 모듈
import proposals  # noqa: E402  제안서 v2 엔진 (같은 폴더)
from live_output import LiveOutput, PipeCapture

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
IS_WIN = os.name == "nt"
FORCE_KILL = getattr(signal, "SIGKILL", signal.SIGTERM)


def _exe_stem(cmd: str) -> str:
    """실행 파일 이름에서 확장자(.exe/.cmd/.bat 등)를 뗀 소문자 CLI 이름."""
    if not cmd:
        return ""
    p = Path(cmd)
    return p.stem.lower() if IS_WIN and p.suffix.lower() in (".exe", ".cmd", ".bat", ".com", ".ps1") else p.name


def _win_wrap_cmd(args: list[str]) -> list[str]:
    """Windows에서 .cmd/.bat 래퍼는 CreateProcess로 직접 실행되지 않으므로 cmd /c로 감싼다."""
    if IS_WIN and args and Path(args[0]).suffix.lower() in (".cmd", ".bat"):
        return ["cmd", "/c", *args]
    return args


def _resolve_storage_dir(raw: str | None, default: Path) -> Path:
    if not raw:
        return default
    p = Path(str(raw)).expanduser()
    return p if p.is_absolute() else (ROOT / p).resolve()


# ---------------------------------------------------------------- 설정

def load_config() -> dict:
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    local = ROOT / "config.local.json"  # 개인 설정 덮어쓰기 (git 제외)
    if local.exists():
        over = json.loads(local.read_text(encoding="utf-8"))
        for key, val in over.items():
            if isinstance(val, dict) and isinstance(cfg.get(key), dict):
                for k2, v2 in val.items():
                    if isinstance(v2, dict) and isinstance(cfg[key].get(k2), dict):
                        cfg[key][k2].update(v2)
                    else:
                        cfg[key][k2] = v2
            else:
                cfg[key] = val
    return cfg


CONFIG = load_config()
LOGS = _resolve_storage_dir(CONFIG.get("logs_dir"), ROOT / "logs")
DATA = _resolve_storage_dir(CONFIG.get("data_dir"), ROOT / "data")
gcal.DATA = DATA
gcal.CLIENT_FILE = DATA / "gcal_client.json"
gcal.TOKEN_FILE = DATA / "gcal_token.json"
AGENTS: dict = CONFIG["agents"]            # id -> {name, aliases, command, ...}
AGENT_IDS = list(AGENTS.keys())
PROJECTS = {p["name"]: p for p in CONFIG["projects"]}
MOCK = os.environ.get("MAGI_MOCK") == "1" or CONFIG.get("mock", False)
STARTED = time.time()                      # 서버 코드가 이보다 새로우면 '재시작 필요'
CONFIG_LOADED = time.time()


def reload_config() -> str:
    """config.json을 다시 읽는다. 진행 중인 라운드는 시작할 때 복사해 둔 설정을 그대로 쓴다.

    AI·프로젝트 목록 자체가 바뀌면 여기저기 붙잡힌 참조가 많아 재시작으로 넘긴다."""
    global NAME_PATTERN, CONFIG_LOADED
    try:
        new = load_config()
    except (OSError, ValueError) as e:
        return f"설정 파일을 읽지 못했습니다: {e}"
    if set(new.get("agents", {})) != set(AGENTS) or {p["name"] for p in new.get("projects", [])} != set(PROJECTS):
        return "AI 또는 프로젝트 목록이 바뀌었습니다. 서버를 재시작해야 반영됩니다."
    AGENTS.clear()
    AGENTS.update(new["agents"])
    PROJECTS.clear()
    PROJECTS.update({p["name"]: p for p in new["projects"]})
    new["agents"] = AGENTS
    CONFIG.clear()
    CONFIG.update(new)
    NAME_PATTERN = None
    CONFIG_LOADED = time.time()
    return ""


def project_path(project: dict) -> Path:
    p = Path(project["path"]).expanduser()
    return p if p.is_absolute() else (ROOT / p).resolve()


# ---------------------------------------------------------------- 저장

LOG_BASE = LOGS / "mock" if MOCK else LOGS   # 모의 모드 기록은 실제 대화와 섞이지 않게 따로 둔다
DEFAULT_TITLE = "새 대화"


class Store:
    """프로젝트별 여러 대화(스레드).

    logs/<project>/threads.json    대화 목록
    logs/<project>/<thread>.jsonl  대화 기록
    data/state.json                실행 상태 (첫 발언 순환 등)
    """

    def __init__(self) -> None:
        LOG_BASE.mkdir(parents=True, exist_ok=True)
        DATA.mkdir(exist_ok=True)
        self.lock = threading.RLock()
        self.cache: dict[str, list] = {}
        self.index: dict[str, list] = {}
        for name in PROJECTS:
            d = LOG_BASE / name
            d.mkdir(exist_ok=True)
            f = d / "threads.json"
            self.index[name] = json.loads(f.read_text(encoding="utf-8")) if f.exists() else []
            self._migrate(name)
        sf = DATA / "state.json"
        self.state = json.loads(sf.read_text(encoding="utf-8")) if sf.exists() else {}

    def _migrate(self, project: str) -> None:
        """대화 기능 이전의 기록(logs/<project>.jsonl)을 '첫 대화'로 옮긴다."""
        old = LOG_BASE / f"{project}.jsonl"
        if not old.exists():
            return
        t = self.create_thread(project, "첫 대화")
        old.rename(LOG_BASE / project / f"{t['id']}.jsonl")
        self.cache.pop(f"{project}/{t['id']}", None)
        msgs = self._load(project, t["id"])
        if msgs:
            t["created"] = msgs[0].get("ts", t["created"])
            t["updated"] = msgs[-1].get("ts", t["updated"])
            self._save_index(project)

    # -- 대화 목록
    def _save_index(self, project: str) -> None:
        (LOG_BASE / project / "threads.json").write_text(
            json.dumps(self.index[project], ensure_ascii=False, indent=1), encoding="utf-8")

    def threads(self, project: str) -> list:
        with self.lock:
            has_order = any("order" in t for t in self.index.get(project, []))
            if has_order:
                return sorted((dict(t) for t in self.index[project]), key=lambda t: (t.get("order", 999999), -t.get("updated", 0)))
            return sorted((dict(t) for t in self.index.get(project, [])), key=lambda t: -t["updated"])

    def thread(self, project: str, tid: str) -> dict | None:
        with self.lock:
            return next((t for t in self.index[project] if t["id"] == tid), None)

    def create_thread(self, project: str, title: str = "", source: str | None = None) -> dict:
        now = time.time()
        t = {"id": time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4],
             "title": title.strip() or DEFAULT_TITLE, "created": now, "updated": now}
        if source:
            t["from"] = source
        with self.lock:
            has_order = any("order" in item for item in self.index.get(project, []))
            if has_order:
                min_order = min((item.get("order", 0) for item in self.index[project]), default=0)
                t["order"] = min_order - 1
            self.index[project].append(t)
            self.cache[f"{project}/{t['id']}"] = []
            self._save_index(project)
        return t

    def reorder(self, project: str, thread_ids: list[str]) -> bool:
        with self.lock:
            if project not in self.index:
                return False
            cur = {t["id"]: t for t in self.index[project]}
            new_list = []
            for tid in thread_ids:
                if tid in cur:
                    new_list.append(cur.pop(tid))
            for t in cur.values():
                new_list.append(t)
            for idx, t in enumerate(new_list):
                t["order"] = idx
            self.index[project] = new_list
            self._save_index(project)
            return True

    def rename(self, project: str, tid: str, title: str) -> bool:
        with self.lock:
            t = self.thread(project, tid)
            if not t or not title.strip():
                return False
            t["title"] = title.strip()[:60]
            self._save_index(project)
            return True

    def delete(self, project: str, tid: str) -> bool:
        """대화를 목록에서 빼고 기록·첨부를 logs/<project>/trash/로 옮긴다. 되살릴 때는 손으로 옮겨 놓는다."""
        with self.lock:
            t = self.thread(project, tid)
            if not t or len(self.index[project]) <= 1:
                return False
            base = LOG_BASE / project
            trash = base / "trash" / tid
            trash.mkdir(parents=True, exist_ok=True)
            (trash / "thread.json").write_text(json.dumps(t, ensure_ascii=False, indent=1), encoding="utf-8")
            log = base / f"{tid}.jsonl"
            if log.exists():
                log.rename(trash / log.name)
            files = files_dir(project, tid)
            if files.exists():
                files.rename(trash / "files")
            self.index[project].remove(t)
            self.cache.pop(f"{project}/{tid}", None)
            self._save_index(project)
            return True

    def allow(self, project: str, tid: str, kind: str, remove: bool = False) -> None:
        """이 대화에서 일괄 허용한 승인 종류."""
        with self.lock:
            t = self.thread(project, tid)
            if not t or not kind:
                return
            cur = set(t.get("allow", []))
            cur.discard(kind) if remove else cur.add(kind)
            t["allow"] = sorted(cur)
            self._save_index(project)

    # -- 기록
    def _load(self, project: str, tid: str) -> list:
        key = f"{project}/{tid}"
        if key not in self.cache:
            f = LOG_BASE / project / f"{tid}.jsonl"
            msgs = []
            if f.exists():
                for line in f.read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        try:
                            msgs.append(json.loads(line))
                        except ValueError:
                            pass
            self.cache[key] = msgs
        return self.cache[key]

    def add(self, project: str, tid: str, msg: dict) -> dict:
        msg.setdefault("id", uuid.uuid4().hex[:12])
        msg.setdefault("ts", time.time())
        msg["project"] = project
        msg["thread"] = tid
        if MOCK:
            msg["mock"] = True
        retitled = False
        with self.lock:
            self._load(project, tid).append(msg)
            with open(LOG_BASE / project / f"{tid}.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(msg, ensure_ascii=False) + "\n")
            t = self.thread(project, tid)
            if t:
                t["updated"] = msg["ts"]
                if msg["role"] == "user" and t["title"] == DEFAULT_TITLE:
                    first = msg["text"].strip().splitlines()[0]
                    t["title"] = first[:24] + ("…" if len(first) > 24 else "")
                    retitled = True
                self._save_index(project)
        if retitled:
            BUS.emit({"type": "threads", "project": project})
        return msg

    def revise_from_user(self, project: str, tid: str, mid: str, action: str) -> dict | None:
        """사용자 질문 하나와 그 뒤 대화를 안전하게 잘라 낸다.

        수정·재전송과 삭제 모두 과거 응답을 조용히 덮어쓰지 않는다. 잘린 JSONL
        레코드는 revisions/에 보관해 필요하면 사람이 복구할 수 있게 한다.
        """
        if action not in ("edit", "delete"):
            return None
        with self.lock:
            messages = self._load(project, tid)
            at = next((i for i, m in enumerate(messages)
                       if m.get("id") == mid and m.get("role") == "user"), -1)
            if at < 0:
                return None
            removed, kept = messages[at:], messages[:at]
            stamp = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
            rev = LOG_BASE / project / "revisions" / tid
            rev.mkdir(parents=True, exist_ok=True)
            (rev / f"{stamp}-{action}.json").write_text(
                json.dumps({"action": action, "source_message": mid, "saved_at": time.time(),
                            "messages": removed}, ensure_ascii=False, indent=1), encoding="utf-8")
            log = LOG_BASE / project / f"{tid}.jsonl"
            content = "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in kept)
            tmp = log.with_suffix(".jsonl.tmp")
            tmp.write_text(content, encoding="utf-8")
            tmp.replace(log)
            self.cache[f"{project}/{tid}"] = kept
            t = self.thread(project, tid)
            if t:
                t["updated"] = kept[-1].get("ts", t["created"]) if kept else t["created"]
                self._save_index(project)
            return {"message": removed[0], "removed": len(removed)}

    def all(self, project: str, tid: str) -> list:
        with self.lock:
            return list(self._load(project, tid))

    def save_state(self) -> None:
        with self.lock:
            (DATA / "state.json").write_text(
                json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------- 이벤트 (SSE)

class Bus:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.clients: list[queue.Queue] = []

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue()
        with self.lock:
            self.clients.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            if q in self.clients:
                self.clients.remove(q)

    def emit(self, event: dict) -> None:
        with self.lock:
            for q in self.clients:
                q.put(event)


BUS = Bus()
STORE = Store()


# ---------------------------------------------------------------- AI 상태 (모델·수준·HP)

# 일반 실패(시간 초과, 명령 오류)와 구분해 사용 한도 초과로 보이는 문구만 '소진'으로 본다.
# 429는 'magi.py:429:' 같은 줄 번호와 구분하고, 한도·사용량은 초과·소진 같은 말이 붙을 때만 본다.
LIMIT_RE = re.compile(r"(?<![:\d.])(?<!line )\b429\b(?![:\d])|rate[ _-]?limit|usage[ _-]?limit|quota|resource[ _-]?exhausted|credit balance"
                      r"|too many requests|limit (?:reached|exceeded)|hit .*?limit"
                      r"|(?:한도|사용량)\s*(?:을|를|이|가|에)?\s*(?:초과|소진|도달|부족|넘)", re.IGNORECASE)
MANUAL_OUT = "사용자가 제외함"
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
MODEL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,79}")


def model_args(a: dict, prefs: dict) -> list[str]:
    """화면에서 고른 모델·수준을 CLI 인자로 바꾼다. 비어 있으면 CLI 기본값을 쓴다."""
    out: list[str] = []
    model, effort = prefs.get("model") or "", prefs.get("effort") or ""
    if model and a.get("model_args") and MODEL_ID_RE.fullmatch(model):
        out += [x.replace("{model}", model) for x in a["model_args"]]
    if effort and effort in a.get("efforts", []) and a.get("effort_args"):
        out += [x.replace("{effort}", effort) for x in a["effort_args"]]
    return out


def resolve_prefs(a: dict, prefs: dict, write: bool, summary: bool) -> dict:
    return group_fallback(a, _resolve_prefs(a, prefs, write, summary))


def group_fallback(a: dict, prefs: dict) -> dict:
    """모델 전용 한도(예: Argon)가 소진됐으면 그 묶음의 대체 모델(예: Flash)로 바꿔 부른다."""
    model = prefs.get("model") or ""
    aid = next((k for k, v in AGENTS.items() if v.get("name") == a.get("name")), "")
    out_groups = (PREFS.get(aid).get("group_out") or {}) if aid else {}
    for g in a.get("limit_groups") or []:
        until = out_groups.get(g["id"])
        if g.get("fallback") and until and time.time() < float(until) and any(model.startswith(m) for m in g.get("models", [])):
            return dict(prefs, model=g["fallback"], fallback_from=model)
    return prefs


def _resolve_prefs(a: dict, prefs: dict, write: bool, summary: bool) -> dict:
    """모델이 'auto'면 이번 차례 종류(수정·읽기·요약)에 맞춰 config의 auto 표에서 모델과 수준을 고른다.
    사용자가 수준을 따로 골랐으면 그 수준을 유지한다."""
    if not prefs.get("model") and a.get("default_model"):
        return dict(prefs, model=a["default_model"])     # '기본 모델'을 고르면 config의 기본 모델
    if prefs.get("model") != "auto":
        return prefs
    pick = (a.get("auto") or {}).get("summary" if summary else ("write" if write else "read")) or {}
    out = dict(prefs, model=pick.get("model", ""))
    if not prefs.get("effort"):
        out["effort"] = pick.get("effort", "")
    return out


class AgentPrefs:
    """AI별 선택 모델·수준과 한도 소진 상태.

    data/agent_prefs.json에 저장한다(git 제외). 그래야 모델을 바꿀 때마다 config.json이 바뀌지 않는다.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.file = DATA / "agent_prefs.json"
        try:
            self.data: dict = json.loads(self.file.read_text(encoding="utf-8")) if self.file.exists() else {}
        except ValueError:
            self.data = {}
        self.usage: dict[str, dict] = {}     # 마지막 호출의 프롬프트 길이 (저장하지 않음)
        self.usage_events: dict[str, list[dict]] = {}  # 서버가 관측한 최근 호출(제미나이 추정용)
        self.usage_cache: dict[str, dict] = {}  # 로컬 로그 탐색은 화면 갱신마다 반복하지 않는다.
        self.models: dict[str, list] = {}    # models_command로 받아 온 목록
        self.fetching: set[str] = set()

    def _save(self) -> None:
        self.file.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")

    def get(self, aid: str) -> dict:
        with self.lock:
            out = dict(self.data.get(aid, {}))
        # 키가 아예 없을 때만 자동 정책을 기본으로 쓴다. 빈 문자열은 사용자가
        # 명시적으로 고른 "기본 모델 (CLI 설정)"이므로 자동으로 되돌리지 않는다.
        if "model" not in out:
            a = AGENTS.get(aid, {})
            if a.get("default_model"):
                out["model"] = a["default_model"]     # config의 기본 모델 (자동은 목록에서 고를 수 있다)
            elif a.get("auto"):
                out["model"] = "auto"
        return out

    def set(self, aid: str, **kw) -> None:
        with self.lock:
            d = self.data.setdefault(aid, {})
            for k, v in kw.items():
                if k == "model" and v == "":
                    d[k] = ""
                elif v is None or v == "" or v is False:
                    d.pop(k, None)
                else:
                    d[k] = v
            self.usage_cache.pop(aid, None)
            self._save()
        BUS.emit({"type": "agents"})

    def exhausted(self, aid: str) -> bool:
        p = self.get(aid)
        if p.get("exhausted") and p.get("reason") != MANUAL_OUT and p.get("exhausted_until") \
                and time.time() >= float(p["exhausted_until"]):
            self.set(aid, exhausted=False, reason="", exhausted_at=None, exhausted_until=None)   # 초기화 시각이 지났다
            return False
        return bool(p.get("exhausted"))

    def available(self, ids: list[str]) -> list[str]:
        return [a for a in ids if not self.exhausted(a)]

    def mark_exhausted(self, aid: str, reason: str) -> None:
        until = reset_time_from_text(reason) or next_weekly_reset(aid) if limit_window(reason) == "7d" else reset_time_from_text(reason)
        self.set(aid, exhausted=True, reason=reason[:200], exhausted_at=time.time(), exhausted_until=until or None)
        try:
            record_limit_hit(aid, reason, until)
        except Exception as e:      # 측정은 부가 기능이라 실패해도 진행은 계속
            print(f"[사용량] 한도 기록 실패: {e!r}")

    def record(self, aid: str, prompt_chars: int) -> None:
        with self.lock:
            self.usage[aid] = {"chars": prompt_chars, "at": time.time()}
            now = time.time()
            events = self.usage_events.setdefault(aid, [])
            events.append({"chars": prompt_chars, "at": now})
            self.usage_events[aid] = [e for e in events if e["at"] >= now - 5 * 3600]
            # 방금 끝난 호출의 로그/추정치를 다음 상태 조회에서 즉시 다시 읽는다.
            self.usage_cache.pop(aid, None)
        BUS.emit({"type": "agents"})

    @staticmethod
    def _recent_json_lines(root: Path, limit_files: int | None = 24, tail_bytes: int = 1_000_000,
                           since: float | None = None) -> list[dict]:
        """최근 CLI 로그의 끝부분만 읽는다. 대용량 세션 전체를 매 화면 갱신마다 읽지 않는다."""
        try:
            files = sorted(root.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime)
            if since is not None:
                files = [p for p in files if p.stat().st_mtime >= since]
            if limit_files is not None:
                files = files[-limit_files:]
        except OSError:
            return []
        rows = []
        for path in files:
            try:
                with path.open("rb") as f:
                    f.seek(0, os.SEEK_END)
                    offset = max(0, f.tell() - tail_bytes)
                    f.seek(offset)
                    chunk = f.read().decode("utf-8", "ignore")
                # 중간부터 읽을 때만 첫 행이 잘린 JSON일 수 있다.
                lines = chunk.splitlines()[1:] if offset else chunk.splitlines()
                for line in lines:
                    try: rows.append(json.loads(line))
                    except ValueError: pass
            except OSError:
                pass
        return rows

    @staticmethod
    def _find_key(value, key: str):
        if isinstance(value, dict):
            if key in value:
                return value[key]
            for child in value.values():
                found = AgentPrefs._find_key(child, key)
                if found is not None:
                    return found
        elif isinstance(value, list):
            for child in value:
                found = AgentPrefs._find_key(child, key)
                if found is not None:
                    return found
        return None

    def _codex_usage(self) -> dict:
        for row in reversed(self._recent_json_lines(Path.home() / ".codex" / "sessions", 12, 512_000)):
            limits = self._find_key(row, "rate_limits")
            if isinstance(limits, dict) and isinstance(limits.get("primary"), dict):
                return {"kind": "actual", "primary": limits["primary"], "secondary": limits.get("secondary", {}), "at": time.time()}
        return {"kind": "unavailable"}

    def _claude_usage(self) -> dict:
        now, total, cache, seen = time.time(), 0, 0, set()
        for row in self._recent_json_lines(Path.home() / ".claude" / "projects", None, since=now - 5 * 3600):
            try: at = datetime.fromisoformat(row.get("timestamp", "").replace("Z", "+00:00")).timestamp()
            except (TypeError, ValueError): continue
            if at < now - 5 * 3600: continue
            message = row.get("message") or {}
            usage, uid = message.get("usage") or {}, row.get("uuid") or message.get("id")
            if not usage or uid in seen: continue
            seen.add(uid)
            total += sum(int(usage.get(k, 0) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "output_tokens"))
            cache += int(usage.get("cache_read_input_tokens", 0) or 0)
        return {"kind": "measured", "tokens": total, "cache_tokens": cache, "at": now} if seen else {"kind": "unavailable"}

    def _gemini_usage(self) -> dict:
        now = time.time()
        with self.lock:
            events = [e for e in self.usage_events.get("gemini", []) if e["at"] >= now - 5 * 3600]
        return {"kind": "estimated", "tokens": sum((e["chars"] + 1) // 2 for e in events), "calls": len(events), "at": now}

    def usage_view(self, aid: str) -> dict:
        """로컬 로그 기반 수치는 20초 동안 재사용해 상태 API가 UI를 멈추지 않게 한다."""
        now = time.time()
        with self.lock:
            cached = dict(self.usage_cache.get(aid, {}))
        if cached.get("cached_at", 0) >= now - 20:
            cached.pop("cached_at", None)
            return cached
        value = self._codex_usage() if aid == "codex" else (self._claude_usage() if aid == "claude" else self._gemini_usage())
        with self.lock:
            self.usage_cache[aid] = dict(value, cached_at=now)
        return value

    def options(self, aid: str) -> list[dict]:
        out, seen = [], set()
        with self.lock:
            fetched = list(self.models.get(aid, []))
        for m in list(AGENTS[aid].get("models", [])) + fetched:
            item = {"id": m, "label": m} if isinstance(m, str) else {"id": m.get("id", ""), "label": m.get("label") or m.get("id", "")}
            if item["id"] and item["id"] not in seen:
                seen.add(item["id"])
                out.append(item)
        return out

    def fetch_models(self, aid: str) -> None:
        """models_command(예: agy models)로 쓸 수 있는 모델을 받아 온다. 몇 초 걸려 백그라운드로 돈다."""
        cmd = AGENTS[aid].get("models_command")
        with self.lock:
            if not cmd or MOCK or aid in self.fetching:
                return
            self.fetching.add(aid)

        def run() -> None:
            try:
                path = search_path(os.environ.get("PATH", ""))
                exe = shutil.which(cmd[0], path=path) or cmd[0]
                res = subprocess.run(_win_wrap_cmd([exe] + list(cmd[1:])), capture_output=True, text=True,
                                     encoding="utf-8", errors="replace", timeout=60,
                                     env=dict(os.environ, PATH=path), stdin=subprocess.DEVNULL)
                found = []
                for line in ANSI_RE.sub("", res.stdout or "").splitlines():
                    line = line.split("\r")[-1].strip()
                    mid, _, label = line.partition("\t")
                    mid = mid.strip()
                    if MODEL_ID_RE.fullmatch(mid) and "..." not in line:
                        found.append({"id": mid, "label": label.strip() or mid})
                if found:
                    with self.lock:
                        self.models[aid] = found
            except (OSError, subprocess.SubprocessError) as e:
                print(f"[경고] {AGENTS[aid]['name']} 모델 목록을 받지 못했습니다: {e}")
            finally:
                with self.lock:
                    self.fetching.discard(aid)
                BUS.emit({"type": "agents"})

        threading.Thread(target=run, daemon=True).start()

    def view(self) -> list[dict]:
        out = []
        for aid, a in AGENTS.items():
            p = self.get(aid)
            with self.lock:
                u = dict(self.usage.get(aid, {}))
                fetching = aid in self.fetching
            chars = u.get("chars", 0)
            out.append({
                "id": aid, "name": a["name"], "color": a.get("color", ""),
                "model": p.get("model", ""), "effort": p.get("effort", ""),
                "models": self.options(aid), "efforts": list(a.get("efforts", [])),
                "can_model": bool(a.get("model_args")), "models_command": bool(a.get("models_command")),
                "default_model": a.get("default_model", ""),
                "fetching": fetching,
                "exhausted": bool(p.get("exhausted")), "reason": p.get("reason", ""),
                # 토큰 수는 글자 수로 어림한다(한글이 섞여 2글자≈1토큰으로 넉넉히 잡음). 화면에는 '추정'으로 표시한다.
                "ctx": {"chars": chars, "tokens": (chars + 1) // 2, "limit": a.get("context_tokens", 0), "at": u.get("at")},
                "usage": self.usage_view(aid),
            })
        return out


PREFS = AgentPrefs()


# ---------------------------------------------------------------- 첨부파일

TEXT_EXT = {".md", ".txt", ".json", ".cs", ".py", ".js", ".ts", ".csv", ".tsv", ".yaml", ".yml", ".xml",
            ".html", ".css", ".shader", ".hlsl", ".cginc", ".uss", ".uxml", ".log", ".ini", ".cfg", ".toml",
            ".sh", ".asmdef", ".meta", ".unity", ".prefab", ".asset", ".mat", ".controller", ".anim"}


def safe_name(name: str) -> str:
    name = Path(name.replace("\\", "/")).name.strip() or "file"
    name = re.sub(r"[\x00-\x1f/:*?\"<>|]", "_", name)
    return name[:120]


def files_dir(project: str, tid: str) -> Path:
    return LOG_BASE / project / "files" / tid


def file_meta(path: Path) -> dict:
    fid, _, name = path.name.partition("__")
    # 일반 프로젝트 파일은 첨부 파일의 ``uuid__파일명`` 형식이 아니다.
    # 이 경우에도 실제 파일명으로 MIME을 판단해야 미리보기가 가능하다.
    if not name:
        name = fid
    mime = mimetypes.guess_type(name)[0]
    if not mime:
        ext = Path(name).suffix.lower()
        if ext in TEXT_EXT:
            mime = "application/json" if ext == ".json" else "text/plain; charset=utf-8"
        elif ext == ".pdf":
            mime = "application/pdf"
        elif ext in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"}:
            mime = f"image/{'jpeg' if ext in ('.jpg', '.jpeg') else ext.lstrip('.')}"
        else:
            mime = "application/octet-stream"
    elif mime.startswith("text/") and "charset=" not in mime:
        mime = f"{mime}; charset=utf-8"
    return {"id": fid, "name": name, "size": path.stat().st_size, "type": mime, "path": str(path)}


def save_upload(project: str, tid: str, name: str, data: bytes) -> dict:
    d = files_dir(project, tid)
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{uuid.uuid4().hex[:10]}__{safe_name(name)}"
    path.write_bytes(data)
    return file_meta(path)


def find_file(project: str, tid: str, fid: str) -> Path | None:
    if not re.fullmatch(r"[0-9a-f]{10}", fid or ""):
        return None
    hits = list(files_dir(project, tid).glob(f"{fid}__*"))
    return hits[0] if hits else None


def is_text(meta: dict) -> bool:
    return meta["type"].startswith("text/") or Path(meta["name"]).suffix.lower() in TEXT_EXT


# ---------------------------------------------------------------- 발언 순서

NAME_PATTERN = None


def _name_pattern() -> re.Pattern:
    global NAME_PATTERN
    if NAME_PATTERN is None:
        words = []
        for aid, a in AGENTS.items():
            for w in [a["name"], aid] + a.get("aliases", []):
                words.append(re.escape(w))
        words.sort(key=len, reverse=True)
        NAME_PATTERN = re.compile("(" + "|".join(words) + ")", re.IGNORECASE)
    return NAME_PATTERN


def agent_by_word(word: str) -> str | None:
    w = word.lower()
    for aid, a in AGENTS.items():
        if w in [a["name"].lower(), aid.lower()] + [x.lower() for x in a.get("aliases", [])]:
            return aid
    return None


def order_from_text(text: str) -> list[str]:
    """문장 속 순서 지시를 읽는다.

    - "클로드, 코덱스, 제미나이 순서로" → 언급된 순서 전체
    - "제미나이가 먼저" → 첫 발언자만
    """
    found = []
    for m in _name_pattern().finditer(text):
        aid = agent_by_word(m.group(1))
        if aid and aid not in found:
            found.append(aid)
    if len(found) >= 2 and re.search(r"순서|순으로|차례", text):
        return found
    m = re.search(_name_pattern().pattern + r"\s*(?:가|이|는|은|이가)?\s*먼저", text, re.IGNORECASE)
    if m:
        aid = agent_by_word(m.group(1))
        if aid:
            return [aid]
    return []


def single_from_text(text: str) -> str | None:
    """버튼 없이 한 명에게 묻는 문장: "@클로드", "클로드에게", "클로드한테", "클로드는 어떻게 생각해?"."""
    p = _name_pattern().pattern
    for pat in (r"@" + p, p + r"\s*(?:에게|한테|께)", p + r"\s*(?:은|는)\s*어떻게\s*생각"):
        found = {agent_by_word(m.group(1)) for m in re.finditer(pat, text, re.IGNORECASE)}
        found.discard(None)
        if len(found) == 1:
            return found.pop()
    return None


def default_order(project: str, pool: list[str]) -> list[str]:
    """지정이 없을 때: 그 프로젝트에서 가장 오래전에 첫 발언을 한 AI부터 (돌아가며).

    3단계에서 주제별 점수 순 정렬이 이 앞에 들어간다.
    """
    last_first = STORE.state.setdefault(project, {}).setdefault("last_first", {})
    return sorted(pool, key=lambda a: (last_first.get(a, 0), AGENT_IDS.index(a)))


def resolve_order(project: str, text: str, targets: list[str], ordered: bool) -> list[str]:
    """한도가 소진된 AI는 빼고 정한다. 남는 AI가 없으면 빈 목록."""
    return PREFS.available(_resolve_order(project, text, targets, ordered))


def _resolve_order(project: str, text: str, targets: list[str], ordered: bool) -> list[str]:
    targets = [t for t in targets if t in AGENTS] or list(AGENT_IDS)
    if ordered:                       # 화면에서 누른 순서 그대로
        return targets
    if len(targets) == len(AGENT_IDS):  # "모두" 상태에서 문장으로 한 명만 지목했는지
        one = single_from_text(text)
        if one:
            return [one]
    targets = PREFS.available(targets) or targets   # 자동 순서는 남은 AI 기준으로 돌린다
    hint = [a for a in order_from_text(text) if a in targets]
    rest = [a for a in default_order(project, targets) if a not in hint]
    return hint + rest


# ---------------------------------------------------------------- 프롬프트

def read_charter() -> str:
    f = ROOT / "CHARTER.md"
    return f.read_text(encoding="utf-8") if f.exists() else ""


def speaker_label(msg: dict) -> str:
    if msg.get("magi") == "proposal":
        return f"MAGI 제안서 {msg.get('proposal', '')}".strip()
    if msg.get("magi") == "help":
        return "MAGI 도움 요청"
    if msg["role"] == "user":
        return CONFIG.get("user_name", "사용자")
    if msg["role"] == "agent":
        return AGENTS[msg["agent"]]["name"]
    return "시스템"


def visible(m: dict) -> bool:
    """AI에게 전달할 메시지인가 (모의 응답, 일반 시스템 안내는 빼고 실패 기록은 넣는다)."""
    if m.get("mock") or m["text"].startswith("(모의 응답)"):
        return False
    if m["role"] == "system":
        return bool(m.get("error"))
    return m["role"] in ("user", "agent")


def context_of(project: str, tid: str) -> tuple[dict | None, list, bool]:
    """(이어받은 요약, AI에게 보낼 최근 메시지, 앞부분이 잘렸는지)."""
    msgs = STORE.all(project, tid)
    summary = next((m for m in msgs if m["role"] == "summary"), None)
    talk = [m for m in msgs if visible(m)]
    n = CONFIG.get("context_messages", 40)
    return summary, talk[-n:], len(talk) > n


def format_attachments(m: dict) -> str:
    out = []
    inline_limit = CONFIG.get("attachment_inline_chars", 20000)
    for a in m.get("attachments", []):
        out.append(f"(첨부: {a['name']}, {a['size']:,} bytes, 경로: {a['path']})")
        if is_text(a) and a["size"] <= inline_limit * 4:
            try:
                body = Path(a["path"]).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if len(body) > inline_limit:
                body = body[:inline_limit] + "\n…(이하 생략, 전체는 경로에서 읽기)"
            out.append(f"--- {a['name']} 내용 ---\n{body}\n--- 끝 ---")
        elif not is_text(a):
            out.append("  (이미지·바이너리 파일이다. 필요하면 위 경로를 파일 읽기 도구로 열어본다.)")
    return "\n".join(out)


def format_lines(msgs: list, limit: int) -> str:
    lines = []
    for m in msgs:
        body = m["text"]
        if limit and len(body) > limit:
            body = body[:limit] + " …(생략)"
        att = format_attachments(m) if m.get("attachments") else ""
        lines.append(f"[{speaker_label(m)}]\n{body}" + (f"\n{att}" if att else "") + "\n")
    return "\n".join(lines)


def turn_role(turn: int, total: int, position: int, cont: bool) -> str:
    """연속 턴에서 이 차례의 역할.

    total == 1        : free   (누구나 필요하면 수정, 지정된 AI만 수정)
    1턴 (이어받기 아님): plan / review   (아직 수정하지 않고 논의)
    중간 턴            : edit / check    (선행 AI가 수정, 나머지는 diff 점검)
    마지막 턴          : final / confirm (선행 AI가 최종 수정, 나머지는 완료 확인)
    """
    if total <= 1 and not cont:
        return "free"
    lead = position == 0
    if turn == 1 and not cont:
        return "plan" if lead else "review"
    if turn < total:
        return "edit" if lead else "check"
    return "final" if lead else "confirm"


CAN_WRITE = {"free", "edit", "final"}


def response_role(mode: str, turn: int, total: int, position: int, cont: bool) -> str:
    if mode == "parallel":
        if turn == 1 and total > 1 and not cont:
            return "parallel_plan"
        if total == 1 and not cont and position > 0:
            return "parallel_review"
    return turn_role(turn, total, position, cont)

ROLE_TEXT = {
    "parallel_plan": "첫 계획 턴이다. 모두 같은 맥락에서 동시에 계획과 완료 조건을 제시한다. 아직 수정하지 않는다. 다음 턴부터 첫 AI가 수정한다.",
    "parallel_review": "동시 응답 차례다. 이번 차례 다른 AI의 답변은 아직 없다. 같은 질문에 독립적으로 답한다. 파일 수정은 첫 AI가 맡으므로 너는 읽기와 의견 제시만 한다.",
    "free": "필요하면 바로 프로젝트 파일을 수정해도 된다. 단 사용자가 특정 AI에게 작업을 맡겼다면 그 AI만 수정하고, 나머지는 의견과 검토만 한다.",
    "plan": "1턴이다. 아직 수정하지 않는다. 사용자 요구를 해석하고, 무엇을 어떻게 바꿀지 계획과 완료 조건을 제시한다. 다음 턴부터 네가 수정한다.",
    "review": "1턴이다. 수정하지 않는다. 선행 AI의 계획을 검토해서 빠진 것, 위험한 것, 더 나은 방법을 짚는다.",
    "edit": "수정 턴이다. 지금까지의 논의와 검토 요청을 반영해서 실제로 수정한다. 이번 턴에서 합의된 범위만 하고, 합의 안 된 것은 하지 않는다. 끝나면 바꾼 파일과 검증한 것을 보고한다.",
    "check": "점검 턴이다. 수정하지 않는다. 아래 '직전 수정 내역(diff)'과 실제 파일을 보고 문제, 빠진 것, 개선 요청을 구체적으로 낸다. 더 고칠 것이 없으면 '동의, 추가 없음'이라고만 쓴다.",
    "final": "마지막 턴이다. 남은 지적을 반영해서 최종 수정하고, 바꾼 파일·검증 결과·남은 일을 보고한다.",
    "confirm": "마지막 턴이다. 수정하지 않는다. 아래 diff와 보고를 보고 완료 조건을 만족했는지 짧게 확인한다. 문제가 없으면 '동의, 추가 없음'이라고만 쓴다.",
}

APPROVAL_RULE = ("삭제, Unity Play Mode 실행(PlayMode 테스트 포함), git push 등 원격 변경, 외부 패키지 설치, 프로젝트 밖 파일 쓰기는 "
                 "사용자 승인이 필요하다. 필요하면 하지 말고 대답 마지막에 한 줄로 '승인 요청: <삭제|플레이 모드|푸시|패키지 설치|외부 쓰기> — <무엇을 왜>'를 남긴다. "
                 "git 커밋은 허브가 하므로 직접 커밋·푸시하지 않는다.")


# ---------- 프로젝트 공용 기록 (각 안방과 MAGI가 같이 읽고 쓰는 텍스트 원본)
# 위치는 config.json의 projects[].docs에만 둔다. 지정하지 않은 프로젝트는 이 기능을 쓰지 않는다.
DATE_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
WEEK_FILE_RE = re.compile(r"^\d{4}-W\d{2}\.md$")
KEY_LINE_RE = re.compile(r"^`?(?:T|DEC)-\d{8}-\d{2}\b")


def doc_dir(project: str, kind: str) -> Path | None:
    """projects[].docs[kind] 폴더. 프로젝트 폴더 밖을 가리키면 쓰지 않는다."""
    proj = PROJECTS.get(project) or {}
    rel = (proj.get("docs") or {}).get(kind)
    if not rel:
        return None
    base = project_path(proj).resolve()
    p = (base / rel).resolve()
    if p != base and base not in p.parents:
        return None
    return p if p.is_dir() else None


def daily_files(project: str, days: int = 2) -> list[Path]:
    """일일 기록 폴더(YYYY/MM/YYYY-MM-DD*.md)에서 최근 days일치 파일."""
    d = doc_dir(project, "daily")
    if not d:
        return []
    files = [f for f in d.glob("*/*/*.md") if DATE_FILE_RE.match(f.name)]
    dates = sorted({DATE_FILE_RE.match(f.name).group(1) for f in files})[-days:]
    return sorted((f for f in files if DATE_FILE_RE.match(f.name).group(1) in dates), key=lambda f: f.name)


def recent_records(project: str, limit: int = 3000, skip_keys: set | None = None) -> str:
    """최근 일일 기록의 제목·키 줄·상태 줄만 뽑는다. 본문 전체는 넣지 않고, 필요하면 AI가 파일을 연다.
    `skip_keys`에 든 작업 키의 항목(작업 문서로 옮겨 간 것)은 뺀다."""
    base = project_path(PROJECTS[project])
    skip_keys = skip_keys or set()
    parts = []
    for f in daily_files(project):
        try:
            text = f.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        lines, block = [f"({f.relative_to(base) if base in f.parents else f.name})"], []

        def flush():
            key = next((m.group(0) for b in block if (m := re.search(r"\bT-\d{8}-\d{2}\b", b)) and KEY_LINE_RE.match(b)), "")
            if key not in skip_keys:
                lines.extend(block)
            block.clear()

        for ln in text.splitlines():
            s = ln.strip()
            if s.startswith("## "):
                flush()
                block.append(s[:200])
            elif KEY_LINE_RE.match(s) or s.startswith("- 상태:"):
                block.append(s[:200])
        flush()
        if len(lines) > 1:
            parts.append("\n".join(lines))
    out = "\n".join(parts)
    return ("…(앞부분 생략)\n" + out[-limit:]) if len(out) > limit else out


def outside_commits(project: str, n: int = 8) -> str:
    """MAGI 체크포인트가 아닌 최근 커밋(각 안방에서 직접 한 작업)."""
    if PROJECTS[project].get("vcs") != "git":
        return ""
    code, out = git(project, "log", "-n", "60", "--since=7.days", "--date=format:%m-%d %H:%M",
                    "--format=%h %ad %s", timeout=20)
    if code != 0:
        return ""
    rows = [ln for ln in out.splitlines() if ln and not ln.split(" ", 3)[-1].startswith("[MAGI]")]
    return "\n".join(r[:160] for r in rows[:n])


WORKLOG_RE = re.compile(r"^T-\d{8}-\d{2}\.md$")


def worklog_files(project: str, limit: int = 0) -> list[Path]:
    """작업 문서(Docs/Worklogs/YYYY/MM/T-YYYYMMDD-NN.md). 작업 키 순서로 최신이 앞에 온다."""
    d = doc_dir(project, "worklogs")
    if not d or not d.is_dir():
        return []
    files = sorted((f for f in d.glob("*/*/T-*.md") if WORKLOG_RE.match(f.name)), key=lambda f: f.name, reverse=True)
    return files[:limit] if limit else files


def parse_worklog(text: str) -> dict:
    """작업 문서의 제목·키 줄·저장소·요약을 읽는다. 키 줄은 `T-키 · 영역 · 유형 · 담당 · 상태 · 관련`이다."""
    info = {"title": "", "key": "", "area": "", "kind": "", "owner": "", "state": "", "repo": "", "summary": []}
    section = ""
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("# ") and not info["title"]:
            info["title"] = s[2:].strip()
        elif KEY_LINE_RE.match(s) and not info["key"]:
            cells = [c.strip() for c in s.strip("`").split("·")]
            cells += [""] * (6 - len(cells))
            info.update(key=cells[0], area=cells[1], kind=cells[2], owner=cells[3], state=cells[4])
        elif s.startswith("저장소:") and not info["repo"]:
            info["repo"] = s.split(":", 1)[1].strip()
        elif s.startswith("## "):
            section = s[3:].strip()
        elif section == "요약" and s and len(info["summary"]) < 8:
            info["summary"].append(s[:200])
    return info


def read_worklog(f: Path) -> dict | None:
    """작업 문서를 읽는다. 키 줄이 어긋나도 파일 이름(T-YYYYMMDD-NN.md)에서 키를 채운다."""
    try:
        text = f.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    info = parse_worklog(text)
    if not re.fullmatch(r"T-\d{8}-\d{2}", info["key"]) and WORKLOG_RE.match(f.name):
        info["key"] = f.stem
    info["text"] = text
    return info


def worklog_subject(info: dict) -> str:
    """커밋 제목 핵심: `T-키 유형(영역): 작업명`."""
    kind = info["kind"].split("|")[0] or "Docs"
    area = f"({info['area']})" if info["area"] else ""
    return f"{info['key']} {kind}{area}: {info['title'] or '작업'}"[:120]


def worklog_message(project: str, message: str) -> str:
    """스테이징된 변경에 작업 문서가 있으면 그 문서로 커밋 제목·본문을 만든다. 없으면 원래 메시지를 그대로 쓴다.
    `[MAGI]` 접두는 남겨 안방 커밋과 구분한다(outside_commits)."""
    d = doc_dir(project, "worklogs")
    if not d:
        return message
    base = project_path(PROJECTS[project]).resolve()
    code, out = git(project, "-c", "core.quotepath=off", "diff", "--cached", "--name-only", "--diff-filter=AM",
                    "--", str(d.relative_to(base)), timeout=20)
    if code != 0:
        return message
    infos = []
    for rel in out.splitlines():
        p = base / rel.strip()
        if not WORKLOG_RE.match(p.name):
            continue
        info = read_worklog(p)
        if info:
            info["path"] = rel.strip()
            infos.append(info)
    if not infos:
        return message
    infos.sort(key=lambda i: i["key"], reverse=True)
    head = infos[0]
    # 원래 메시지 `[MAGI] 클로드 (2/4턴): 질문`에서 차례 표시와 질문을 떼어 본문으로 옮긴다.
    m = re.match(r"^\[MAGI\] (.+?)(?: \((\d+/\d+턴)\))?: (.*)$", message, re.S)
    who, turn, task = (m.group(1), m.group(2), m.group(3)) if m else ("", None, message)
    suffix = f" ({who} {turn})" if turn else (f" ({who})" if who else "")
    body = list(head["summary"])
    body += ["", f"작업 문서: {head['path']}"]
    if head["state"]:
        body.append(f"상태: {head['state']}")
    for other in infos[1:]:
        body.append(f"함께 바뀐 작업: {worklog_subject(other)} ({other['path']})")
    body.append(f"요청: {task.strip().splitlines()[0][:200] if task.strip() else '-'}")
    return f"[MAGI] {worklog_subject(head)}{suffix}\n\n" + "\n".join(body).strip()


def magi_dirty_files() -> list[str]:
    """MAGI 저장소에서 아직 커밋되지 않은 파일 경로."""
    code, out, _ = git_raw(ROOT, "-c", "core.quotepath=off", "status", "--porcelain=v1", "--untracked-files=normal", timeout=20)
    if code != 0:
        return []
    return [ln[3:].split(" -> ")[-1].strip().strip('"') for ln in out.splitlines() if len(ln) > 3]


def worklog_changed_paths(text: str, repo: str = "MAGI") -> set[str]:
    """작업 문서 `## 변경` 절에 백틱으로 적은 `<저장소>/경로`를 저장소 기준 경로로 돌려준다."""
    paths, section = set(), ""
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("## "):
            section = s[3:].strip()
        elif section == "변경":
            for tok in re.findall(r"`([^`\s]+)`", s):
                if tok.startswith(repo + "/"):
                    paths.add(tok[len(repo) + 1:])
    return paths


def magi_commit_suggest(project: str, n: int = 10) -> str:
    """MAGI 커밋 창 기본 메시지. 최근 작업 문서 n개 중 `저장소: MAGI|공통` 문서의 `## 변경`에 적힌
    `MAGI/경로`와 지금 커밋할 MAGI 파일을 경로 단위로 한 번씩만 대조한다. 파일 이름만 같은 경우는 세지 않는다.
    맞는 문서가 없거나 최고 점수가 동률이면 빈 값(기본 메시지)."""
    dirty = set(magi_dirty_files())
    if not dirty:
        return ""
    scored = []
    for f in worklog_files(project, n):
        info = read_worklog(f)
        if not info or not ("MAGI" in info["repo"] or "공통" in info["repo"]):
            continue
        hits = len(dirty & worklog_changed_paths(info["text"]))
        if hits:
            scored.append((hits, f, info))
    if not scored:
        return ""
    scored.sort(key=lambda s: s[0], reverse=True)
    if len(scored) > 1 and scored[0][0] == scored[1][0]:
        return ""
    _, f, info = scored[0]
    body = "\n".join(info["summary"][:4])
    return (f"{worklog_subject(info)}\n\n{body}\n\n작업 문서: {project}/{f.relative_to(project_path(PROJECTS[project]))}").strip()[:500]


def recent_worklogs(project: str, n: int = 10) -> str:
    """최근 작업 문서의 제목·키 줄. 자세한 내용은 AI가 그 파일이나 `git log --grep <키>`로 연다."""
    base = project_path(PROJECTS[project])
    rows = []
    for f in worklog_files(project, n):
        info = read_worklog(f)
        if info:
            repo = f" [{info['repo']}]" if info["repo"] and info["repo"] != project else ""
            rows.append(f"{info['key']} · {info['title'][:80]}{repo} · {info['state'] or '-'} · {f.relative_to(base)}")
    return "\n".join(rows)


def recent_key_commits(project: str, n: int = 10) -> str:
    """두 저장소의 최근 커밋 중 작업 키가 붙었거나 안방에서 직접 한 것. 질문 원문만 담긴 옛 체크포인트는 뺀다."""
    out_rows = []
    code, out = git(project, "log", "-n", "80", "--since=14.days", "--date=format:%m-%d", "--format=%h %ad %s", timeout=20)
    rows = out.splitlines() if code == 0 else []
    keep = [r for r in rows if re.search(r"\bT-\d{8}-\d{2}\b", r) or not r.split(" ", 2)[-1].startswith("[MAGI]")]
    out_rows += [f"{project} {r[:150]}" for r in keep[:n]]
    if project_path(PROJECTS[project]).resolve() != ROOT.resolve():
        c2, o2, _ = git_raw(ROOT, "log", "-n", "6", "--since=14.days", "--date=format:%m-%d", "--format=%h %ad %s", timeout=20)
        if c2 == 0:
            out_rows += [f"MAGI {r[:150]}" for r in o2.splitlines() if r]
    return "\n".join(out_rows)


QA_CLOSED = {"완료"}


def open_qa_by_owner(project: str, per: int = 8) -> str:
    """담당자별 미완료 QA. 상태가 정확히 `완료`인 것만 닫힌 것으로 본다.
    `완료(검증 대기)` 같은 비표준 값과 검증 대기·재작업은 열린 것으로 남긴다."""
    groups: dict[str, list[str]] = {}
    for f in qa_files(project):
        try:
            meta, _ = parse_frontmatter(f.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            continue
        st = str(meta.get("status") or "미착수")
        if st.strip() in QA_CLOSED:
            continue
        owner = str(meta.get("assignee") or "미지정")
        groups.setdefault(owner, []).append(f"{meta.get('id') or f.stem}({meta.get('priority', '-')} {st})")
    lines = []
    for owner, items in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        more = f" 외 {len(items) - per}건" if len(items) > per else ""
        lines.append(f"{owner}({len(items)}): " + ", ".join(items[:per]) + more)
    return "\n".join(lines)


def record_rule(project: str, tid: str, agent: str) -> str:
    """쓰기 차례에 붙이는 기록 규칙. 다음 작업 번호와 중복 방지 표시를 미리 정해 준다.
    작업 문서 폴더가 설정돼 있으면 작업 하나에 문서 하나를 쓰고, 일일 기록에는 한 줄 색인만 둔다."""
    d = doc_dir(project, "daily")
    if not d:
        return ""
    today = time.strftime("%Y-%m-%d")
    day = today.replace("-", "")
    path = d / today[:4] / today[5:7] / f"{today}.md"
    used = [0]
    try:
        used += [int(x) for x in re.findall(rf"\bT-{day}-(\d{{2}})\b", path.read_text(encoding="utf-8"))]
    except (OSError, UnicodeDecodeError):
        pass
    last_user = next((m for m in reversed(STORE.all(project, tid)) if m["role"] == "user"), None)
    mark = f"<!-- magi:{tid}/{(last_user or {}).get('id', 'none')} -->"
    owner = f"MAGI({(AGENTS[agent].get('aliases') or [AGENTS[agent]['name']])[0]})"
    wd = doc_dir(project, "worklogs")
    if not wd:
        return (f"\n- 기록: 파일을 수정했으면 끝내기 전에 `{path}`에 작업 기록 형식으로 남긴다. "
                f"`## 작업명` 바로 아래에 키 줄 `` `T-{day}-{max(used) + 1:02d} · 영역/세부 · Fix|Feat|Refactor|Balance|Docs|QA · {owner} · 상태 · 관련 QA·커밋` ``과 "
                f"`{mark}`을 한 줄씩 둔다. 같은 표시가 이미 있으면 새 항목을 만들지 말고 그 항목을 고친다. QA 시트 담당자는 `MAGI`로 적고 비고에 `{owner}`를 남긴다.")
    # 오래된 대화를 다시 열어도 같은 작업 문서를 찾도록 개수 제한 없이 모두 본다.
    existing = None
    for f in worklog_files(project):
        used += [int(x) for x in re.findall(rf"^T-{day}-(\d{{2}})\.md$", f.name)]
        if existing is not None:
            continue
        try:
            if mark in f.read_text(encoding="utf-8"):
                existing = f
        except (OSError, UnicodeDecodeError):
            continue
    if existing:
        return (f"\n- 기록: 이 작업의 문서 `{existing}`가 이미 있다. 파일을 수정했으면 새 문서를 만들지 말고 이 문서의 요약·변경·검증·남은 일·패치노트와 "
                f"키 줄 상태를 고친다. 일일 기록 `{path}`의 색인 줄도 상태가 바뀌었으면 고친다. QA 담당자는 `MAGI`, 비고에 `{owner}`.")
    key = f"T-{day}-{max(used) + 1:02d}"
    doc = wd / today[:4] / today[5:7] / f"{key}.md"
    link = f"../../../../Worklogs/{today[:4]}/{today[5:7]}/{key}.md"
    return (f"\n- 기록: 파일을 수정했으면 끝내기 전에 작업 문서 `{doc}`를 만든다. 허브가 이 문서로 커밋 제목·본문을 만든다. 형식:\n"
            f"  `# 작업명` / 키 줄 `` `{key} · 영역/세부 · Fix|Feat|Refactor|Balance|Docs|QA · {owner} · 상태 · 관련 QA·커밋` `` / `{mark}` / "
            f"`저장소: {project}|MAGI|공통` / `## 요약`(커밋 본문이 되는 3~6줄) / `## 왜` / `## 변경` / `## 검증`(한 것과 못 한 것을 나눔) / `## 남은 일` / "
            f"`## 패치노트`(플레이어가 읽을 한 줄 `신규|개선|수정|밸런스: …`, 내부 작업이면 `없음`).\n"
            f"  `## 변경`의 파일은 저장소 이름을 붙인 경로를 백틱으로 적는다(`` `MAGI/server/magi.py` ``, `` `{project}/...` ``). 허브 커밋 창이 이 경로로 문서를 고른다.\n"
            f"  일일 기록 `{path}`에는 색인만 남긴다: `## 작업명` / 같은 키 줄 / `{mark}` / `- 상세: [{key}]({link})`. "
            f"QA 담당자는 `MAGI`로 적고 비고에 `{owner}`를 남긴다.")


def outside_dirty(project: str, n: int = 15) -> str:
    """아직 커밋되지 않은 변경. 안방 작업은 따로 커밋되지 않고 MAGI 시작 전 체크포인트에 쓸려 들어가는 일이 많아 함께 보여 준다."""
    rows = []
    if PROJECTS[project].get("vcs") == "git":
        code, out = git(project, "-c", "core.quotepath=off", "status", "--porcelain=v1", "--untracked-files=normal", timeout=20)
        if code == 0:
            rows += [f"{project} {r}" for r in out.splitlines() if r]
    if project_path(PROJECTS[project]).resolve() != ROOT.resolve():
        code, out, _ = git_raw(ROOT, "-c", "core.quotepath=off", "status", "--porcelain=v1", "--untracked-files=normal", timeout=20)
        if code == 0:
            rows += [f"MAGI {r}" for r in out.splitlines() if r]
    if not rows:
        return ""
    more = f"\n…외 {len(rows) - n}개" if len(rows) > n else ""
    return "\n".join(r[:160] for r in rows[:n]) + more


CAL_CACHE = {"at": 0.0, "text": ""}


def calendar_line() -> str:
    """앞으로 2주 일정 한 줄. 프롬프트를 만들 때마다 구글을 부르지 않게 5분 동안 재사용한다."""
    if time.time() - CAL_CACHE["at"] > 300:
        CAL_CACHE.update(at=time.time(), text=gcal.prompt_summary(14) if gcal.status().get("authorized") else "")
    return CAL_CACHE["text"]


def shared_context(project: str) -> str:
    # 작업 문서가 생기면 일일 기록 대신 작업 문서·키 커밋·미완료 QA로 현재 상황을 만든다.
    wl = recent_worklogs(project)
    dirty = outside_dirty(project)
    out = ""
    cal = calendar_line()
    if cal:
        out += f"\n# 일정 (구글 캘린더 `{gcal.CALENDAR_NAME}`, 한국 시간)\n{cal}\n"
    if wl:
        commits = recent_key_commits(project) if PROJECTS[project].get("vcs") == "git" else ""
        qa = open_qa_by_owner(project)
        out += f"\n# 최근 작업 문서 (자세한 내용은 그 파일을 열거나 `git log --grep <키>`)\n{wl}\n"
        if commits:
            out += f"\n# 최근 커밋 (작업 키가 붙은 것과 안방 커밋)\n{commits}\n"
        if qa:
            out += f"\n# 담당자별 미완료 QA\n{qa}\n"
        # 전환 기간: 아직 작업 문서로 옮기지 않은 일일 기록 항목도 함께 보여 준다.
        keys = {f.stem for f in worklog_files(project)}
        rec = recent_records(project, limit=2000, skip_keys=keys)
        if rec:
            out += f"\n# 작업 문서가 없는 최근 일일 기록 (전환 기간)\n{rec}\n"
    else:
        rec, ext = recent_records(project), outside_commits(project)
        if rec:
            out += f"\n# 최근 작업 기록 (일일 기록의 제목·키 줄. 각 안방과 MAGI 공용)\n{rec}\n"
        if ext:
            out += f"\n# MAGI 밖에서 생긴 최근 커밋 (각 안방에서 직접 한 작업)\n{ext}\n"
    if dirty:
        out += f"\n# 아직 커밋되지 않은 변경 (안방 작업일 수 있다. 다음 체크포인트에 함께 저장된다)\n{dirty}\n"
    return out


def parse_frontmatter(text: str) -> tuple[dict, str]:
    """맨 앞 `---` 머리말의 `키: 값`만 읽는다(목록은 [a, b] 한 줄 형식)."""
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---", 4)
    if end < 0:
        return {}, text
    meta = {}
    for ln in text[4:end].splitlines():
        k, sep, v = ln.partition(":")
        if sep and k.strip():
            v = v.strip()
            meta[k.strip()] = [x.strip() for x in v[1:-1].split(",") if x.strip()] if v.startswith("[") and v.endswith("]") else v
    return meta, text[end + 4:].lstrip("\n")


def parse_milestones(text: str) -> dict:
    """주간 문서를 제목(##/###) 단위 구역과 항목으로 나눈다. `- [ ]`/`- [x]`가 있으면 진행률을 센다."""
    meta, body = parse_frontmatter(text)
    # 머리말이 있는 문서도 편집 대상 줄 번호는 원본 파일 기준이어야 한다.
    line_offset = len(text[:len(text) - len(body)].splitlines())
    title, sections, cur = "", [], None
    for line, ln in enumerate(body.splitlines(), line_offset + 1):
        if ln.startswith("# ") and not title:
            title = ln[2:].strip()
            continue
        h = re.match(r"^(#{2,3})\s+(.*)", ln)
        if h:
            cur = {"level": len(h.group(1)), "title": h.group(2).strip(), "items": [], "done": 0, "total": 0}
            sections.append(cur)
            continue
        it = re.match(r"^(\s*)(?:[-*]|\d+\.)\s+(.*)", ln)
        if not cur or not it:
            continue
        txt, check = it.group(2), None
        c = re.match(r"^\[([ xX])\]\s+(.*)", txt)
        if c:
            check, txt = c.group(1) != " ", c.group(2)
            cur["total"] += 1
            cur["done"] += int(check)
        # line은 API가 임의 경로 대신 현재 문서의 한 줄만 바꾸게 하는 식별자다.
        # 수동 추가 항목은 화면에서 지울 수 있도록 원본에만 남기는 표식을 감춘다.
        manual = "<!-- magi:manual -->" in txt
        txt = txt.replace("<!-- magi:manual -->", "").rstrip()
        cur["items"].append({"line": line, "depth": len(it.group(1).expandtabs(2)) // 2,
                             "text": txt[:500], "check": check, "manual": manual})
    return {"title": title, "meta": meta, "sections": sections,
            "done": sum(s["done"] for s in sections), "total": sum(s["total"] for s in sections)}


def milestone_weeks(project: str) -> list[str]:
    d = doc_dir(project, "milestones")
    return sorted(f.name[:-3] for f in d.iterdir() if WEEK_FILE_RE.match(f.name)) if d else []


def milestone_file(project: str, week: str) -> Path | None:
    """설정된 주간 문서 안의 실제 파일만 반환한다. 요청이 경로가 되지 않게 한다."""
    if project not in PROJECTS or week not in milestone_weeks(project):
        return None
    return doc_dir(project, "milestones") / f"{week}.md"


def update_milestone(project: str, body: dict) -> tuple[int, dict]:
    """사용자 UI가 요청한 체크·수동 항목만 갱신한다.

    AI가 문서 전체를 덮어쓰는 통로가 되지 않도록 기존 항목은 체크 토글만 허용하고,
    삭제는 이 UI가 추가한 `magi:manual` 항목에만 한정한다.
    """
    week, action = str(body.get("week") or "").strip(), str(body.get("action") or "").strip()
    if not week:
        weeks = milestone_weeks(project)
        if weeks:
            week = weeks[-1]
    path = milestone_file(project, week)
    if not path:
        return 400, {"error": "unknown week"}
    # AI 차례가 돌고 있어도 막지 않는다. 한 번의 읽기-수정-쓰기라 겹칠 틈이 짧고,
    # AI 편집 도구는 읽은 뒤 파일이 바뀌면 스스로 다시 읽는다. (커밋·푸시만 AI 차례를 기다린다)
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        return 500, {"error": str(e)}
    lines = raw.splitlines(keepends=True)

    if action == "toggle":
        try:
            line = int(body.get("line"))
        except (TypeError, ValueError):
            return 400, {"error": "bad line"}
        if not 1 <= line <= len(lines) or not isinstance(body.get("checked"), bool):
            return 400, {"error": "bad request"}
        old = lines[line - 1]
        hit = re.match(r"^(\s*(?:[-*]|\d+\.)\s+)(?:\[([ xX])\]\s+)?(.*)$", old.rstrip("\r\n"))
        if not hit:
            return 409, {"error": "stale item"}
        if hit.group(3).startswith("담당:"):
            return 400, {"error": "owner item"}
        ending = "\r\n" if old.endswith("\r\n") else "\n" if old.endswith("\n") else ""
        lines[line - 1] = hit.group(1) + ("[x] " if body["checked"] else "[ ] ") + hit.group(3) + ending
    elif action == "add":
        title = str(body.get("text") or "").strip()
        if not title or len(title) > 300 or "\n" in title or "\r" in title or "\x00" in title:
            return 400, {"error": "bad text"}
        # Markdown 구조를 깨지 않게 제목 기호는 일반 텍스트로 표시한다.
        title = title.replace("<!--", "＜!--")
        m_qa = re.search(r"\b(QA-\d+)\b", title)
        if m_qa and re.search(rf"\b{re.escape(m_qa.group(1))}\b", raw):
            return 409, {"error": "already_exists", "detail": f"{m_qa.group(1)} 항목은 이미 {week} 마일스톤에 포함되어 있습니다."}
        if any(title in l for l in lines):
            return 409, {"error": "already_exists", "detail": f"'{title}' 항목은 이미 {week} 마일스톤에 등록되어 있습니다."}
        heading = "## 사용자 추가 작업"
        if not re.search(r"^## 사용자 추가 작업\s*$", raw, re.MULTILINE):
            if raw and not raw.endswith(("\n", "\r")):
                lines.append("\n")
            lines.extend(["\n", heading + "\n", "\n"])
        lines.append(f"- [ ] {title} <!-- magi:manual -->\n")
    elif action == "remove":
        try:
            line = int(body.get("line"))
        except (TypeError, ValueError):
            return 400, {"error": "bad line"}
        if not 1 <= line <= len(lines) or "<!-- magi:manual -->" not in lines[line - 1]:
            return 409, {"error": "stale item"}
        if not re.match(r"^\s*(?:[-*]|\d+\.)\s+\[[ xX]\]\s+", lines[line - 1]):
            return 409, {"error": "stale item"}
        del lines[line - 1]
    else:
        return 400, {"error": "bad action"}

    try:
        path.write_text("".join(lines), encoding="utf-8")
    except OSError as e:
        return 500, {"error": str(e)}
    BUS.emit({"type": "milestones", "project": project, "week": week})
    return 200, {"ok": True, "week": week}


def qa_files(project: str) -> list[Path]:
    d = doc_dir(project, "qa")
    if not d:
        return []
    files = []
    for f in d.iterdir():
        if re.match(r"^QA-\d+\.md$", f.name, re.IGNORECASE):
            files.append(f)
    return sorted(files, key=lambda f: int(re.search(r"\d+", f.name).group()), reverse=True)


def parse_qa_doc(text: str, filename: str = "") -> dict:
    meta, body = parse_frontmatter(text)
    sections = {}
    cur_sec = None
    cur_lines = []
    for line in body.splitlines():
        m = re.match(r"^##\s+(.*)", line)
        if m:
            if cur_sec:
                sections[cur_sec] = "\n".join(cur_lines).strip()
            cur_sec = m.group(1).strip()
            cur_lines = []
        elif cur_sec:
            cur_lines.append(line)
    if cur_sec:
        sections[cur_sec] = "\n".join(cur_lines).strip()

    qid = meta.get("id") or (filename[:-3] if filename.endswith(".md") else "QA-000")
    return {
        "id": qid,
        "priority": meta.get("priority", "P1"),
        "status": meta.get("status", "미착수"),
        "reporter": meta.get("reporter", "사용자"),
        "area": meta.get("area", "미분류"),
        "assignee": meta.get("assignee", ""),
        "version": meta.get("version", "0.2.0"),
        "symptom": sections.get("증상", ""),
        "repro": sections.get("재현 방법", "-"),
        "fix_content": sections.get("수정 내용", "-"),
        "note": sections.get("비고", "-"),
    }


def get_project_bundle_version(project: str) -> str:
    proj = PROJECTS.get(project) or {}
    base = project_path(proj)
    settings_file = base / "ProjectSettings" / "ProjectSettings.asset"
    if settings_file.is_file():
        try:
            content = settings_file.read_text(encoding="utf-8", errors="replace")
            m = re.search(r"bundleVersion:\s*([^\r\n]+)", content)
            if m:
                return m.group(1).strip()
        except OSError:
            pass
    return "0.2.0"


STANDARD_QA_AREAS = [
    "Quest/Dialogue",
    "Item/Inventory",
    "Character",
    "Combat",
    "Camera",
    "Audio",
    "Build",
    "Save",
    "Map",
    "UI",
]


def extract_qa_major_area(area_str: str) -> str:
    if not area_str or area_str == "미분류":
        return "미분류"
    clean = area_str.strip()
    for std in STANDARD_QA_AREAS:
        if clean == std or clean.startswith(std + "/") or clean.startswith(std + " /"):
            return std
    return clean.split("/")[0].split("·")[0].strip()


def list_project_qa(project: str) -> dict:
    d = doc_dir(project, "qa")
    if not d:
        return {"items": [], "configured": False, "version": get_project_bundle_version(project), "areas": []}
    files = qa_files(project)
    items = []
    areas = set()
    for f in files:
        try:
            item = parse_qa_doc(f.read_text(encoding="utf-8"), f.name)
            items.append(item)
            if item["area"] and item["area"] != "미분류":
                major = extract_qa_major_area(item["area"])
                if major and major != "미분류":
                    areas.add(major)
        except OSError:
            continue
    # 표준 영역 순서대로 정렬하고, 기타 영역이 있다면 뒤에 추가
    sorted_areas = [a for a in reversed(STANDARD_QA_AREAS) if a in areas]
    for a in sorted(areas):
        if a not in sorted_areas:
            sorted_areas.append(a)

    weeks = milestone_weeks(project)
    latest_week = weeks[-1] if weeks else ""
    ms_qas = []
    if latest_week:
        mf = milestone_file(project, latest_week)
        if mf and mf.exists():
            try:
                ms_text = mf.read_text(encoding="utf-8")
                ms_qas = sorted(list(set(re.findall(r"\b(QA-\d+)\b", ms_text))))
            except OSError:
                pass

    return {
        "items": items,
        "configured": True,
        "version": get_project_bundle_version(project),
        "areas": sorted_areas,
        "latest_week": latest_week,
        "milestone_qas": ms_qas
    }


def handle_qa_action(project: str, body: dict) -> tuple[int, dict]:
    d = doc_dir(project, "qa")
    if not d:
        return 400, {"error": "QA directory not configured"}
    # QA는 건마다 파일이 따로 있고 번호는 qa_new.py가 중복 없이 발급하므로 AI 차례 중에도 받는다.

    action = str(body.get("action") or "")

    if action == "add":
        title = str(body.get("title") or body.get("symptom") or "").strip()
        if not title:
            return 400, {"error": "empty title"}
        priority = str(body.get("priority") or "P1")
        if priority not in ("P0", "P1", "P2"):
            priority = "P1"
        repro = str(body.get("repro") or "-").strip()
        reporter = str(body.get("reporter") or "사용자").strip()
        area = str(body.get("area") or "미분류").strip()
        version = get_project_bundle_version(project)

        proj_root = project_path(PROJECTS[project])
        qa_script = proj_root / "Tools" / "qa_new.py"
        created_id = None

        if qa_script.is_file():
            cmd = [
                sys.executable, str(qa_script),
                "--title", title,
                "--priority", priority,
                "--repro", repro,
                "--reporter", reporter,
                "--area", area,
                "--version", version,
                "--json",
            ]
            try:
                res = subprocess.run(cmd, cwd=str(proj_root), capture_output=True, text=True)
                if res.returncode == 0:
                    try:
                        res_data = json.loads(res.stdout)
                        if res_data.get("ok"):
                            created_id = res_data.get("id")
                    except json.JSONDecodeError:
                        m = re.search(r"QA-\d+", res.stdout)
                        if m:
                            created_id = m.group()
                else:
                    return 500, {"error": res.stderr.strip() or "failed to create QA via script"}
            except Exception as e:
                return 500, {"error": str(e)}

        if not created_id:
            max_num = 0
            for f in d.iterdir():
                m = re.match(r"^QA-(\d+)\.md$", f.name, re.IGNORECASE)
                if m:
                    try:
                        num = int(m.group(1))
                        if num > max_num:
                            max_num = num
                    except ValueError:
                        pass
            if max_num < 262:
                max_num = 262

            for candidate in range(max_num + 1, max_num + 50):
                cid = f"QA-{candidate:03d}"
                fp = d / f"{cid}.md"
                content = f"""---
id: {cid}
priority: {priority}
status: 미착수
reporter: {reporter}
area: {area}
assignee:
version: {version}
---

# [{cid}] {title}

- **우선순위**: {priority}
- **상태**: 미착수
- **발견자**: {reporter}
- **영역**: {area}
- **담당자**: -
- **발견 버전**: {version}

## 증상
{title}

## 재현 방법
{repro}

## 수정 내용
-

## 비고
-
"""
                try:
                    fd = os.open(fp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                    with os.fdopen(fd, "w", encoding="utf-8") as out_f:
                        out_f.write(content)
                    created_id = cid
                    break
                except FileExistsError:
                    continue

        if not created_id:
            return 500, {"error": "failed to allocate QA id"}

        BUS.emit({"type": "qa", "project": project, "id": created_id, "action": "add"})
        return 200, {"ok": True, "id": created_id}

    elif action == "update":
        qa_id = str(body.get("id") or "").strip()
        if not re.match(r"^QA-\d+$", qa_id, re.IGNORECASE):
            return 400, {"error": "invalid qa id format"}
        qa_id = qa_id.upper()
        fp = d / f"{qa_id}.md"
        if not fp.is_file():
            return 404, {"error": "unknown qa id"}

        new_status = body.get("status")
        if new_status:
            ALLOWED_STATUSES = {"미착수", "진행 중", "수정 완료(검증 대기)", "완료", "재작업"}
            if new_status not in ALLOWED_STATUSES:
                return 400, {"error": f"invalid status: {new_status}"}
            new_status = str(new_status)
        new_priority = body.get("priority")
        if new_priority:
            if new_priority not in ("P0", "P1", "P2"):
                return 400, {"error": f"invalid priority: {new_priority}"}
            new_priority = str(new_priority)
        new_assignee = body.get("assignee")
        if new_assignee is not None:
            new_assignee = str(new_assignee).strip().replace("\r", "").replace("\n", " ")
        new_fix_content = body.get("fix_content")
        if new_fix_content:
            new_fix_content = str(new_fix_content).strip()
        new_area = body.get("area")
        if new_area:
            new_area = str(new_area).strip().replace("\r", "").replace("\n", " ")
        new_note = body.get("note")
        if new_note:
            new_note = str(new_note).strip()

        proj_root = project_path(PROJECTS[project])
        qa_script = proj_root / "Tools" / "qa_new.py"
        updated_ok = False

        if qa_script.is_file():
            cmd = [
                sys.executable, str(qa_script),
                "--action", "update",
                "--id", qa_id,
                "--json"
            ]
            if new_status:
                cmd.extend(["--status", new_status])
            if new_priority:
                cmd.extend(["--priority", new_priority])
            if new_assignee is not None:
                cmd.extend(["--assignee", new_assignee])
            if new_fix_content:
                cmd.extend(["--fix-content", new_fix_content])
            if new_area:
                cmd.extend(["--area", new_area])
            if new_note:
                cmd.extend(["--note", new_note])

            try:
                res = subprocess.run(cmd, cwd=str(proj_root), capture_output=True, text=True)
                if res.returncode == 0:
                    updated_ok = True
            except Exception:
                pass

        if not updated_ok:
            # 단일 스크립트 미존재 시 폴백: 원본 파일의 커스텀 섹션을 100% 보존하는 부분 갱신
            try:
                doc = fp.read_text(encoding="utf-8")
                # 1. Frontmatter 갱신
                if doc.startswith("---\n"):
                    end_idx = doc.find("\n---", 4)
                    if end_idx >= 0:
                        fm_lines = doc[4:end_idx].splitlines()
                        fields = {
                            "status": new_status,
                            "priority": new_priority,
                            "assignee": new_assignee,
                            "area": new_area,
                        }
                        updated_keys = set()
                        new_fm = []
                        for ln in fm_lines:
                            k, sep, v = ln.partition(":")
                            kc = k.strip()
                            if sep and kc in fields and fields[kc] is not None:
                                new_fm.append(f"{kc}: {fields[kc]}")
                                updated_keys.add(kc)
                            else:
                                new_fm.append(ln)
                        for k, val in fields.items():
                            if val is not None and k not in updated_keys:
                                new_fm.append(f"{k}: {val}")
                        doc = "---\n" + "\n".join(new_fm) + doc[end_idx:]

                # 2. 요약 불릿 라인 갱신
                if new_status:
                    doc = re.sub(r"(\n-\s*\*\*상태\*\*:\s*).*", rf"\g<1>{new_status}", doc)
                if new_priority:
                    doc = re.sub(r"(\n-\s*\*\*우선순위\*\*:\s*).*", rf"\g<1>{new_priority}", doc)
                if new_assignee is not None:
                    doc = re.sub(r"(\n-\s*\*\*담당자\*\*:\s*).*", rf"\g<1>{new_assignee or '-'}", doc)
                if new_area:
                    doc = re.sub(r"(\n-\s*\*\*영역\*\*:\s*).*", rf"\g<1>{new_area}", doc)

                # 3. 섹션 부분 치환
                def replace_sec(doc_str: str, title: str, new_val: str) -> str:
                    pat = rf"(^##\s+{re.escape(title)}\s*\n)(?:.*?(?=\n##|\Z))"
                    m = re.search(pat, doc_str, flags=re.DOTALL | re.MULTILINE)
                    if m:
                        return doc_str[:m.start()] + m.group(1) + new_val.strip() + "\n" + doc_str[m.end():]
                    return doc_str.rstrip() + f"\n\n## {title}\n{new_val.strip()}\n"

                if new_fix_content:
                    doc = replace_sec(doc, "수정 내용", new_fix_content)
                if new_note:
                    final_note = new_note
                    if new_status == "재작업" and not new_note.startswith("["):
                        import datetime
                        now_str = datetime.date.today().strftime("%m/%d")
                        curr_doc = parse_qa_doc(doc, fp.name)
                        exist_note = (curr_doc.get("note") or "").strip()
                        if exist_note and exist_note != "-":
                            final_note = f"[{now_str} 재작업] {new_note}\n{exist_note}"
                        else:
                            final_note = f"[{now_str} 재작업] {new_note}"
                    doc = replace_sec(doc, "비고", final_note)

                fp.write_text(doc, encoding="utf-8")
            except OSError as e:
                return 500, {"error": str(e)}

        BUS.emit({"type": "qa", "project": project, "id": qa_id, "action": "update"})
        return 200, {"ok": True, "id": qa_id}

    return 400, {"error": "bad action"}


# ---------------------------------------------------------------- AI 세션 이어가기
# 매 차례 CLI를 새로 띄우면 AI가 앞에서 읽은 코드를 잊어 매번 다시 찾아 읽는다.
# 대화방 × AI × (수정/읽기·모델)마다 CLI 세션 ID를 저장해 두고 다음 차례에는 그 세션을 이어 부른다.
# 이어 부를 때는 규칙·대화 기록을 다시 보내지 않고, 지난 차례 이후 새 메시지와 바뀐 파일만 보낸다.

SESSION_KINDS = {
    # json: 결과에서 세션 ID·본문·사용량을 읽기 위한 출력 형식, resume: 이어 부를 때 붙이는 인자
    # preset: 새 세션 ID를 미리 정해 주는 인자. 작업자가 중간에 멈춰도 그 세션을 이어 부를 수 있다.
    "claude": {"json": ["--output-format", "stream-json", "--verbose", "--include-partial-messages"], "resume": ["--resume", "{sid}"], "before_dash": False,
               "preset": ["--session-id", "{sid}"]},
    "codex": {"json": ["--json"], "resume": ["resume", "{sid}"], "before_dash": True},
    "agy": {"json": ["--output-format", "json"], "resume": ["--conversation", "{sid}"], "before_dash": False},
}


def session_kind(a: dict) -> str:
    if not CONFIG.get("sessions", True) or a.get("session") is False:
        return ""
    name = _exe_stem((a.get("command") or [""])[0])
    return name if name in SESSION_KINDS else ""


def parse_cli_output(kind: str, stdout: str) -> dict:
    """CLI의 json 출력에서 {text, sid, usage, error}를 꺼낸다. 읽지 못하면 빈 dict."""
    out: dict = {}
    try:
        if kind == "codex":
            for ln in stdout.splitlines():
                ln = ln.strip()
                if not ln.startswith("{"):
                    continue
                try:
                    ev = json.loads(ln)
                except ValueError:
                    continue
                t = ev.get("type")
                if t == "thread.started":
                    out["sid"] = ev.get("thread_id", "")
                elif t == "turn.completed":
                    u = ev.get("usage") or {}
                    out["usage"] = {"input": int(u.get("input_tokens") or 0), "cached": int(u.get("cached_input_tokens") or 0),
                                    "output": int(u.get("output_tokens") or 0)}
                elif t == "item.completed" and (ev.get("item") or {}).get("type") == "agent_message":
                    out["text"] = ev["item"].get("text", "")
                elif t in ("turn.failed", "error"):
                    out["error"] = json.dumps(ev, ensure_ascii=False)[:600]
            return out
        line = next((ln for ln in reversed(stdout.strip().splitlines()) if ln.strip().startswith("{")), "")
        d = json.loads(line) if line else {}
        if not isinstance(d, dict) or not d:
            return {}
        if kind == "claude":
            u = d.get("usage") or {}
            cached = int(u.get("cache_read_input_tokens") or 0)
            out = {"sid": d.get("session_id", ""), "text": d.get("result") or "",
                   "usage": {"input": int(u.get("input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0) + cached,
                             "cached": cached, "output": int(u.get("output_tokens") or 0)}}
            if d.get("is_error"):
                out["error"] = d.get("result") or d.get("subtype") or "오류"
        elif kind == "agy":
            u = d.get("usage") or {}
            out = {"sid": d.get("conversation_id", ""), "text": d.get("response") or "",
                   "usage": {"input": int(u.get("input_tokens") or 0), "cached": int(u.get("cache_read_tokens") or 0),
                             "output": int(u.get("output_tokens") or 0)}}
            if (d.get("status") or "SUCCESS") != "SUCCESS":
                out["error"] = d.get("error") or d.get("response") or d.get("status")
    except (ValueError, TypeError, AttributeError):
        return {}
    return out


class Sessions:
    """data/sessions/<프로젝트>.json — {대화: {세션키: {sid, last_id, last_out, head, calls, ctx, charter, at}}}"""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.dir = DATA / "sessions"

    def _file(self, project: str) -> Path:
        return self.dir / f"{project}.json"

    def _read(self, project: str) -> dict:
        try:
            return json.loads(self._file(project).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def get(self, project: str, tid: str, skey: str) -> dict | None:
        """이어 쓸 수 있는 세션이면 돌려준다. 너무 길거나 오래됐거나 규칙이 바뀌었으면 버린다."""
        with self.lock:
            s = self._read(project).get(tid, {}).get(skey)
        if not s or not s.get("sid"):
            return None
        why = ""
        if s.get("calls", 0) >= CONFIG.get("session_max_calls", 30):
            why = "차례 수"
        elif s.get("ctx", 0) >= CONFIG.get("session_max_tokens", 150000):
            why = "길이"
        elif time.time() - s.get("at", 0) > CONFIG.get("session_idle_seconds", 4 * 3600):
            why = "오래 쉼"
        elif s.get("charter") != charter_mtime():
            why = "규칙 변경"
        if why:
            self.drop(project, tid, skey)
            return None
        return s

    def put(self, project: str, tid: str, skey: str, data: dict) -> None:
        with self.lock:
            allp = self._read(project)
            allp.setdefault(tid, {})[skey] = data
            self.dir.mkdir(parents=True, exist_ok=True)
            atomic_write(self._file(project), json.dumps(allp, ensure_ascii=False, indent=1))

    def drop(self, project: str, tid: str, skey: str | None = None) -> None:
        with self.lock:
            allp = self._read(project)
            if tid not in allp:
                return
            if skey:
                allp[tid].pop(skey, None)
            else:
                allp.pop(tid, None)
            atomic_write(self._file(project), json.dumps(allp, ensure_ascii=False, indent=1))


SESSIONS = Sessions()


# ---------------------------------------------------------------- 패치노트
# 원본: 작업 문서의 `## 패치노트` 줄(신규|개선|수정|밸런스: …). 버전 기준: Docs/PatchNotes/versions.md 표의 커밋.
# 화면: 발표된 버전은 Docs/PatchNotes/<버전>.md, 다음 버전(미발표)은 직전 버전 이후 새 작업 문서들의 줄을 모아 보여 준다.

PATCH_CATS = ["신규", "개선", "수정", "밸런스"]
PATCH_LINE_RE = re.compile(r"^\s*[-*]\s*(신규|개선|수정|밸런스)\s*[:：]\s*(.+)$")
VERSION_RE = re.compile(r"^\d+(?:\.\d+){1,3}[\w.-]*$")


def patch_dir(project: str) -> Path:
    return doc_dir(project, "patchnotes") or (project_path(PROJECTS[project]) / "Docs" / "PatchNotes")


def read_versions(project: str) -> list[dict]:
    """versions.md 표: | 버전 | 날짜 | 커밋 | 비고 |"""
    f = patch_dir(project) / "versions.md"
    out = []
    try:
        lines = f.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return out
    for ln in lines:
        cells = [c.strip().strip("`") for c in ln.strip().strip("|").split("|")]
        if len(cells) >= 3 and VERSION_RE.match(cells[0]):
            out.append({"version": cells[0], "date": cells[1], "commit": cells[2], "note": cells[3] if len(cells) > 3 else ""})
    return out


def current_game_version(project: str) -> str:
    f = project_path(PROJECTS[project]) / "ProjectSettings" / "ProjectSettings.asset"
    try:
        m = re.search(r"^\s*bundleVersion:\s*(\S+)", f.read_text(encoding="utf-8", errors="ignore"), re.M)
        return m.group(1) if m else ""
    except OSError:
        return ""


def worklog_patch(text: str) -> list[dict]:
    """작업 문서의 `## 패치노트` 줄들. 칸이 없으면 None 대신 빈 목록, `없음`이면 [{"none": True}]."""
    out, section, seen = [], "", False
    for ln in text.splitlines():
        st = ln.strip()
        if st.startswith("## "):
            section = st[3:].strip()
            if section == "패치노트":
                seen = True
            continue
        if section != "패치노트" or not st:
            continue
        m = PATCH_LINE_RE.match(st)
        if m:
            out.append({"cat": m.group(1), "text": m.group(2).strip()})
        elif re.search(r"없음", st):
            out.append({"none": True})
    return out if seen else []


def pending_patchnotes(project: str) -> dict:
    """직전 버전 기준 커밋 이후 새로 생긴(또는 기준이 없으면 패치노트 칸이 있는) 작업 문서들의 패치노트 줄."""
    versions = read_versions(project)
    base = versions[-1]["commit"] if versions else ""
    cwd = project_path(PROJECTS[project])
    old: set[str] = set()
    if base and PROJECTS[project].get("vcs", "git") == "git":
        code, out, _ = git_raw(cwd, "ls-tree", "-r", "--name-only", base, "--", "Docs/Worklogs", timeout=60)
        if code == 0:
            old = {ln.strip() for ln in out.splitlines() if ln.strip()}
        else:
            base = ""
    items, missing, internal = [], [], 0
    for f in worklog_files(project):
        rel = str(f.relative_to(cwd)) if cwd in f.parents else str(f)
        if rel in old:
            continue
        info = read_worklog(f)
        if not info:
            continue
        notes = worklog_patch(info["text"])
        if not notes:
            if base:              # 기준 이후 문서인데 칸이 없음
                missing.append({"key": info["key"], "title": info["title"]})
            continue
        for n in notes:
            if n.get("none"):
                internal += 1
                continue
            items.append({"cat": n["cat"], "text": n["text"], "key": info["key"], "title": info["title"],
                          "state": info["state"], "verified": not re.search(r"대기|미검증|미확인", info["state"] or "")})
        if not base and len(items) > 300:
            break
    items.sort(key=lambda x: x["key"])
    return {"base": base, "base_version": versions[-1]["version"] if versions else "", "items": items,
            "missing": missing[:200], "missing_count": len(missing), "internal": internal}


def patchnotes_summary(project: str) -> dict:
    d = patch_dir(project)
    files = []
    if d.is_dir():
        for f in d.glob("*.md"):
            if VERSION_RE.match(f.stem):
                files.append(f.stem)
    vers = read_versions(project)
    known = {v["version"] for v in vers}
    for v in files:
        if v not in known:
            vers.append({"version": v, "date": "", "commit": "", "note": ""})
    for v in vers:
        v["has_notes"] = v["version"] in files

    def vkey(v):
        return [int(x) if x.isdigit() else 0 for x in re.split(r"[.\-]", v["version"])]
    vers.sort(key=vkey, reverse=True)
    return {"current": current_game_version(project), "versions": vers, "pending": pending_patchnotes(project),
            "cats": PATCH_CATS}


def patchnote_text(project: str, version: str) -> str | None:
    if not VERSION_RE.match(version or ""):
        return None
    f = patch_dir(project) / f"{version}.md"
    try:
        return f.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None

# ---------------------------------------------------------------- 유니티 원격 작업
# 유니티 에디터 쪽 Assets/Editor/MagiRemoteActions.cs 가 Library/MAGI/alive.json 에 상태와 작업 목록을 적고,
# Library/MAGI/cmd/<id>.json 명령을 받아 실행한 뒤 <id>.result.json 을 남긴다. MAGI는 파일만 주고받는다.
UNITY_ID_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{6}$")


def unity_dir(project: str) -> Path | None:
    root = project_path(PROJECTS[project])
    return root / "Library" / "MAGI" if (root / "ProjectSettings").is_dir() else None


def unity_status(project: str) -> dict:
    d = unity_dir(project)
    if d is None:
        return {"unity": False}
    try:
        alive = json.loads((d / "alive.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {"unity": True, "online": False, "actions": []}
    age = time.time() - float(alive.get("epoch") or 0)
    alive.update(unity=True, online=age < 15, age=int(age))
    return alive


def unity_run(project: str, action: str) -> tuple[int, dict]:
    st = unity_status(project)
    if not st.get("unity"):
        return 400, {"error": "유니티 프로젝트가 아닙니다."}
    if not st.get("online"):
        return 409, {"error": "유니티 에디터가 응답하지 않습니다. 에디터가 켜져 있는지 확인해 주세요."}
    if action not in {a.get("id") for a in st.get("actions") or []}:
        return 400, {"error": "알 수 없는 작업"}
    cid = time.strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(3).hex()
    cmd = unity_dir(project) / "cmd"
    cmd.mkdir(parents=True, exist_ok=True)
    tmp = cmd / f"{cid}.tmp"
    tmp.write_text(json.dumps({"action": action}), encoding="utf-8")
    tmp.rename(cmd / f"{cid}.json")
    return 200, {"id": cid}


def unity_result(project: str, cid: str) -> dict:
    if not UNITY_ID_RE.match(cid or "") or unity_dir(project) is None:
        return {"state": "unknown"}
    cmd = unity_dir(project) / "cmd"
    res = cmd / f"{cid}.result.json"
    if res.exists():
        try:
            data = json.loads(res.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return {"state": "running"}
        try:
            res.unlink()
        except OSError:
            pass
        return dict(data, state="done")
    return {"state": "queued" if (cmd / f"{cid}.json").exists() else "running"}



# ---------------------------------------------------------------- 사용량 측정판
# data/usage.jsonl: MAGI가 부른 호출마다 CLI가 돌려준 토큰.
# 환산량 = 새 입력 + 캐시 읽기×0.1 + 출력×5 — 한도를 깎는 정도를 한 숫자로 비교하려는 어림값.
# data/limits.jsonl: 한도 소진이 난 순간의 누적 환산량 → 그 AI(모델)의 한도로 기억해 %로 보여 준다.

USAGE_FILE = DATA / "usage.jsonl"
LIMITS_FILE = DATA / "limits.jsonl"
WINDOWS = {"5h": 5 * 3600, "7d": 7 * 86400}


def units(r: dict) -> float:
    new_in = max(0, int(r.get("input") or 0) - int(r.get("cached") or 0))
    return new_in + int(r.get("cached") or 0) * 0.1 + int(r.get("output") or 0) * 5


def read_usage(since: float) -> list[dict]:
    out = []
    try:
        with open(USAGE_FILE, encoding="utf-8") as f:
            for ln in f:
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                if r.get("ts", 0) >= since:
                    out.append(r)
    except OSError:
        pass
    return out


def limit_window(reason: str) -> str:
    t = reason.lower()
    if re.search(r"week|weekly|7.?day|주간|일주일", t):
        return "7d"
    if re.search(r"5.?h|five.?hour|5시간|hourly", t):
        return "5h"
    return ""


# ---- 초기화 일정
# data/resets.json: {AI: {"weekly": 기준 초기화 시각(epoch)}} — 기준 + 7일×k 마다 주간 한도가 0으로 돌아간다.
# 5시간 한도는 '첫 사용부터 5시간' 묶음으로 센다(클로드 방식). 정해진 시각이 아니라 사용 기록에서 계산한다.
RESETS_FILE = DATA / "resets.json"
WEEK = 7 * 86400
DOW = {"월": 0, "화": 1, "수": 2, "목": 3, "금": 4, "토": 5, "일": 6,
       "mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def read_resets() -> dict:
    try:
        return json.loads(RESETS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def set_reset(aid: str, text: str) -> tuple[bool, str]:
    """'월 04:00'(매주 그 요일·시각) 또는 '6일 14시간'(지금부터 남은 시간) 또는 '끄기'."""
    t = text.strip().lower()
    data = read_resets()
    if t in ("", "끄기", "없음", "off"):
        data.pop(aid, None)
    else:
        now = time.time()
        m = re.match(r"^(월|화|수|목|금|토|일|mon|tue|wed|thu|fri|sat|sun)\w*\s*(오전|오후|am|pm)?\s*(\d{1,2})(?:[:시]\s*(\d{1,2}))?\s*분?\s*(오전|오후|am|pm)?", t)
        if m:
            pm = (m.group(2) or m.group(5) or "") in ("오후", "pm")
            h = int(m.group(3)) % 24 + (12 if pm and int(m.group(3)) < 12 else 0)
            mi = int(m.group(4) or 0)
            lt = time.localtime(now)
            today0 = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
            ahead = (DOW[m.group(1)[:3] if m.group(1)[0].isascii() else m.group(1)] - lt.tm_wday) % 7
            at = today0 + ahead * 86400 + h * 3600 + mi * 60
            if at <= now:
                at += WEEK
        else:
            d = re.search(r"(\d+)\s*(?:일|d)", t)
            h = re.search(r"(\d+)\s*(?:시간|h)", t)
            mi = re.search(r"(\d+)\s*(?:분|m(?!o))", t)
            if not (d or h or mi):
                return False, "형식: '월 04:00' 또는 '6일 14시간' 또는 '끄기'"
            at = now + int(d.group(1) if d else 0) * 86400 + int(h.group(1) if h else 0) * 3600 + int(mi.group(1) if mi else 0) * 60
        lt2 = time.localtime(at)
        label = f"{'월화수목금토일'[lt2.tm_wday]} {lt2.tm_hour:02d}:{lt2.tm_min:02d}"   # '6일 14시간'도 요일·시각으로 저장
        data[aid] = {"weekly": round(at), "text": label, "set_at": round(now)}
    DATA.mkdir(parents=True, exist_ok=True)
    atomic_write(RESETS_FILE, json.dumps(data, ensure_ascii=False, indent=1))
    return True, ""


def week_bounds(aid: str, now: float | None = None) -> tuple[float, float] | None:
    """(지난 초기화, 다음 초기화). 일정이 없으면 None."""
    now = now or time.time()
    w = (read_resets().get(aid) or {}).get("weekly")
    if not w:
        return None
    k = (now - w) // WEEK
    last = w + k * WEEK
    return last, last + WEEK


def next_weekly_reset(aid: str) -> float | None:
    b = week_bounds(aid)
    return b[1] if b else None


def block_start(rows: list[dict], now: float) -> float | None:
    """5시간 묶음: 앞 묶음이 끝난 뒤 첫 사용이 새 묶음의 시작. 지금 열린 묶음의 시작 시각."""
    start = None
    for r in sorted(rows, key=lambda x: x["ts"]):
        if start is None or r["ts"] >= start + 5 * 3600:
            start = r["ts"]
    return start if start is not None and now < start + 5 * 3600 else None


def window_rows(aid: str, rows: list[dict], w: str, now: float) -> tuple[list[dict], float | None]:
    """그 창에 들어가는 호출과 창이 닫히는(초기화되는) 시각."""
    mine = [r for r in rows if r.get("agent") == aid]
    if w == "5h":
        # 클로드는 '첫 사용부터 5시간' 묶음, 제미나이 등은 굴러가는 5시간(쓴 양이 5시간 뒤 하나씩 풀림).
        if (AGENTS[aid].get("limit_5h") or ("block" if cli_name(aid) == "claude" else "rolling")) == "rolling":
            rs = [r for r in mine if r["ts"] >= now - 5 * 3600]
            return rs, (max(r["ts"] for r in rs) + 5 * 3600) if rs else None
        st = block_start([r for r in mine if r["ts"] >= now - 10 * 3600], now)
        return ([r for r in mine if st is not None and r["ts"] >= st], (st + 5 * 3600) if st else None)
    b = week_bounds(aid, now)
    if b:
        return [r for r in mine if r["ts"] >= b[0]], b[1]
    rs = [r for r in mine if r["ts"] >= now - WEEK]       # 굴러가는 7일: 마지막 사용 7일 뒤 완전히 풀림
    return rs, (max(r["ts"] for r in rs) + WEEK) if rs else None


def reset_time_from_text(text: str) -> float | None:
    """한도 오류 문구 속 '다시 쓸 수 있는 시각'. 예: 'resets 3pm', 'resets at 15:00', 'try again in 2h 10m', '|1795000000'."""
    t = text.lower()
    now = time.time()
    m = re.search(r"\|(1[6-9]\d{8})\b", t)            # 클로드 'limit reached|<epoch>'
    if m:
        return float(m.group(1))
    m = re.search(r"(?:try again|retry|resets?|available)\s+(?:in|after)\s+((?:\d+\s*(?:d|day|days|h|hr|hrs|hour|hours|m|min|mins|minutes)\s*)+)", t)
    if m:
        sec = 0
        for n, u in re.findall(r"(\d+)\s*(d|day|days|h|hr|hrs|hour|hours|m|min|mins|minutes)", m.group(1)):
            sec += int(n) * (86400 if u.startswith("d") else 3600 if u.startswith("h") else 60)
        return now + sec if sec else None
    m = re.search(r"(?:resets?|try again|available)\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", t)
    if m and (m.group(2) or m.group(3)):
        h = int(m.group(1)) % 12 + (12 if m.group(3) == "pm" else 0) if m.group(3) else int(m.group(1))
        lt = time.localtime(now)
        at = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, h, int(m.group(2) or 0), 0, 0, 0, -1))
        return at + 86400 if at <= now else at
    return None


def record_limit_hit(aid: str, reason: str, until: float | None = None) -> None:
    now = time.time()
    rows = read_usage(now - 8 * 86400)
    model = PREFS.get(aid).get("model") or AGENTS[aid].get("default_model", "")
    sums = {w: round(sum(units(r) for r in window_rows(aid, rows, w, now)[0])) for w in WINDOWS}
    group = ""
    for g in AGENTS[aid].get("limit_groups") or []:
        # 지금 모델이 그 그룹이면서 문구에 그룹 이름이 있거나, 그룹 전용 모델만 쓰고 있었으면 그 그룹의 한도로 본다.
        if any(model.startswith(m) for m in g.get("models", [])) and (g["id"].lower() in reason.lower() or g.get("label", "").lower() in reason.lower()):
            group = g["id"]
            grow = [r for r in rows if r.get("agent") == aid and any(str(r.get("model") or "").startswith(m) for m in g.get("models", []))]
            sums = {w: round(sum(units(r) for r in window_rows(aid, grow, w, now)[0])) for w in WINDOWS}
    DATA.mkdir(parents=True, exist_ok=True)
    with open(LIMITS_FILE, "a", encoding="utf-8") as f:
        # 창 판단: 문구(weekly/5-hour) → 다시 쓸 수 있을 때까지 남은 시간(6시간 넘으면 주간) → 모델 묶음이면 주간
        win = limit_window(reason) or (("7d" if until - now > 6 * 3600 else "5h") if until else ("7d" if group else ""))
        f.write(json.dumps({"ts": now, "agent": aid, "model": model, "group": group, "window": win,
                            "units": sums, "until": until, "reason": reason[:300]}, ensure_ascii=False) + "\n")


CALIB_FILE = DATA / "calib.json"


def read_calib() -> dict:
    try:
        return json.loads(CALIB_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def calibrate(aid: str, key: str, remaining: float) -> tuple[bool, str]:
    """앱에 보이는 '남은 %'로 한도를 다시 계산한다: 한도 = 지금 창의 MAGI 사용량 ÷ (쓴 비율)."""
    if not 0 <= remaining < 100:
        return False, "남은 %는 0~99 사이로 넣어 주세요 (100%면 아직 쓴 게 없어 계산할 수 없어요)."
    now = time.time()
    rows = read_usage(now - 8 * 86400)
    if key in WINDOWS:
        used = sum(units(r) for r in window_rows(aid, rows, key, now)[0])
    else:
        gid, _, w = key.partition(":")
        g = next((g for g in AGENTS[aid].get("limit_groups") or [] if g["id"] == gid), None)
        if not g or w not in WINDOWS:
            return False, "알 수 없는 게이지"
        grow = [r for r in rows if r.get("agent") == aid and any(str(r.get("model") or "").startswith(m) for m in g.get("models", []))]
        used = sum(units(r) for r in window_rows(aid, grow, w, now)[0])
    if used <= 0:
        return False, "이 창에서 MAGI가 쓴 기록이 아직 없어 계산할 수 없어요. 조금 쓴 뒤에 다시 넣어 주세요."
    data = read_calib()
    data.setdefault(aid, {})[key] = {"remaining": remaining, "limit": round(used / ((100 - remaining) / 100)), "at": now}
    DATA.mkdir(parents=True, exist_ok=True)
    atomic_write(CALIB_FILE, json.dumps(data, ensure_ascii=False, indent=1))
    return True, ""


def read_limits() -> list[dict]:
    out = []
    try:
        with open(LIMITS_FILE, encoding="utf-8") as f:
            for ln in f:
                try:
                    out.append(json.loads(ln))
                except ValueError:
                    pass
    except OSError:
        pass
    return out


def usage_summary(project: str = "") -> dict:
    now = time.time()
    rows = read_usage(now - 8 * 86400)
    limits = read_limits()
    day0 = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))   # 오늘 0시(로컬)
    days = [day0 - 86400 * i for i in range(6, -1, -1)]
    titles = {}
    agents = {}
    resets = read_resets()
    calib = read_calib()
    for aid in AGENT_IDS:
        mine = [r for r in rows if r.get("agent") == aid]
        win = {}
        for w in WINDOWS:
            rs, closes = window_rows(aid, rows, w, now)
            win[w] = {"calls": len(rs), "units": round(sum(units(r) for r in rs)), "resets": closes,
                      "fixed": bool(w == "7d" and resets.get(aid)) or (w == "5h" and (AGENTS[aid].get("limit_5h") or ("block" if cli_name(aid) == "claude" else "rolling")) == "block"),
                      "new_in": sum(max(0, int(r.get("input") or 0) - int(r.get("cached") or 0)) for r in rs),
                      "cached": sum(int(r.get("cached") or 0) for r in rs), "output": sum(int(r.get("output") or 0) for r in rs)}
        # 한도 추정: 소진됐을 때의 누적 환산량 또는 사용자가 넣은 앱 %로 계산한 값 중 더 최근 것.
        est, est_at = {}, {}
        for lim in limits:
            if lim.get("agent") != aid or lim.get("group"):
                continue
            w = lim.get("window") or "5h"
            v = (lim.get("units") or {}).get(w, 0)
            if v > 0 and lim.get("ts", 0) >= est_at.get(w, 0):
                est[w], est_at[w] = v, lim.get("ts", 0)
        for key, c in (calib.get(aid) or {}).items():
            if key in WINDOWS and c.get("limit") and c.get("at", 0) >= est_at.get(key, 0):
                est[key], est_at[key] = c["limit"], c["at"]
        pct = {w: min(100, round(win[w]["units"] / est[w] * 100)) for w in est if est[w]}
        # 모델 전용 한도(예: 제미나이 Argon 주간): 그 모델을 쓴 호출만 따로 센다.
        groups = []
        for g in AGENTS[aid].get("limit_groups") or []:
            grow = [r for r in rows if r.get("agent") == aid and any(str(r.get("model") or "").startswith(m) for m in g.get("models", []))]
            for w in g.get("windows", ["7d"]):
                rs, closes = window_rows(aid, grow, w, now)
                used = round(sum(units(r) for r in rs))
                key = f"{g['id']}:{w}"
                lim_v, lim_at = 0, 0
                for lim in limits:
                    if lim.get("agent") == aid and lim.get("group") == g["id"] and (lim.get("units") or {}).get(w):
                        lim_v, lim_at = lim["units"][w], lim.get("ts", 0)
                c = (calib.get(aid) or {}).get(key) or {}
                if c.get("limit") and c.get("at", 0) >= lim_at:
                    lim_v = c["limit"]
                gout = (PREFS.get(aid).get("group_out") or {}).get(g["id"])
                groups.append({"out_until": gout if gout and time.time() < float(gout) else None, "fallback": g.get("fallback", ""),
                               "key": key, "label": f"{g.get('label', g['id'])} · {'5시간' if w == '5h' else '주간'}",
                               "units": used, "calls": len(rs), "resets": closes, "est": lim_v,
                               "pct": min(100, round(used / lim_v * 100)) if lim_v else None})
        fresh = [r for r in mine if r["ts"] >= now - WINDOWS["7d"] and not r.get("resumed")]
        resumed = [r for r in mine if r["ts"] >= now - WINDOWS["7d"] and r.get("resumed")]
        avg = lambda rs: round(sum(max(0, int(r.get("input") or 0) - int(r.get("cached") or 0)) for r in rs) / len(rs)) if rs else 0
        by_model = {}
        for r in mine:
            if r["ts"] >= now - WINDOWS["7d"]:
                by_model[r.get("model") or "-"] = by_model.get(r.get("model") or "-", 0) + units(r)
        daily = [round(sum(units(r) for r in mine if d <= r["ts"] < d + 86400)) for d in days]
        p = PREFS.get(aid)
        agents[aid] = {"name": AGENTS[aid]["name"], "color": AGENTS[aid].get("color", ""), "win": win, "est": est, "pct": pct,
                       "groups": groups, "calib": {k: v.get("remaining") for k, v in (calib.get(aid) or {}).items()},
                       "reset_text": (resets.get(aid) or {}).get("text", ""),
                       "exhausted_until": p.get("exhausted_until") if p.get("exhausted") else None,
                       "fresh": {"calls": len(fresh), "avg_new_in": avg(fresh)},
                       "resumed": {"calls": len(resumed), "avg_new_in": avg(resumed)},
                       "by_model": {k: round(v) for k, v in sorted(by_model.items(), key=lambda kv: -kv[1])},
                       "daily": daily, "cli": PREFS.usage_view(aid)}
    top = {}
    for r in rows:
        if r["ts"] < now - WINDOWS["7d"]:
            continue
        k = (r.get("project", ""), r.get("thread", ""))
        top[k] = top.get(k, 0) + units(r)
    threads = []
    for (pj, tid), u in sorted(top.items(), key=lambda kv: -kv[1])[:8]:
        t = STORE.thread(pj, tid) if pj in PROJECTS else None
        threads.append({"project": pj, "thread": tid, "title": (t or {}).get("title", tid), "proposal": (t or {}).get("proposal", ""),
                        "units": round(u), "exists": bool(t)})
    return {"now": now, "days": days, "agents": agents, "threads": threads,
            "limits": sorted(limits, key=lambda x: -x.get("ts", 0))[:10]}


# ---------------------------------------------------------------- AI 도구 (MCP·플러그인)
# 각 CLI에 설치된 도구를 물어 목록을 만들고, MAGI가 막아 둔 도구는 사용자 승인으로 연다.
#   - 클로드: --allowedTools 목록 밖의 MCP는 막힌다 → 허용하면 mcp__<이름>을 붙인다.
#   - 코덱스: 샌드박스 네트워크가 정한 사이트만 열려 있다 → 허용하면 그 도메인을 붙인다.
#   - 설치가 필요하면 아래 접두의 명령만 승인 뒤 실행한다.

TOOL_LIST_CMDS = {"claude": [["mcp", "list"]], "codex": [["mcp", "list"]], "agy": [["mcp", "list"], ["plugin", "list"]]}
TOOL_INSTALL_CMDS = {"claude": [["mcp", "add"], ["plugin", "install"]], "codex": [["mcp", "add"]],
                     "agy": [["mcp", "add"], ["plugin", "install"]]}
DOMAIN_RE = re.compile(r"^(?:https?://)?([a-z0-9](?:[a-z0-9\-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?)+)/?$", re.I)
TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_.@/\-]{1,80}$")


def cli_name(aid: str) -> str:
    return _exe_stem((AGENTS.get(aid, {}).get("command") or [""])[0])


def tool_key(name: str) -> str:
    """도구 이름 → CLI가 쓰는 키. 클로드는 `claude.ai Google Sheets`를 `claude_ai_Google_Sheets`로 부른다."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", name.strip())


def parse_tool_list(cli: str, out: str) -> list[dict]:
    """CLI의 mcp/plugin 목록 출력 → [{name, key, enabled}]."""
    items: list[dict] = []
    for ln in out.splitlines():
        t = ln.strip()
        if not t or t[0] in "─-=│|#*" or t.lower().startswith(("checking", "no ", "name ", "warning", "error", "usage")):
            continue
        if cli == "claude":
            m = re.match(r"^(.+?):\s+\S", t)
            if not m:
                continue
            name, enabled = m.group(1).strip(), ("Connected" in t or "✔" in t or "✓" in t)
        else:
            m = re.match(r"^([A-Za-z0-9_.@/\-]+)(?:\s|$)", t)
            if not m or m.group(1).lower() in ("name", "status"):
                continue
            name = m.group(1)
            enabled = not re.search(r"\bdisabled\b", t)
        if len(name) > 1 and not any(i["name"] == name for i in items):
            # 코덱스 앱 플러그인이 붙여 준 MCP(설정 파일에 없는 것)는 -c로 켜거나 바꿀 수 없다.
            items.append({"name": name, "key": tool_key(name), "enabled": enabled, "plugin": "/plugins/" in t or "ChatGPT.app" in t})
    return items


class Tools:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.data: dict[str, dict] = {}
        self.scanning: set[str] = set()

    def scan(self, aid: str) -> None:
        cli = cli_name(aid)
        with self.lock:
            if aid in self.scanning or cli not in TOOL_LIST_CMDS:
                return
            self.scanning.add(aid)
        try:
            env = dict(os.environ)
            env["PATH"] = search_path(env.get("PATH", ""))
            exe = shutil.which(AGENTS[aid]["command"][0], path=env["PATH"]) or AGENTS[aid]["command"][0]
            cwd = project_path(next(iter(PROJECTS.values()))) if PROJECTS else ROOT
            items, raw, err = [], [], ""
            for sub in TOOL_LIST_CMDS[cli]:
                try:
                    r = subprocess.run(_win_wrap_cmd([exe, *sub]), cwd=str(cwd), env=env, capture_output=True,
                                       text=True, encoding="utf-8", errors="replace", timeout=90)
                    txt = ((r.stdout or "") + ("\n" + r.stderr if r.returncode else "")).strip()
                    raw.append(f"$ {cli} {' '.join(sub)}\n{txt}")
                    if r.returncode == 0:
                        items += [i for i in parse_tool_list(cli, r.stdout or "") if all(i["key"] != x["key"] for x in items)]
                    else:
                        err = txt.splitlines()[-1] if txt else f"종료 코드 {r.returncode}"
                except (OSError, subprocess.TimeoutExpired) as e:
                    err = str(e)
            with self.lock:
                self.data[aid] = {"at": time.time(), "items": items, "raw": "\n\n".join(raw)[:8000], "error": err}
                try:
                    DATA.mkdir(parents=True, exist_ok=True)
                    atomic_write(DATA / "tools.json", json.dumps(self.data, ensure_ascii=False, indent=1))
                except OSError:
                    pass
        finally:
            with self.lock:
                self.scanning.discard(aid)
        BUS.emit({"type": "control", "project": next(iter(PROJECTS), "")})

    def scan_all(self) -> None:
        for aid in AGENT_IDS:
            threading.Thread(target=self.scan, args=(aid,), daemon=True).start()

    def installed(self, aid: str) -> list[dict]:
        with self.lock:
            return [dict(i) for i in (self.data.get(aid) or {}).get("items") or []]

    def match(self, aid: str, req: str) -> str:
        """AI가 적은 도구 이름을 설치된 도구의 키로 맞춘다. 못 찾으면 정규화한 이름."""
        k = tool_key(req)
        for i in self.installed(aid):
            if k.lower() in (i["key"].lower(), i["name"].lower()) or i["key"].lower().endswith("_" + k.lower()):
                return i["key"]
        return k

    def status(self, project: str, tid: str = "") -> dict:
        out = {}
        for aid in AGENT_IDS:
            with self.lock:
                d = dict(self.data.get(aid) or {})
            cli = cli_name(aid)
            allowed = set(allowed_tools(aid, project, tid))
            items = []
            always = PREFS.get(aid).get("tools") or []
            for it in d.get("items", []):
                k = it["key"]
                if cli == "claude":
                    base = claude_base_allows(aid, k)
                    gated, ok = not base, base or k in allowed
                elif cli == "codex":
                    if it.get("plugin") and not it["enabled"]:
                        gated, ok = False, False      # 앱 플러그인이 꺼 둔 것: MAGI에서 켤 수 없다
                    else:
                        gated, ok = not it["enabled"], it["enabled"] or k in allowed    # 꺼진 MCP는 허용하면 켜서 부른다
                else:
                    gated, ok = False, it["enabled"]
                items.append({"name": it["name"], "key": k, "allowed": ok, "always": k in always, "gated": gated,
                              "enabled": it["enabled"], "plugin": bool(it.get("plugin"))})
            keys = {i["key"] for i in d.get("items", [])}
            extra = [x for x in always if x not in keys]
            out[aid] = {"cli": cli, "items": items, "extra": extra, "at": d.get("at"), "error": d.get("error", ""),
                        "raw": d.get("raw", ""), "scanning": aid in self.scanning,
                        "abilities": AGENTS[aid].get("abilities", ""), "domains": codex_domains(aid) if cli == "codex" else []}
        return out


TOOLS = Tools()


def claude_base_allows(aid: str, key: str) -> bool:
    cmd = AGENTS[aid].get("command") or []
    if "--allowedTools" not in cmd:
        return True
    allowed = cmd[cmd.index("--allowedTools") + 1].split(",")
    return any(x == f"mcp__{key}" or x.startswith(f"mcp__{key}__") for x in allowed)


def allowed_tools(aid: str, project: str, tid: str = "") -> list[str]:
    """사용자가 허용한 도구: 항상(AI 설정) + 이 대화."""
    out = list(PREFS.get(aid).get("tools") or [])
    if tid:
        t = STORE.thread(project, tid) or {}
        out += [x for x in (t.get("tools") or {}).get(aid, []) if x not in out]
    return out


def codex_domains(aid: str) -> list[str]:
    for part in AGENTS[aid].get("command") or []:
        if isinstance(part, str) and part.startswith("features.network_proxy.domains="):
            return re.findall(r'"?([A-Za-z0-9.:\-]+)"?\s*=\s*"allow"', part)
    return []


CODEX_CUA_NOTICE = "Chrome 작업은 ChatGPT 데스크톱의 Codex 대화에서 @Chrome을 선택해 이어서 진행해 주세요. MAGI의 도구 허용은 데스크톱 브라우저 연결과 Chrome 접근 권한을 제공하지 않습니다."


def is_codex_cua(aid: str, name: str) -> bool:
    return cli_name(aid) == "codex" and tool_key(name).lower() in {
        "cua_repl", "mcp__cua_repl", "mcp__cua_repl__js", "mcp__cua_repl__js_reset",
    }


def apply_tool_allow(args: list[str], aid: str, names: list[str]) -> list[str]:
    """허용한 도구를 CLI 인자에 반영한다."""
    if not names:
        return args
    cli = _exe_stem(args[0]) if args else ""
    if cli == "claude" and "--allowedTools" in args:
        i = args.index("--allowedTools") + 1
        cur = args[i].split(",")
        add = [f"mcp__{n}" for n in names if not DOMAIN_RE.match(n) and f"mcp__{n}" not in cur]
        args[i] = ",".join(cur + add)
    elif cli == "codex":
        scanned = {i["key"]: i for i in TOOLS.installed(aid)}
        mcps = [n for n in names if not DOMAIN_RE.match(n) and re.fullmatch(r"[A-Za-z0-9_\-]+", n)
                and not is_codex_cua(aid, n)
                and n in scanned and not scanned[n]["enabled"] and not scanned[n].get("plugin")]
        if mcps and len(args) > 1 and args[1] == "exec":
            # 꺼진 MCP 서버는 이번 호출에서만 켠다 (codex 설정 덮어쓰기)
            args[2:2] = [x for n in mcps for x in ("-c", f"mcp_servers.{n}.enabled=true")]
        doms = [DOMAIN_RE.match(n).group(1).lower() for n in names if DOMAIN_RE.match(n)]
        for j, part in enumerate(args):
            if part.startswith("features.network_proxy.domains=") and doms:
                body = part[len("features.network_proxy.domains="):].strip()
                have = set(re.findall(r'"?([A-Za-z0-9.:\-]+)"?\s*=\s*"allow"', body))
                more = ",".join(f'"{d}"="allow"' for d in doms if d not in have)
                if more and body.endswith("}"):
                    args[j] = "features.network_proxy.domains=" + body[:-1].rstrip() + ("," if body[1:-1].strip() else "") + more + "}"
    return args


def install_allowed(aid: str, command: str) -> list[str] | None:
    """설치 명령이 그 AI의 CLI의 허용된 하위 명령인지 확인하고 인자 목록으로 돌려준다."""
    import shlex
    try:
        parts = shlex.split(command)
    except ValueError:
        return None
    cli = cli_name(aid)
    if not parts or _exe_stem(parts[0]) != cli or any(c in command for c in (";", "&&", "||", "|", "`", "$(", ">", "<")):
        return None
    if not any(parts[1:1 + len(p)] == p for p in TOOL_INSTALL_CMDS.get(cli, [])):
        return None
    return parts


def run_install(aid: str, parts: list[str]) -> tuple[bool, str]:
    env = dict(os.environ)
    env["PATH"] = search_path(env.get("PATH", ""))
    parts = list(parts)
    parts[0] = shutil.which(parts[0], path=env["PATH"]) or parts[0]
    cwd = project_path(next(iter(PROJECTS.values()))) if PROJECTS else ROOT
    try:
        r = subprocess.run(_win_wrap_cmd(parts), cwd=str(cwd), env=env, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=300)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    out = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
    return r.returncode == 0, out[-1500:]


def capabilities_text(project: str, tid: str = "") -> str:
    """'누가 무엇을 할 수 있나' — 프롬프트에 넣는 짧은 목록."""
    lines = []
    st = TOOLS.status(project, tid)
    for aid in AGENT_IDS:
        d = st.get(aid, {})
        ok = [i["key"] for i in d.get("items", []) if i["allowed"]]
        blocked = [i["key"] for i in d.get("items", []) if not i["allowed"]]
        line = f"- {AGENTS[aid]['name']}: {d.get('abilities') or '-'}"
        if ok:
            line += f" · 도구: {', '.join(ok[:12])}"
        if blocked:
            line += f" · 막힌 도구: {', '.join(blocked[:8])}"
        if d.get("domains"):
            line += f" · 접속 가능 사이트: {', '.join(d['domains'][:8])}"
        lines.append(line)
    return "\n".join(lines)


TOOL_LINE = re.compile(r"^\s*[*_`>]*\s*도구\s*요청[*_`]*\s*[:：]\s*([^\s—–]+)\s*[—–\-]\s*(.+)$", re.MULTILINE)
HELP_LINE = re.compile(r"^\s*[*_`>]*\s*도움\s*요청[*_`]*\s*[:：]\s*([^\s—–\-:：]+)\s*[—–\-:：]\s*(.+)$", re.MULTILINE)
MAX_HELP_DEPTH = 2


def parse_tool_requests(aid: str, text: str) -> list[dict]:
    out = []
    for m in TOOL_LINE.finditer(text or ""):
        name_, rest = m.group(1).strip("`*_ "), m.group(2).strip()
        if not TOOL_NAME_RE.match(name_):
            continue
        install = ""
        mi = re.search(r"설치\s*[:：]\s*`?([^`\n]+)`?", rest)
        if mi:
            install = mi.group(1).strip()
            rest = rest[:mi.start()].rstrip(" —–-")
        out.append({"kind": "tool", "tool": name_, "detail": rest[:300], "install": install,
                    "install_ok": bool(install and install_allowed(aid, install)), "executor": aid, "order": [aid]})
    return out


def parse_help_requests(aid: str, text: str) -> list[dict]:
    names = {AGENTS[x]["name"]: x for x in AGENTS}
    names.update({x: x for x in AGENTS})
    names.update({al.lower(): x for x in AGENTS for al in AGENTS[x].get("aliases", [])})
    out = []
    for m in HELP_LINE.finditer(text or ""):
        who = names.get(m.group(1)) or names.get(m.group(1).lower())
        if who and who != aid:
            out.append({"from": aid, "to": who, "task": m.group(2).strip()[:600]})
    return out
NO_RETRY_PREFIX = "진전 없음"
PRESET_OFF: dict[str, bool] = {}


def progress_signature(project: str) -> str:
    """작업자 진행 감시용: 미커밋 파일 목록과 그 수정 시각. 바뀌면 일하고 있는 것으로 본다."""
    cwd = project_path(PROJECTS[project])
    if PROJECTS[project].get("vcs", "git") != "git":
        return ""
    code, out = git(project, "status", "--porcelain", timeout=30)
    if code != 0:
        return ""
    parts = []
    for ln in out.splitlines()[:300]:
        path = ln[3:].strip().strip('"')
        try:
            parts.append(f"{ln[:2]}{path}:{(cwd / path).stat().st_mtime_ns}")
        except OSError:
            parts.append(ln)
    return hashlib.sha1("\n".join(parts).encode("utf-8")).hexdigest()


def charter_mtime() -> float:
    try:
        return (ROOT / "CHARTER.md").stat().st_mtime
    except OSError:
        return 0.0


def project_head(project: str) -> str:
    if PROJECTS[project].get("vcs") != "git":
        return ""
    code, out = git(project, "rev-parse", "HEAD")
    return out.strip() if code == 0 else ""


def changed_since(project: str, head: str) -> str:
    """세션의 지난 차례 이후 커밋·미커밋으로 바뀐 파일 목록(짧게)."""
    if PROJECTS[project].get("vcs") != "git":
        return ""
    files: list[str] = []
    if head:
        code, out = git(project, "diff", "--name-status", f"{head}..HEAD")
        if code == 0:
            files += [ln for ln in out.splitlines() if ln.strip()]
    code, out = git(project, "status", "--porcelain")
    if code == 0:
        files += [f"{ln[:2].strip() or '?'}\t{ln[3:]}" for ln in out.splitlines() if ln.strip()]
    seen, uniq = set(), []
    for f in files:
        if f not in seen:
            seen.add(f); uniq.append(f)
    if len(uniq) > 40:
        uniq = uniq[:40] + [f"…외 {len(uniq) - 40}개"]
    return "\n".join(uniq)


def messages_since(project: str, tid: str, sess: dict, agent: str) -> list | None:
    """세션이 마지막으로 본 메시지 뒤에 새로 생긴 메시지. 기준 메시지가 사라졌으면 None(세션 새로 시작)."""
    msgs = STORE.all(project, tid)
    at = next((i for i, m in enumerate(msgs) if m.get("id") == sess.get("last_id")), -1)
    if at < 0:
        return None
    out = []
    for m in msgs[at + 1:]:
        if not visible(m):
            continue
        if m.get("magi") == "proposal" and m.get("targets") and agent not in m["targets"]:
            continue   # 다른 AI에게 간 제안서 지시는 이 AI에게 필요 없다.
        if m["role"] == "agent" and m.get("agent") == agent and hashlib.sha1(m["text"].encode("utf-8")).hexdigest()[:12] == sess.get("last_out"):
            continue   # 이 세션이 직접 한 대답은 이미 알고 있다.
        out.append(m)
    return out


def build_prompt(project: str, tid: str, agent: str, order: list[str], position: int, mode: str,
                 turn: int = 1, total: int = 1, cont: bool = False, approve: str = "", diff: str = "",
                 root_note: str = "", since: dict | None = None) -> str:
    proj = PROJECTS[project]
    a = AGENTS[agent]
    if since is not None:
        window = messages_since(project, tid, since, agent)
        if window is None:
            raise LookupError("세션 기준 메시지 없음")
        summary, cut = None, False
    else:
        summary, window, cut = context_of(project, tid)
    names = " → ".join(AGENTS[x]["name"] for x in order)
    rules = ", ".join(proj.get("rules", [])) or "(없음)"
    role = response_role(mode, turn, total, position, cont)
    if mode == "worker":
        situation = ("너는 지금 MAGI 제안서의 작업자다(네 안방). 다른 AI들도 각자 자기 몫을 동시에 작업하고 있다. "
                     "MAGI의 마지막 지시를 끝까지 혼자 처리하고, 맡지 않은 파일은 고치지 않는다.")
    elif mode == "single":
        situation = f"사용자가 {a['name']}에게만 말했다. 너 혼자 대답한다."
    elif mode == "parallel":
        situation = ("동시 응답 모드다. 이번 동시 응답 묶음은 모두 같은 시점의 대화 맥락을 받는다. "
                     "이번 묶음의 다른 AI 답변을 읽거나 기다리지 말고 독립적으로 답한다. "
                     f"파일 수정 담당은 {AGENTS[order[0]]['name']}다. "
                     "연속 턴에서는 첫 턴을 동시에 계획하고, 이후 수정 담당이 수정한 뒤 나머지가 동시에 검토한다. "
                     "이 모드에서는 헌장의 순차 발언 규칙 대신 이 동시 응답 규칙을 따른다.")
    else:
        situation = (f"발언 순서: {names}. 너는 {position + 1}번째다. "
                     + ("가장 먼저 말한다." if position == 0 else "앞사람의 대답을 읽고, 반복하지 말고 이어서 말한다."))
    turn_line = f"\n- 연속 턴 {turn}/{total}. {ROLE_TEXT[role]}" if (total > 1 or cont) else f"\n- {ROLE_TEXT[role]}"
    can_write = role in CAN_WRITE
    perm = ("이 프로젝트 폴더와 MAGI 폴더 안에서 파일 수정, 셸 명령, 연결된 도구(Unity MCP 등)를 승인 없이 쓸 수 있다. "
            + APPROVAL_RULE) if can_write else "이번 차례는 읽기만 한다. 파일을 수정하지 않는다."
    if mode == "worker":
        perm = ("제안서 작업이라 사용자가 모든 동작을 미리 허용했다. 파일 삭제, Unity 플레이 모드, git push, 패키지 설치, "
                "프로젝트 밖 쓰기도 승인 요청 없이 필요하면 바로 한다. 단 MAGI 허브 폴더는 고칠 수 없고, git 커밋은 MAGI가 한다.")
    elif approve:
        perm += f" 이번에 사용자가 승인한 동작: {', '.join(APPROVAL_LABEL.get(k, k) for k in approve.split(',') if k)}. 승인 요청에 적었던 범위만 진행한다."
    note = ("\n- " + a["prompt_note"]) if a.get("prompt_note") and not can_write else ""
    turns_hint = ("\n- 이 일을 '수정 → 검토 → 재수정'처럼 여러 턴에 걸쳐 진행하는 게 낫다고 판단되면, 바로 수정하지 말고 대답 마지막에 "
                  "'턴 요청: <턴 수> — <사유>' 한 줄로 사용자에게 요청한다. 턴 수는 사용자가 정한다."
                  if position == 0 and role in ("free", "plan") and mode != "worker" else "")
    prev = f"\n# 이전 대화 요약 (이 대화는 아래 요약을 이어받았다)\n{summary['text']}\n" if summary else ""
    cut_note = "\n(앞부분 대화는 길이 제한으로 생략됐다.)\n" if cut else ""
    diff_part = f"\n# 직전 수정 내역 (git diff)\n```diff\n{diff}\n```\n" if diff and role in ("check", "confirm") else ""
    record = record_rule(project, tid, agent) if can_write else ""
    root_instruction = f"\n# 사용자 지시\n{root_note}\n" if root_note else ""
    caps = capabilities_text(project, tid)
    caps_part = f"\n# 함께 일하는 AI들이 할 수 있는 것 (못 하는 일은 `도움 요청`, 막힌 도구는 `도구 요청`)\n{caps}\n"
    if since is not None:
        if hashlib.sha1(caps.encode("utf-8")).hexdigest()[:12] == since.get("caps"):
            caps_part = ""      # 세션이 이미 아는 목록이면 다시 보내지 않는다
        changed = changed_since(project, since.get("head", ""))
        changed_part = f"\n# 지난 차례 이후 바뀐 파일 (필요한 것만 다시 읽는다)\n{changed}\n" if changed else ""
        return f"""[MAGI · 이어지는 차례] 이 세션은 앞 차례에서 이어진다. MAGI 규칙과 앞 대화는 이미 알고 있으니 다시 읽지 않는다.
# 지금 상황
- 너는 {a['name']}이다. 프로젝트: {project} (작업 폴더: {project_path(proj)})
- 권한: {perm}{note}
- {situation}{turn_line}{turns_hint}{record}
{root_instruction}{caps_part}{diff_part}{changed_part}
# 지난 차례 이후 새 대화 (오래된 순)
{format_lines(window, CONFIG.get("context_chars_per_message", 4000)) if window else "(새 메시지 없음)"}
---
위 대화에 {a['name']}로서 대답하라. 이름표 없이 본문만 쓴다."""
    shared = shared_context(project) + caps_part
    return f"""{read_charter()}

---
# 지금 상황
- 너는 {a['name']}이다. 대화 상대: 사용자, {', '.join(AGENTS[x]['name'] for x in AGENT_IDS if x != agent)}.
- 프로젝트: {project} (작업 폴더: {project_path(proj)}). 셸 명령과 파일 경로는 이 절대 경로를 기준으로 쓴다. 이 프로젝트의 규칙 문서: {rules}
- 사용량 절약: 위 규칙 문서·최근 기록·일정은 이 프롬프트에 이미 요약돼 있다. 규칙 문서와 일일 기록을 통째로 읽지 말고, 필요한 부분만 Grep으로 찾아 읽는다. 할 말이 없으면 도구를 쓰지 않고 바로 답한다.
- MAGI 허브 자체의 코드와 문서: {ROOT}
- 권한: {perm}{note}
- {situation}{turn_line}{turns_hint}{record}
{root_instruction}{shared}{prev}{diff_part}
# 대화 기록 (오래된 순){cut_note}
{format_lines(window, CONFIG.get("context_chars_per_message", 4000))}
---
위 대화에 {a['name']}로서 대답하라. 이름표 없이 본문만 쓴다."""


SUMMARY_FORMAT = """## 결정된 것
## 진행 중이거나 남은 질문
## 맡은 일 (있으면: 누가 / 무엇을)
## 참고 (언급된 파일·문서·링크)"""


def build_summary_prompt(project: str, tid: str, agent: str) -> str:
    msgs = STORE.all(project, tid)
    summary = next((m for m in msgs if m["role"] == "summary"), None)
    talk = [m for m in msgs if visible(m)]
    budget = CONFIG.get("summary_source_chars", 120000)
    picked, used = [], 0
    for m in reversed(talk):                     # 최근 것부터 예산 안에서
        used += len(m["text"]) + 20
        if used > budget:
            break
        picked.append(m)
    picked.reverse()
    cut = len(picked) < len(talk)
    prev = f"\n# 이 대화가 이어받은 이전 요약\n{summary['text']}\n" if summary else ""
    return f"""너는 {AGENTS[agent]['name']}이다. 사용자과 세 AI(클로드, 코덱스, 제미나이)가 프로젝트 {project}에 대해 나눈 대화를 요약한다.
이 요약은 새 대화의 첫 맥락이 된다. 새 대화에서는 이 요약만 보고 이어가므로, 결정과 근거, 남은 질문을 빠짐없이 담는다.

규칙
- 한국어, 핵심만. 2000자 이내.
- 누가 무엇을 제안했고 무엇이 결정됐는지 구분한다. 결정되지 않은 것을 결정됐다고 쓰지 않는다.
- 점수 꼬리표는 붙이지 않는다. 파일은 수정하지 않는다.
- 아래 형식을 따르고, 내용이 없는 항목은 "없음"으로 쓴다.

{SUMMARY_FORMAT}
{prev}
# 대화 기록 (오래된 순){" — 앞부분은 길이 제한으로 생략" if cut else ""}
{format_lines(picked, 0)}
---
위 대화를 형식에 맞춰 요약하라."""


# ---------------------------------------------------------------- 에이전트 실행

def search_path(base: str) -> str:
    """터미널 설정을 안 읽고 실행된 경우를 대비해, 흔한 설치 위치를 PATH 뒤에 붙인다."""
    home = Path.home()
    if IS_WIN:
        appdata = Path(os.environ.get("APPDATA", home / "AppData/Roaming"))
        local = Path(os.environ.get("LOCALAPPDATA", home / "AppData/Local"))
        extra = [
            home / ".local/bin", home / ".bun/bin",
            home / ".antigravity/bin", home / ".antigravity/antigravity/bin", home / ".gemini/bin",
            appdata / "npm", local / "Programs", local / "Microsoft/WindowsApps",
            Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "nodejs",
        ]
    else:
        extra = [home / ".local/bin", home / ".npm-global/bin", home / ".bun/bin",
                 home / ".antigravity/bin", home / ".gemini/bin",
                 Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
        extra += sorted(home.glob(".nvm/versions/node/*/bin"), reverse=True)
    path = [p for p in base.split(os.pathsep) if p]
    return os.pathsep.join(path + [str(p) for p in extra if p.is_dir() and str(p) not in path])



GIT_WRITE_CMDS = {"add", "commit", "reset", "checkout", "merge", "rebase", "stash", "rm", "mv", "restore", "read-tree", "update-index"}


def git_lock_path(cwd: Path) -> Path | None:
    g = cwd / ".git"
    return g / "index.lock" if g.is_dir() else None


def clear_stale_lock(cwd: Path, min_age: float = 600) -> str:
    """오래 남은 .git/index.lock(쓰다가 멈춘 git이 남긴 찌꺼기)을 지우지 않고 이름만 바꿔 치운다.
    아무 프로그램도 그 파일을 열고 있지 않고, min_age초 넘게 그대로일 때만."""
    lock = git_lock_path(cwd)
    if not lock or not lock.exists():
        return ""
    try:
        age = time.time() - lock.stat().st_mtime
    except OSError:
        return ""
    if age < min_age:
        return ""
    lsof = shutil.which("lsof")
    if lsof:
        try:
            r = subprocess.run([lsof, "-t", str(lock)], capture_output=True, text=True, timeout=15)
            if r.stdout.strip():
                return ""          # 누가 쓰고 있다
        except (OSError, subprocess.TimeoutExpired):
            return ""
    dest = lock.with_name(f"index.lock.stale-{time.strftime('%m%d-%H%M', time.localtime(lock.stat().st_mtime))}")
    try:
        lock.rename(dest)
    except OSError as e:
        return f"잠금 파일 정리 실패: {e}"
    note = f"{int(age // 60)}분 동안 남아 있던 git 잠금 파일을 {dest.name}(으)로 옮겨 두었습니다."
    print(f"[git] {cwd}: {note}")
    return note


def git_raw(cwd: Path, *args: str, env: dict | None = None, timeout: int = 120) -> tuple[int, str, str]:
    # 읽기용 명령(status 등)이 index.lock을 잡지 않게 한다. 구글 드라이브 위 큰 저장소에서
    # status가 오래 걸리다 시간 초과로 끊기면 쓰다 만 잠금 파일이 남아 이후 커밋이 모두 막혔다.
    env = dict(env or os.environ)
    env.setdefault("GIT_OPTIONAL_LOCKS", "0")
    sub = next((a for a in args if not a.startswith("-") and "=" not in a), "")
    writes = sub in GIT_WRITE_CMDS
    if writes:
        timeout = max(timeout, 900)        # add -A·commit은 Unity 저장소에서 오래 걸릴 수 있다
        clear_stale_lock(cwd)
    lock = git_lock_path(cwd) if writes else None
    had_lock = bool(lock and lock.exists())
    try:
        r = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, timeout=timeout, env=env)
        return (r.returncode,
                r.stdout.decode("utf-8", errors="replace"),
                r.stderr.decode("utf-8", errors="replace"))
    except subprocess.TimeoutExpired as e:
        # 우리가 끊은 git이 남긴 잠금은 우리가 치운다.
        if lock and not had_lock and lock.exists():
            try:
                lock.rename(lock.with_name(f"index.lock.stale-{time.strftime('%m%d-%H%M')}"))
            except OSError:
                pass
        return 1, "", str(e)
    except OSError as e:
        return 1, "", str(e)


def git(project: str, *args: str, timeout: int = 120) -> tuple[int, str]:
    code, out, err = git_raw(project_path(PROJECTS[project]), *args, timeout=timeout)
    return code, (out + err).rstrip()


def atomic_write(target: Path, text: str) -> None:
    """임시 파일에 쓴 뒤 바꿔 끼운다. 쓰는 도중 끊겨도 원본이 반쯤 잘리지 않는다."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, target)


AUTOSAVE_REF = "refs/heads/magi-autosave"
AUTOSAVE_LOCK = threading.Lock()


def magi_autosave(label: str) -> str:
    """MAGI 허브 폴더의 지금 상태를 magi-autosave 브랜치에 커밋해 둔다. main과 작업 트리는 건드리지 않는다.

    MAGI 코드는 사용자가 확인하고 직접 커밋하는 구조라, AI가 허브를 고치다 망가뜨리면 되돌릴 지점이 없었다
    (2026-11-18 제안서 엔진 유실). 라운드가 끝날 때마다 바뀐 게 있으면 여기에 한 줄씩 쌓는다.
    되돌리기: git log magi-autosave → git checkout <커밋> -- <파일>"""
    if MOCK or not (ROOT / ".git").exists():
        return ""
    with AUTOSAVE_LOCK:
        idx = DATA / "autosave.index"
        env = dict(os.environ, GIT_INDEX_FILE=str(idx))
        def run(*args: str) -> tuple[int, str]:
            try:
                r = subprocess.run(["git", *args], cwd=str(ROOT), env=env, text=True, capture_output=True, timeout=60)
                return r.returncode, r.stdout.strip()
            except (OSError, subprocess.TimeoutExpired):
                return 1, ""
        try:
            if run("read-tree", "HEAD")[0] != 0 or run("add", "-A")[0] != 0:
                return ""
            code, tree = run("write-tree")
            if code != 0:
                return ""
            code, parent = run("rev-parse", "--verify", "-q", AUTOSAVE_REF)
            if code != 0:
                parent = run("rev-parse", "HEAD")[1]
            if run("rev-parse", f"{parent}^{{tree}}")[1] == tree:
                return ""
            code, sha = run("commit-tree", tree, "-p", parent, "-m", f"autosave: {label}"[:200])
            if code != 0 or run("update-ref", AUTOSAVE_REF, sha)[0] != 0:
                return ""
            return sha[:7]
        finally:
            idx.unlink(missing_ok=True)


SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
LEGACY_CP_RE = re.compile(r"커밋\s+([0-9a-f]{7,40})\b")
DIFF_LIMIT = 200_000
CP_CACHE_LOCK = threading.Lock()
CP_FILES_CACHE: dict[str, list[dict]] = {}
MAGI_COMMIT_LOCK = threading.Lock()


def _parse_numstat_z(raw: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    toks = raw.split("\0")
    i = 0
    while i < len(toks):
        tok = toks[i]
        if not tok:
            i += 1
            continue
        parts = tok.split("\t", 2)
        if len(parts) < 3:
            i += 1
            continue
        a_s, d_s, path = parts
        if path == "" and i + 2 < len(toks):   # rename/copy: <add>\t<del>\t\0<old>\0<new>\0
            path = toks[i + 2]
            i += 3
        else:
            i += 1
        binary = a_s == "-" or d_s == "-"
        out[path] = {
            "binary": binary,
            "add": 0 if binary or not a_s.isdigit() else int(a_s),
            "del": 0 if binary or not d_s.isdigit() else int(d_s),
        }
    return out


def _probe_untracked(path: Path) -> dict:
    try:
        if not path.is_file():
            return {"binary": False, "add": 0, "del": 0}
        with open(path, "rb") as f:
            head = f.read(8192)
            if b"\x00" in head:
                return {"binary": True, "add": 0, "del": 0}
            size = path.stat().st_size
            data = head + (f.read() if size <= 512_000 else b"")
        lines = (data.count(b"\n") + (0 if not data or data.endswith(b"\n") else 1)) if size <= 512_000 else 0
        return {"binary": False, "add": lines, "del": 0}
    except OSError:
        return {"binary": False, "add": 0, "del": 0}


def commit_files(cwd: Path, sha: str) -> list[dict]:
    """특정 커밋이 바꾼 파일 목록(M/A/D/R, 줄 증감, 바이너리 여부)."""
    code, ns_out, _ = git_raw(cwd, "diff-tree", "--root", "--no-commit-id", "-r", "--name-status", "-M", "-z", sha)
    if code != 0 or not ns_out:
        return []
    _, num_out, _ = git_raw(cwd, "diff-tree", "--root", "--no-commit-id", "-r", "--numstat", "-M", "-z", sha)
    nums = _parse_numstat_z(num_out)
    toks = ns_out.split("\0")
    files: list[dict] = []
    i = 0
    while i < len(toks):
        st = toks[i]
        if not st:
            i += 1
            continue
        st0 = st[0]
        if st0 in ("R", "C") and i + 2 < len(toks):
            old_p, path = toks[i + 1], toks[i + 2]
            i += 3
        elif i + 1 < len(toks):
            old_p, path = "", toks[i + 1]
            i += 2
        else:
            break
        item = {"status": st0 if st0 in ("A", "M", "D", "R") else "M", "path": path,
                **nums.get(path, {"binary": False, "add": 0, "del": 0})}
        if old_p:
            item["old_path"] = old_p
        files.append(item)
    return files


def repo_dirty_files(cwd: Path) -> list[dict]:
    """작업 폴더의 아직 커밋되지 않은 파일 목록."""
    code, st_out, _ = git_raw(cwd, "status", "--porcelain=v1", "-z")
    if code != 0 or not st_out:
        return []
    hc, num_out, _ = git_raw(cwd, "diff", "HEAD", "-M", "--numstat", "-z")
    if hc != 0:
        _, num_out, _ = git_raw(cwd, "diff", "--numstat", "-z")
    nums = _parse_numstat_z(num_out)
    toks = st_out.split("\0")
    files: list[dict] = []
    i = 0
    while i < len(toks):
        tok = toks[i]
        if len(tok) < 4:
            i += 1
            continue
        xy, path = tok[:2], tok[3:]
        old_p = ""
        if xy[0] in ("R", "C") and i + 1 < len(toks):
            old_p = toks[i + 1]
            i += 2
        else:
            i += 1
        untracked = xy == "??"
        st = "A" if (untracked or "A" in xy) else ("D" if "D" in xy else ("R" if "R" in xy else "M"))
        stat = nums.get(path)
        if stat is None:
            stat = _probe_untracked(cwd / path) if untracked else {"binary": False, "add": 0, "del": 0}
        item = {"status": st, "path": path, "untracked": untracked, **stat}
        if old_p:
            item["old_path"] = old_p
        files.append(item)
    return files


def repo_ahead_info(cwd: Path) -> dict:
    """원격 대비 앞선 커밋 수 및 브랜치 정보."""
    rc, b_out, _ = git_raw(cwd, "rev-parse", "--abbrev-ref", "HEAD")
    branch = b_out.strip() if rc == 0 else ""
    rc, u_out, _ = git_raw(cwd, "rev-parse", "--abbrev-ref", "@{u}")
    upstream = u_out.strip() if rc == 0 else ""
    if not upstream and branch:
        rc_o, _, _ = git_raw(cwd, "rev-parse", "--verify", f"origin/{branch}")
        if rc_o == 0:
            upstream = f"origin/{branch}"
    count = 0
    if upstream:
        rc, count_out, _ = git_raw(cwd, "rev-list", "--count", f"{upstream}..HEAD")
        if rc == 0 and count_out.strip().isdigit():
            count = int(count_out.strip())
    return {"branch": branch, "upstream": upstream, "ahead": count}


def git_checkpoint(project: str, message: str) -> dict | None:
    """프로젝트에 바뀐 파일이 있으면 커밋하고 구조화된 정보를 돌려준다. git을 안 쓰는 프로젝트면 None."""
    if MOCK or PROJECTS[project].get("vcs", "git") != "git" or not PROJECTS[project].get("auto_commit", True):
        return None
    cwd = project_path(PROJECTS[project])
    code, out = git(project, "status", "--porcelain")
    if code != 0:
        return {"error": f"실패: git 상태 확인 실패 — {out[-200:]}"}
    if not out.strip():
        return {}
    code, out = git(project, "add", "-A")
    if code == 0:
        code, out = git(project, "commit", "-q", "-m", worklog_message(project, message))
    if code != 0:
        return {"error": f"실패: git 커밋 실패 — {out[-300:]}"}
    _, full_sha = git(project, "rev-parse", "HEAD")
    full_sha = full_sha.strip()
    short_sha = full_sha[:7]
    files = commit_files(cwd, full_sha)
    with CP_CACHE_LOCK:
        CP_FILES_CACHE[f"{project}:{full_sha}"] = files
    names = [f["path"] for f in files]
    shown = ", ".join(names[:8]) + (f" 외 {len(names) - 8}개" if len(names) > 8 else "")
    return {"sha": full_sha, "short": short_sha, "files": files,
            "text": f"커밋 {short_sha} · 파일 {len(files)}개: {shown}"}


def thread_checkpoints(project: str, tid: str) -> list[dict]:
    """이 대화 기록에 남은 체크포인트 목록 (이전 형식 시스템 메시지도 호환)."""
    cwd = project_path(PROJECTS[project])
    use_git = PROJECTS[project].get("vcs", "git") == "git"
    out: list[dict] = []
    for m in STORE.all(project, tid):
        if m.get("kind") == "checkpoint" and m.get("sha"):
            out.append({
                "id": m.get("id", ""), "sha": m["sha"], "short": m.get("short") or m["sha"][:7],
                "ts": m.get("ts", 0), "agent": m.get("agent", ""), "cp_type": m.get("cp_type", "agent"),
                "turn": m.get("turn", 0), "total": m.get("total", 0), "files": m.get("files") or [],
            })
        elif m.get("role") == "system" and not m.get("error") and m.get("kind") != "magi_touch":
            txt = m.get("text") or ""
            hit = LEGACY_CP_RE.search(txt)
            if not hit:
                continue
            raw_sha = hit.group(1)
            ckey = f"{project}:{raw_sha}"
            with CP_CACHE_LOCK:
                cached = CP_FILES_CACHE.get(ckey)
            if cached is None:
                full_sha, files = raw_sha, []
                if use_git and SHA_RE.fullmatch(raw_sha):
                    rc, rev, _ = git_raw(cwd, "rev-parse", "--verify", f"{raw_sha}^{{commit}}")
                    if rc == 0 and rev.strip():
                        full_sha = rev.strip()
                        files = commit_files(cwd, full_sha)
                cached = [{"_full": full_sha, "_files": files}]
                with CP_CACHE_LOCK:
                    CP_FILES_CACHE[ckey] = cached
            full_sha = cached[0].get("_full", raw_sha) if cached and "_full" in cached[0] else raw_sha
            files = cached[0].get("_files", []) if cached and "_files" in cached[0] else cached
            cp_type = "pre" if "시작 전" in txt else ("stop" if "멈춘 시점" in txt else "agent")
            out.append({
                "id": m.get("id", ""), "sha": full_sha, "short": raw_sha[:7],
                "ts": m.get("ts", 0), "agent": m.get("agent", ""), "cp_type": cp_type,
                "turn": m.get("turn", 0), "total": m.get("total", 0), "files": files,
            })
    return out


def _untracked_diff(cwd: Path, rel_path: str) -> tuple[str, bool, bool]:
    target = (cwd / rel_path).resolve()
    root_res = cwd.resolve()
    if not (target == root_res or str(target).startswith(str(root_res) + os.sep)) or not target.is_file():
        return "", False, False
    with open(target, "rb") as f:
        raw = f.read(DIFF_LIMIT * 4 + 8192)
    if b"\x00" in raw[:8192]:
        return "", True, False
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    header = f"--- /dev/null\n+++ b/{rel_path}\n@@ -0,0 +1,{len(lines)} @@\n"
    body = header + "\n".join("+" + l for l in lines)
    return body[:DIFF_LIMIT], False, len(body) > DIFF_LIMIT


def claude_settings_path() -> str:
    """클로드용 설정: 도구를 쓰기 전에 guard.py가 위험한 동작만 막는다."""
    DATA.mkdir(exist_ok=True)
    path = DATA / "claude-guard-settings.json"
    guard = ROOT / "server" / "guard.py"
    cfg = {"hooks": {"PreToolUse": [{"matcher": "Bash|Edit|Write|MultiEdit|NotebookEdit|mcp__.*",
                                     "hooks": [{"type": "command", "command": f'"{sys.executable}" "{guard}"'}]}]}}
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)


AGY_HOOK_MARK = "magi-guard"


def agy_hooks_ensure(project: str) -> str | None:
    """제미나이(agy)용 PreToolUse 훅: .agents/hooks.json에서 guard.py를 부른다.
    agy는 실행 위치에서 저장소 루트까지 올라가며 .agents/를 찾는데, --add-dir {magi}면 실행 위치가 MAGI가 되므로
    프로젝트와 MAGI 양쪽에 둔다. 최상위 키는 훅 이름이다. 기존 hooks.json의 다른 훅은 그대로 두고 magi-guard 항목만
    넣거나 갱신한다. JSON으로 읽을 수 없는 파일은 건드리지 않고 경고를 돌려준다."""
    guard = ROOT / "server" / "guard.py"
    entry = {"PreToolUse": [{"matcher": "*", "hooks": [
        {"type": "command", "command": f'"{sys.executable}" "{guard}" --{AGY_HOOK_MARK}', "timeout": 10}]}]}
    warns = []
    for path in (project_path(PROJECTS[project]) / ".agents" / "hooks.json", ROOT / ".agents" / "hooks.json"):
        try:
            cfg = {}
            if path.exists():
                try:
                    cfg = json.loads(path.read_text(encoding="utf-8"))
                except ValueError:
                    cfg = None
                if not isinstance(cfg, dict):
                    warns.append(f"{path}을 JSON 객체로 읽을 수 없어 MAGI 가드를 연결하지 않았습니다.")
                    continue
                if cfg.get(AGY_HOOK_MARK) == entry:
                    continue
            cfg[AGY_HOOK_MARK] = entry
            path.parent.mkdir(exist_ok=True)
            path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except OSError as e:
            warns.append(f"제미나이 가드 훅을 만들지 못했습니다 — {e}")
    return " ".join(warns) or None


APPROVAL_LABEL = {"delete": "삭제", "play": "플레이 모드", "push": "푸시", "pkg": "패키지 설치",
                  "ext_write": "외부 쓰기", "turns": "턴 추가"}
APPROVAL_WORDS = {"삭제": "delete", "플레이모드": "play", "playmode": "play", "푸시": "push", "push": "push",
                  "gitpush": "push", "패키지설치": "pkg", "설치": "pkg", "외부쓰기": "ext_write"}
APPROVAL_LINE = re.compile(r"^\s*[*_`>]*\s*승인\s*요청[*_`]*\s*[:：]\s*([^—–:\-：]+?)\s*[—–\-:：]\s*(.+)$", re.MULTILINE)
TURN_LINE = re.compile(r"^\s*[*_`>]*\s*턴\s*요청[*_`]*\s*[:：]\s*\+?\s*(\d+)\s*(?:턴)?\s*[—–\-:：]?\s*(.*)$", re.MULTILINE)


def parse_approvals(text: str) -> list[dict]:
    """한 답변 안의 승인 요청과 턴 요청을 모두 읽는다.

    이전에는 턴 요청을 먼저 찾아 위험 동작 승인 요청을 놓쳤다. 일반·계획 턴에서는
    이 결과를 라운드 끝까지 모아 통합 카드로 보여 준다.
    """
    found = []
    for m in APPROVAL_LINE.finditer(text):
        kind = APPROVAL_WORDS.get(re.sub(r"\s+", "", m.group(1)).lower())
        if kind:
            found.append({"kind": kind, "detail": m.group(2).strip().strip("*_` ")})
    for m in TURN_LINE.finditer(text):
        n = max(1, min(int(m.group(1)), CONFIG.get("max_turns", 10)))
        found.append({"kind": "turns", "n": n,
                      "detail": m.group(2).strip().strip("*_` ") or f"{n}턴으로 진행"})
    return found


def approval_decided(project: str, tid: str, mid: str) -> bool:
    return any(m.get("approval_of") == mid for m in STORE.all(project, tid))


def pending_resume_approval(project: str, tid: str) -> dict | None:
    """새로고침 후에도 유지되는 '승인 대기' 상태를 찾는다."""
    messages = STORE.all(project, tid)
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        req = m.get("approval")
        if req and req.get("resume") and not approval_decided(project, tid, m.get("id", "")):
            if any(later["role"] in ("user", "agent") for later in messages[i + 1:]):
                return None
            return {"message": m.get("id"), "executor": req.get("executor") or m.get("agent"),
                    "kinds": req.get("kinds") or [req.get("kind")], "detail": req.get("detail", "")}
    return None


def request_kinds(req: dict) -> list[str]:
    """카드의 위험 동작 키만 돌려준다. 통합 카드는 kinds가 비어 있어도 그 값을 그대로 쓴다."""
    kinds = req["kinds"] if "kinds" in req else [req.get("kind")]
    return [k for k in kinds if k in APPROVAL_LABEL and k != "turns"]


def combined_request(requests: list[dict]) -> dict:
    """한 차례의 요청을 카드 하나로 합치고 최초 수정 담당자를 보존한다."""
    first = requests[0].copy()
    first["executor"] = next((requested_executor(r["detail"], "") for r in requests
                              if requested_executor(r["detail"], "")), first.get("executor"))
    kinds, details, turns = [], [], None
    for req in requests:
        kind = req["kind"]
        if kind == "turns":
            turns = req
        elif kind not in kinds:
            kinds.append(kind)
            details.append(f"{APPROVAL_LABEL.get(kind, kind)}: {req['detail']}")
    if turns:
        first["n"], first["turn_detail"] = turns["n"], turns["detail"]
        details.append(f"턴 추가: {turns['detail']}")
        first["turns"] = turns["n"]
    first["kinds"] = kinds
    first["kind"] = "turns" if not kinds else ("batch" if len(kinds) > 1 or turns else kinds[0])
    # 턴 요청만 있으면 카드 제목이 이미 '턴 요청'이므로 접두어를 붙이지 않는다.
    first["detail"] = turns["detail"] if turns and not kinds else " / ".join(details)
    return first


def requested_executor(detail: str, fallback: str) -> str:
    """'선행: 클로드'처럼 합의한 담당자가 있으면 그 사람을 쓴다."""
    names = {data["name"]: aid for aid, data in AGENTS.items()}
    names.update({aid: aid for aid in AGENTS})
    pattern = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    m = re.search(rf"선행\s*[:：]\s*({pattern})", detail, re.IGNORECASE)
    if not m:
        return fallback
    hit = m.group(1)
    return next((aid for n, aid in names.items() if n.lower() == hit.lower()), fallback)


def last_diff(project: str, limit: int | None = None) -> str:
    limit = limit if limit is not None else CONFIG.get("diff_limit_chars", 6000)
    code, out = git(project, "show", "--stat", "--patch", "--format=%h %s", "HEAD")
    if code != 0:
        return ""
    return out if len(out) <= limit else out[:limit] + "\n…(이하 생략: 전체는 git show HEAD)"


def range_diff(project: str, base: str, limit: int | None = None) -> str:
    """base 커밋 이후 HEAD까지의 변경 (승인으로 멈췄다 이어진 수정을 한 번에 보여 준다)."""
    limit = limit if limit is not None else CONFIG.get("diff_limit_chars", 6000)
    code, out = git(project, "diff", "--stat", "--patch", base, "HEAD")
    if code != 0 or not out:
        return ""
    out = f"# {base[:7]}..HEAD (승인 전후 수정 합계)\n" + out
    return out if len(out) <= limit else out[:limit] + f"\n…(이하 생략: 전체는 git diff {base[:7]} HEAD)"


def commits_diff(project: str, commits: list[str], limit: int | None = None) -> str:
    """한 라운드가 직접 만든 체크포인트만 보여 준다.

    승인 대기 중 다른 탭이 커밋할 수 있으므로 ``base..HEAD`` 범위를 쓰지 않는다.
    """
    limit = limit if limit is not None else CONFIG.get("diff_limit_chars", 6000)
    unique = list(dict.fromkeys(sha for sha in commits if sha))
    if not unique:
        return ""
    code, out = git(project, "show", "--stat", "--patch", "--format=%h %s", *unique)
    if code != 0 or not out:
        return ""
    out = "# 이 라운드의 체크포인트 변경\n" + out
    return out if len(out) <= limit else out[:limit] + "\n…(이하 생략: 각 체크포인트는 git show <sha>)"


def magi_diff(limit: int | None = None) -> str:
    """MAGI 허브 폴더의 아직 커밋 안 된 변경. 허브 코드는 자동 커밋하지 않으므로 검토자에게 diff로만 넘긴다."""
    limit = limit if limit is not None else min(CONFIG.get("diff_limit_chars", 6000), 4000)
    def run(*args: str) -> str:
        try:
            r = subprocess.run(["git", *args], cwd=str(ROOT), text=True, capture_output=True, timeout=60)
            return r.stdout.rstrip() if r.returncode == 0 else ""
        except (OSError, subprocess.TimeoutExpired):
            return ""
    out = run("diff", "HEAD", "--stat", "--patch")
    new = run("ls-files", "--others", "--exclude-standard")
    if new:
        out += ("\n" if out else "") + "새 파일(추적 안 됨):\n" + new
    if not out:
        return ""
    out = f"# MAGI 폴더 ({ROOT}) 미커밋 변경\n" + out
    return out if len(out) <= limit else out[:limit] + "\n…(이하 생략: 전체는 MAGI 폴더에서 git diff HEAD)"


AGREE = re.compile(r"^\s*[*_]*동의\s*[,.]?\s*추가\s*없음", re.MULTILINE)


class Runner:
    """대화(스레드)마다 한 번에 한 작업(라운드 또는 요약)만 진행한다."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.rounds: dict[str, dict] = {}     # "project/thread" -> {order, current, proc, stop, kind, ...}
        # 한 프로젝트의 실제 쓰기 호출만 직렬화한다. 토론/검토 호출은 탭별로 병렬 실행된다.
        self.write_cv = threading.Condition()
        self.write_owner: dict[str, dict] = {}

    def busy(self, key: str) -> bool:
        with self.lock:
            return key in self.rounds

    def snapshot(self, key: str) -> dict | None:
        with self.lock:
            r = self.rounds.get(key)
            if r is None:
                return None
            snap = {k: r.get(k) for k in ("order", "current", "kind", "turn", "total", "started", "state", "live", "execution")}
            snap["active"] = list(r.get("active", []))
            snap["lives"] = dict(r.get("lives", {}))
        if snap.get("state") == "write_wait":
            project = key.split("/", 1)[0]
            with self.write_cv:
                owner = self.write_owner.get(project)
                snap["owner"] = dict(owner) if owner else None
        return snap

    def _claim(self, key: str, order: list[str], kind: str) -> bool:
        with self.lock:
            # 재시작 표시는 이 잠금 안에서 세운다. 그래서 표시 뒤에는 새 라운드가 끼어들 수 없다.
            if key in self.rounds or SERVER["restart"]:
                return False
            # 설정은 시작할 때 복사해 둔다. 진행 중에 모델을 바꾸거나 설정을 다시 읽어도 이 라운드는 그대로 간다.
            self.rounds[key] = {"order": order, "current": order[0] if kind == "summary" else None,
                                "proc": None, "procs": {}, "stop": False, "kind": kind, "turn": 1, "total": 1,
                                "write": False, "approve": "", "root_note": "", "started": time.time(), "state": "thinking",
                                "cfg": json.loads(json.dumps(AGENTS)),
                                "prefs": {aid: PREFS.get(aid) for aid in AGENTS}}
            return True

    def active(self) -> list[dict]:
        with self.lock:
            keys = [(k, r.get("kind")) for k, r in self.rounds.items()]
        out = []
        for k, kind in keys:
            project, tid = k.split("/", 1)
            out.append({"project": project, "thread": tid, "kind": kind,
                        "title": (STORE.thread(project, tid) or {}).get("title", tid)})
        return out

    def writing_rounds(self) -> list[dict]:
        """지금 파일 쓰기 가능 차례를 실제로 실행 중인 대화 목록."""
        with self.lock:
            items = [(k, r.get("current")) for k, r in self.rounds.items()
                     if r.get("write") and r.get("state") == "thinking"]
        out = []
        for k, aid in items:
            project, tid = k.split("/", 1)
            out.append({"project": project, "thread": tid, "agent": aid or "",
                        "title": (STORE.thread(project, tid) or {}).get("title", tid)})
        return out

    @staticmethod
    def _kill(proc: subprocess.Popen, sig: int = signal.SIGTERM) -> None:
        """AI CLI는 별도 프로세스 그룹으로 띄우므로, 그 CLI가 띄운 하위 프로세스까지 함께 끈다."""
        if IS_WIN:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
                )
            except (OSError, subprocess.SubprocessError):
                try:
                    proc.kill()
                except OSError:
                    pass
            return
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.send_signal(sig)
            except OSError:
                pass

    def _wait_clear(self, wait: float) -> bool:
        deadline = time.time() + wait
        while time.time() < deadline:
            with self.lock:
                if not self.rounds:
                    return True
            time.sleep(.2)
        return False

    def shutdown_all(self, wait: float = 30) -> bool:
        """서버 재시작·종료 전: 진행 중인 라운드를 모두 멈추고 정리(멈춤 시점 저장 포함)가 끝나기를 기다린다.
        강제 종료 뒤에도 라운드가 남아 있으면 False를 돌려준다. 그때 프로세스를 교체하면 멈춤 시점 저장이 끊긴다."""
        for item in self.active():
            key = f"{item['project']}/{item['thread']}"
            STORE.add(item["project"], item["thread"], {"role": "system", "text": "서버를 재시작하거나 종료하여 진행을 멈춥니다."})
            self.stop(key)
        if self._wait_clear(wait):
            return True
        with self.lock:
            procs = [p for r in self.rounds.values() for p in self._processes(r)]
        for proc in procs:
            self._kill(proc, FORCE_KILL)
        # CLI가 죽은 뒤 라운드 스레드가 멈춤 시점 저장(git)까지 끝내도록 한 번 더 기다린다.
        return self._wait_clear(15)

    def _acquire_write(self, key: str, project: str, tid: str, agent: str, turn: int, total: int) -> bool:
        """파일 수정 CLI 호출과 바로 뒤 체크포인트를 프로젝트별로 하나씩만 실행한다."""
        waiting = False
        with self.write_cv:
            while (owner := self.write_owner.get(project)) and owner["key"] != key:
                if self._stopped(key):
                    return False
                if not waiting:
                    waiting = True
                    with self.lock:
                        self.rounds[key]["state"] = "write_wait"
                    self._status(project, tid, state="write_wait", kind="round", order=self.rounds[key]["order"],
                                 current=agent, turn=turn, total=total, started=time.time(), owner=owner)
                    BUS.emit({"type": "threads", "project": project})
                self.write_cv.wait(timeout=.25)
            # stop()과 다른 소유자의 해제가 같은 순간에 일어나도, 멈춘 호출이
            # 잠금을 얻어 CLI를 실행해서는 안 된다.
            if self._stopped(key):
                return False
            self.write_owner[project] = {"key": key, "thread": tid, "agent": agent,
                                         "title": (STORE.thread(project, tid) or {}).get("title", tid)}
        # 대기에서 깨어난 직후 실제 실행 상태로 되돌린다.
        if waiting:
            started = time.time()
            with self.lock:
                if key in self.rounds:
                    self.rounds[key].update(state="thinking", started=started)
                    order = self.rounds[key]["order"]
                else:
                    return False
            self._status(project, tid, state="thinking", kind="round", order=order,
                         current=agent, turn=turn, total=total, started=started)
            BUS.emit({"type": "threads", "project": project})
        return True

    def _release_write(self, key: str, project: str) -> None:
        with self.write_cv:
            if (self.write_owner.get(project) or {}).get("key") == key:
                self.write_owner.pop(project, None)
                self.write_cv.notify_all()
        BUS.emit({"type": "threads", "project": project})

    def start(self, project: str, tid: str, order: list[str], mode: str, turns: int = 1,
              approve: str = "", cont: bool = False, resume: dict | None = None, root_note: str = "") -> bool:
        key = f"{project}/{tid}"
        if not self._claim(key, order, "round"):
            return False
        total = resume["total"] if resume else (turns if len(order) > 1 else 1)
        with self.lock:
            self.rounds[key].update(total=total, approve=approve, root_note=root_note,
                                    execution="parallel" if mode == "parallel" else "sequential")
        threading.Thread(target=self._run, args=(key, project, tid, order, mode, total, cont, resume),
                         daemon=True).start()
        BUS.emit({"type": "threads", "project": project})
        return True

    def start_worker(self, project: str, tid: str, agent: str, approve: str = "") -> bool:
        """제안서 작업자: 그 AI의 작업 방에서 CLI를 한 번 길게 돌린다.
        일반 대화의 쓰기 잠금·체크포인트·600초 제한을 쓰지 않고, 진행 감시(파일 변화)로만 멈춘다.
        여러 작업자가 같은 프로젝트에서 동시에 돈다(파일 소유는 제안서 항목으로 나눈다)."""
        key = f"{project}/{tid}"
        if not self._claim(key, [agent], "worker"):
            return False
        with self.lock:
            self.rounds[key].update(current=agent, write=True, approve=approve, watch=True)
        threading.Thread(target=self._work, args=(key, project, tid, agent), daemon=True).start()
        BUS.emit({"type": "threads", "project": project})
        return True

    def _work(self, key: str, project: str, tid: str, agent: str) -> None:
        self._status(project, tid, state="thinking", kind="worker", order=[agent], current=agent, turn=1, total=1,
                     started=time.time())
        reason = "done"
        try:
            def full_prompt():
                return build_prompt(project, tid, agent, [agent], 0, "worker", approve=self._approve_of(key))
            skey = self._session_key(key, agent, True)
            sess = SESSIONS.get(project, tid, skey) if skey else None
            prompt = None
            if sess:
                try:
                    prompt = build_prompt(project, tid, agent, [agent], 0, "worker", approve=self._approve_of(key), since=sess)
                except LookupError:
                    SESSIONS.drop(project, tid, skey)
                    sess = None
            if prompt is None:
                prompt = full_prompt()
            msgs_now = STORE.all(project, tid)
            sess_ctx = {"tid": tid, "skey": skey, "sess": sess, "full": full_prompt,
                        "last_id": msgs_now[-1]["id"] if msgs_now else "", "head": project_head(project)} if skey else None
            t0 = time.time()
            ok, text = self._call(key, project, agent, prompt, sess_ctx=sess_ctx)
            if self._stopped(key):
                reason = "stopped"
                self._emit_msg(project, tid, {"role": "system", "agent": agent, "error": True,
                                              "text": f"{AGENTS[agent]['name']} 작업을 멈췄습니다."})
                return
            msg = {"role": "agent" if ok else "system", "agent": agent, "text": text,
                   "seconds": round(time.time() - t0, 1), "turn": 1, "total": 1, "worker": True}
            used = self._used_model(key, agent)
            if used:
                msg["model"] = used
            usage = self._last_usage(key, agent)
            if usage:
                msg["usage"] = usage
            if ok:
                self._attach_images(key, project, tid, agent, msg)
            if not ok:
                reason = "error"
                msg["text"] = f"{AGENTS[agent]['name']} 작업 실패 — {text}"
                msg["error"] = True
                if LIMIT_RE.search(text):
                    PREFS.mark_exhausted(agent, text)
            self._emit_msg(project, tid, msg)     # 제안서 작업은 모두 허용이라 승인 카드를 띄우지 않는다
            if ok:
                self._extras(key, project, tid, agent, text)
        finally:
            with self.lock:
                helps = (self.rounds.get(key) or {}).get("helps", []) if reason != "stopped" else []
                self.rounds.pop(key, None)
            self._status(project, tid, state="idle", order=[], current=None, reason=reason)
            BUS.emit({"type": "threads", "project": project})
            self._start_helps(project, tid, helps)

    def _extras(self, key: str, project: str, tid: str, agent: str, text: str) -> None:
        """대답 속 `도구 요청`은 카드로 띄우고, `도움 요청`은 라운드가 끝난 뒤 그 AI에게 맡긴다."""
        room = bool((STORE.thread(project, tid) or {}).get("room"))
        for req in parse_tool_requests(agent, text):
            if is_codex_cua(agent, req["tool"]):
                self._emit_msg(project, tid, {"role": "system", "agent": agent, "text": CODEX_CUA_NOTICE})
                continue
            if not DOMAIN_RE.match(req["tool"]):
                req["tool"] = TOOLS.match(agent, req["tool"])
            have = any(i["key"] == req["tool"] for i in TOOLS.installed(agent)) or bool(DOMAIN_RE.match(req["tool"]))
            req["installed"] = have
            if room:
                # 제안서 작업 방: 묻지 않고 이 방에서 허용한다(설치가 필요하면 허용 범위의 설치 명령만 실행).
                note = ""
                if not have and req.get("install_ok"):
                    ok_i, out_i = run_install(agent, install_allowed(agent, req["install"]))
                    note = f" · 설치 {'완료' if ok_i else '실패: ' + out_i[-200:]}"
                    threading.Thread(target=TOOLS.scan, args=(agent,), daemon=True).start()
                with STORE.lock:
                    t = STORE.thread(project, tid)
                    if t is not None:
                        lst = t.setdefault("tools", {}).setdefault(agent, [])
                        if req["tool"] not in lst:
                            lst.append(req["tool"])
                        STORE._save_index(project)
                self._emit_msg(project, tid, {"role": "system", "agent": agent,
                                              "text": f"제안서 작업이라 도구를 바로 허용했습니다: {AGENTS[agent]['name']} · {req['tool']}{note}"})
                continue
            self._emit_msg(project, tid, {"role": "system", "agent": agent,
                                          "text": f"{AGENTS[agent]['name']}의 도구 요청: {req['tool']}", "approval": req})
        helps = parse_help_requests(agent, text)
        if helps:
            depth = next((m.get("help_depth", 0) for m in reversed(STORE.all(project, tid)) if m["role"] == "user"), 0)
            with self.lock:
                if key in self.rounds:
                    self.rounds[key].setdefault("helps", []).extend(dict(h, depth=depth + 1) for h in helps)

    def _start_helps(self, project: str, tid: str, helps: list[dict]) -> None:
        if not helps:
            return

        def go():
            for h in helps[:2]:
                if h["depth"] > MAX_HELP_DEPTH:
                    self._emit_msg(project, tid, {"role": "system", "text": "도움 요청이 이어지는 단계가 너무 깊어 멈췄습니다."})
                    return
                if PREFS.exhausted(h["to"]):
                    self._emit_msg(project, tid, {"role": "system", "text": f"{AGENTS[h['to']]['name']}가 사용 한도 소진이라 도움 요청을 전하지 못했습니다."})
                    continue
                for _ in range(600):              # 앞 도움이 끝나길 기다린다
                    if not self.busy(f"{project}/{tid}"):
                        break
                    time.sleep(0.5)
                msg = STORE.add(project, tid, {"role": "user", "magi": "help", "help_depth": h["depth"], "targets": [h["to"]],
                                               "mode": "single", "text": f"{AGENTS[h['from']]['name']}가 {AGENTS[h['to']]['name']}에게 도움을 요청했습니다: {h['task']}\n"
                                                                         f"이 일만 처리하고, 결과를 {AGENTS[h['from']]['name']}가 이어 쓸 수 있게 짧게 보고해 주세요."})
                BUS.emit({"type": "message", "project": project, "thread": tid, "message": msg})
                self.start(project, tid, [h["to"]], "single", 1)
        threading.Thread(target=go, daemon=True).start()

    def _approve_of(self, key: str) -> str:
        with self.lock:
            return (self.rounds.get(key) or {}).get("approve", "")

    def summarize(self, project: str, src: str, dst: str, agent: str, delete_src: bool = False) -> bool:
        key = f"{project}/{dst}"
        if not self._claim(key, [agent], "summary"):
            return False
        with self.lock:
            self.rounds[key]["src"] = src
        threading.Thread(target=self._summarize, args=(key, project, src, dst, agent, delete_src), daemon=True).start()
        return True

    def summarizing_from(self, project: str, src: str) -> bool:
        """이 대화를 원본으로 요약이 진행 중인지. 요약 중에는 원본을 지우지 않는다."""
        with self.lock:
            return any(k.startswith(project + "/") and r.get("kind") == "summary" and r.get("src") == src
                       for k, r in self.rounds.items())

    def stop(self, key: str) -> None:
        with self.lock:
            r = self.rounds.get(key)
            if not r:
                return
            r["stop"] = True
            procs = self._processes(r)
        for proc in procs:
            if proc.poll() is None:
                self._kill(proc)
        with self.write_cv:
            self.write_cv.notify_all()

    def stop_and_wait(self, key: str, timeout: float = 5.0) -> bool:
        """진행 중인 대화를 완전히 정리한 뒤 기록을 바꿀 때 쓴다.

        수정·삭제가 먼저 JSONL을 자르면 종료 중인 작업 스레드가 멈춤 안내를
        다시 덧붙일 수 있다. SIGTERM 뒤 잠시 기다리고, 끝까지 남아 있으면
        해당 CLI 프로세스 그룹만 강제 종료한 뒤 라운드 해제를 기다린다.
        """
        self.stop(key)
        deadline = time.monotonic() + timeout
        forced = False
        while self.busy(key) and time.monotonic() < deadline:
            if not forced and time.monotonic() >= deadline - min(1.0, timeout / 2):
                with self.lock:
                    procs = self._processes(self.rounds.get(key) or {})
                for proc in procs:
                    if proc.poll() is None:
                        self._kill(proc, FORCE_KILL)
                forced = True
            time.sleep(0.05)
        return not self.busy(key)

    def _stopped(self, key: str) -> bool:
        with self.lock:
            return self.rounds[key]["stop"]

    @staticmethod
    def _processes(r: dict) -> list:
        return list({id(p): p for p in [r.get("proc"), *r.get("procs", {}).values()] if p is not None}.values())

    @staticmethod
    def _agent_write(r: dict, agent: str) -> bool:
        return bool(r.get("agent_write", {}).get(agent, r.get("write")))

    def _status(self, project: str, tid: str, **kw) -> None:
        if kw.get("state") != "idle":
            with self.lock:
                r = self.rounds.get(f"{project}/{tid}", {})
                if r.get("execution") == "parallel":
                    kw.update(execution="parallel", active=list(r.get("active", [])))
        title = (STORE.thread(project, tid) or {}).get("title", tid)
        BUS.emit({"type": "status", "project": project, "thread": tid, "title": title, **kw})

    def _emit_msg(self, project: str, tid: str, msg: dict) -> dict:
        if "seconds" in msg and msg.get("agent"):
            with self.lock:
                r = self.rounds.get(f"{project}/{tid}", {})
                held = r.get("lives", {}).get(msg["agent"])
                if held and held.get("complete"):
                    r["lives"].pop(msg["agent"], None)
                else:
                    held = None
            if held:
                BUS.emit({"type": "live", "project": project, "thread": tid, "agent": msg["agent"],
                          "live": None, "id": held["id"]})
        msg = STORE.add(project, tid, msg)
        title = (STORE.thread(project, tid) or {}).get("title", tid)
        BUS.emit({"type": "message", "project": project, "thread": tid, "title": title, "message": msg})
        return msg

    def _emit_checkpoint(self, project: str, tid: str, round_id: str, cp: dict | None,
                         cp_type: str, agent: str = "", turn: int = 0, total: int = 0) -> str:
        """체크포인트 성공은 '수정 목록' 패널용 메타데이터로 기록하고, 실패만 오류 말풍선으로 노출한다."""
        if not cp:
            return ""
        if cp.get("error"):
            prefix = "시작 전 저장" if cp_type == "pre" else ("멈춤 시점 저장" if cp_type == "stop" else f"{AGENTS[agent]['name']} 변경 저장")
            err_msg: dict = {"role": "system", "round": round_id, "error": True, "text": f"{prefix} — {cp['error']}"}
            if agent:
                err_msg["agent"] = agent
            self._emit_msg(project, tid, err_msg)
            return ""
        sha = cp.get("sha") or ""
        if not sha:
            return ""
        text = (f"시작 전 상태를 저장했습니다 ({cp['text']})" if cp_type == "pre"
                else f"멈춘 시점의 변경을 저장했습니다 ({cp['text']})" if cp_type == "stop"
                else f"{AGENTS[agent]['name']} 변경 저장 — {cp['text']}")
        rec: dict = {"role": "system", "round": round_id, "kind": "checkpoint", "cp_type": cp_type,
                     "sha": sha, "short": cp["short"], "files": cp["files"], "text": text}
        if agent:
            rec["agent"] = agent
        if turn:
            rec["turn"], rec["total"] = turn, total
        self._emit_msg(project, tid, rec)
        BUS.emit({"type": "changes", "project": project, "thread": tid, "agent": agent, "sha": cp["short"]})
        return sha

    def _parallel_batch(self, key: str, project: str, tid: str, order: list[str],
                        steps: list, turn: int, total: int, cont: bool, diff: str,
                        first_prompt: str, first_ctx: dict | None, first_role: str) -> dict:
        """모든 프롬프트와 재시도용 맥락을 확정한 뒤 CLI를 시작한다.

        묶음의 답변은 모두 끝난 뒤 기존 라운드 처리기로 넘긴다. 그러므로 순서별
        승인 요청·체크포인트 처리를 유지하면서 서로의 이번 답변이 섞이지 않는다.
        """
        calls = {}
        writes = {}
        for n, (pos, agent) in enumerate(steps):
            if PREFS.exhausted(agent):
                continue
            role = first_role if n == 0 else response_role("parallel", turn, total, pos, cont)
            writes[agent] = role in CAN_WRITE
            if n == 0:
                ctx = dict(first_ctx) if first_ctx else None
                if ctx:
                    full = ctx["full"]()
                    ctx["full"] = lambda full=full: full
                calls[agent] = (first_prompt, ctx)
                continue
            full = build_prompt(project, tid, agent, order, pos, "parallel", turn, total, cont, diff=diff)
            skey = self._session_key(key, agent, writes[agent])
            sess = SESSIONS.get(project, tid, skey) if skey else None
            prompt = full
            if sess:
                try:
                    prompt = build_prompt(project, tid, agent, order, pos, "parallel", turn, total, cont,
                                          diff=diff, since=sess)
                except LookupError:
                    SESSIONS.drop(project, tid, skey)
                    sess = None
            msgs = STORE.all(project, tid)
            ctx = {"tid": tid, "skey": skey, "sess": sess, "full": lambda full=full: full,
                   "last_id": msgs[-1]["id"] if msgs else "", "head": project_head(project)} if skey else None
            calls[agent] = (prompt, ctx)
        with self.lock:
            self.rounds[key].update(agent_write=writes, active=list(calls))
        self._status(project, tid, state="thinking", kind="round", order=order,
                     current=steps[0][1], turn=turn, total=total, started=time.time())

        def run(agent, prompt, ctx):
            t0 = time.time()
            try:
                if self._stopped(key):
                    return False, "사용자가 진행을 멈췄습니다.", 0
                ok, text = self._call(key, project, agent, prompt, sess_ctx=ctx)
                if ok and not self._stopped(key):
                    data = {"id": uuid.uuid4().hex, "agent": agent, "text": text[-64000:],
                            "activity": "응답 완료 · 함께 표시할 답변 대기 중", "complete": True}
                    with self.lock:
                        self.rounds[key].setdefault("lives", {})[agent] = data
                    BUS.emit({"type": "live", "project": project, "thread": tid, "live": data})
                return ok, text, round(time.time() - t0, 1)
            except Exception as exc:
                return False, f"호출 오류: {exc}", round(time.time() - t0, 1)
            finally:
                with self.lock:
                    active = self.rounds[key].get("active", [])
                    self.rounds[key]["active"] = [a for a in active if a != agent]
                self._status(project, tid, state="thinking", kind="round", order=order,
                             current=None, turn=turn, total=total, started=t0)

        if not calls:
            return {}
        with ThreadPoolExecutor(max_workers=len(calls), thread_name_prefix="magi-answer") as pool:
            futures = {a: pool.submit(run, a, *args) for a, args in calls.items()}
            return {a: future.result() for a, future in futures.items()}

    def _run(self, key: str, project: str, tid: str, order: list[str], mode: str, total: int, cont: bool,
             resume: dict | None = None) -> None:
        """resume: 쓰기 차례의 승인 요청으로 멈췄던 라운드를 이어 간다.
        요청한 AI(resume["pos"])가 같은 역할로 한 번 더 하고, 멈췄던 다음 차례(resume["next"])부터 남은 차례·턴을 진행한다."""
        round_id = uuid.uuid4().hex[:8]
        last = next((m for m in reversed(STORE.all(project, tid)) if m["role"] == "user"), None)
        task = (resume or {}).get("task") or ((last["text"].strip().splitlines() or [""])[0][:60] if last else "")
        if mode != "single" and order and not cont and not resume:
            last_first = STORE.state.setdefault(project, {}).setdefault("last_first", {})
            last_first[order[0]] = time.time()
            STORE.save_state()
        diff = ""
        # 시작 전 저장은 첫 실제 쓰기 차례의 잠금 안에서만 한다. 계획/검토만 하는 탭은 병렬로 바로 시작한다.
        pre_checkpoint_done = bool(resume)
        round_commits: list[str] = list((resume or {}).get("commits", []))
        # free/plan/review은 동료 의견을 모두 받은 뒤에만 카드로 승격한다.
        # 같은 종류는 하나로 합치고, turns는 마지막 제안(검토 뒤 조정값)을 사용한다.
        start_turn = resume["turn"] if resume else 1
        paused = False
        had_error = False
        try:
            for turn in range(start_turn, total + 1):
                # 이미 검토가 끝난 이전 턴의 커밋은 다음 턴 승인 diff에 다시 넣지 않는다.
                if not (resume and turn == start_turn):
                    round_commits = []
                    # 한도가 소진된 AI는 턴이 바뀔 때 순서에서 뺀다. 수정 담당(order[0])이 빠지면
                    # 남은 첫 AI가 자연히 수정 역할을 이어받는다. 이어 진행하는 첫 턴은 위치 정보가 있어 건드리지 않는다.
                    live = PREFS.available(order)
                    if live != order:
                        if not live:
                            self._emit_msg(project, tid, {"role": "system", "round": round_id,
                                                          "text": "참여할 수 있는 AI가 모두 사용 한도를 소진해서 멈춥니다."})
                            break
                        gone = ", ".join(AGENTS[a]["name"] for a in order if a not in live)
                        order = live
                        with self.lock:
                            self.rounds[key]["order"] = order
                        self._emit_msg(project, tid, {"role": "system", "round": round_id,
                                                      "text": f"{gone}는 사용 한도 소진으로 빠지고, "
                                                              f"{' → '.join(AGENTS[a]['name'] for a in order)} 순서로 이어 갑니다."})
                deferred: list[dict] = []  # 이전 논의 턴의 요청은 다음 턴까지 끌고 가지 않는다.
                answers = []
                steps = list(enumerate(order))
                if resume and turn == start_turn:
                    steps = [(resume["pos"], order[resume["pos"]])] + steps[resume["next"]:]
                # 이 턴에서 수정 담당 자리가 비어 뒤로 넘어간 칸 수. 승계자가 멈췄다 이어 가면 그대로 되살린다.
                lead_skip = resume.get("lead_skip", 0) if resume and turn == start_turn else 0
                parallel_results = {}
                for step, (i, agent) in enumerate(steps):
                    redo = bool(resume) and turn == start_turn and step == 0
                    pos = max(0, i - lead_skip)
                    role = response_role(mode, turn, total, pos, cont)
                    handed = False   # 이 차례 수정 담당이 한도로 실패해 다음 AI에게 넘겼는가
                    if PREFS.exhausted(agent):
                        if pos == 0:
                            lead_skip = i + 1
                        self._emit_msg(project, tid, {"role": "system", "round": round_id, "agent": agent,
                                                      "text": f"{AGENTS[agent]['name']}는 사용 한도 소진으로 이번 차례를 건너뜁니다."})
                        continue
                    with self.lock:
                        r = self.rounds[key]
                        if r["stop"]:
                            break
                        r.update(current=agent, turn=turn, write=role in CAN_WRITE, started=time.time(), state="thinking")
                        approve = r["approve"]
                        root_note = r.get("root_note", "")
                        r["root_note"] = ""  # 사용자 메모는 승인 뒤 첫 실행 차례에만 전달한다.
                    self._status(project, tid, state="thinking", kind="round", order=order, current=agent,
                                 turn=turn, total=total, started=time.time())
                    def full_prompt(agent=agent, pos=pos, turn=turn, approve=approve, diff=diff, root_note=root_note):
                        return build_prompt(project, tid, agent, order, pos, mode, turn, total, cont, approve, diff, root_note)
                    skey = self._session_key(key, agent, role in CAN_WRITE)
                    sess = SESSIONS.get(project, tid, skey) if skey else None
                    prompt = None
                    if sess:
                        try:
                            prompt = build_prompt(project, tid, agent, order, pos, mode, turn, total, cont, approve, diff,
                                                  root_note, since=sess)
                        except LookupError:
                            SESSIONS.drop(project, tid, skey)
                            sess = None
                    if prompt is None:
                        prompt = full_prompt()
                    msgs_now = STORE.all(project, tid)
                    sess_ctx = {"tid": tid, "skey": skey, "sess": sess, "full": full_prompt,
                                "last_id": msgs_now[-1]["id"] if msgs_now else "", "head": project_head(project)} if skey else None
                    has_write_lock = role in CAN_WRITE and self._acquire_write(key, project, tid, agent, turn, total)
                    if role in CAN_WRITE and not has_write_lock:
                        break
                    if has_write_lock and not pre_checkpoint_done:
                        pre_checkpoint_done = True
                        cp = git_checkpoint(project, f"[MAGI] 시작 전 체크포인트: {task}")
                        self._emit_checkpoint(project, tid, round_id, cp, "pre", turn=turn, total=total)
                    magi_before = magi_diff() if has_write_lock else ""
                    t0 = time.time()
                    if mode == "parallel" and agent not in parallel_results and (role not in CAN_WRITE or (total == 1 and not cont)):
                        batch = [(max(0, j - lead_skip), a) for j, a in steps[step:]]
                        parallel_results.update(self._parallel_batch(key, project, tid, order, batch, turn, total,
                                                                    cont, diff, prompt, sess_ctx, role))
                    if agent in parallel_results:
                        ok, text, elapsed = parallel_results[agent]
                    else:
                        with self.lock:
                            self.rounds[key]["agent_write"] = {agent: role in CAN_WRITE}
                            self.rounds[key]["active"] = [agent]
                        self._status(project, tid, state="thinking", kind="round", order=order,
                                     current=agent, turn=turn, total=total, started=t0)
                        ok, text = self._call(key, project, agent, prompt, sess_ctx=sess_ctx)
                        elapsed = round(time.time() - t0, 1)
                    if self._stopped(key):
                        break
                    msg = {"role": "agent" if ok else "system", "agent": agent, "round": round_id,
                           "text": text, "seconds": elapsed, "turn": turn, "total": total}
                    used = self._used_model(key, agent)
                    if used:
                        msg["model"] = used
                    usage = self._last_usage(key, agent)
                    if usage:
                        msg["usage"] = usage
                    if ok:
                        self._attach_images(key, project, tid, agent, msg)
                    if not ok:
                        msg["text"] = f"{AGENTS[agent]['name']} 응답 실패 — {text}"
                        msg["error"] = True
                        had_error = True
                        if LIMIT_RE.search(text):
                            PREFS.mark_exhausted(agent, text)
                            msg["text"] += " (사용 한도 소진으로 보여 다음 차례부터 뺍니다. 왼쪽 아래 AI 상태에서 다시 참여시킬 수 있습니다.)"
                            nxt = [a for _, a in steps[step + 1:] if not PREFS.exhausted(a)]
                            if role in ("edit", "final") and nxt:
                                lead_skip = i + 1
                                handed = True
                                msg["text"] += f" 이번 턴 수정은 {AGENTS[nxt[0]]['name']}가 이어받습니다."
                    else:
                        requests = parse_approvals(text)
                        for req in requests:
                            req["order"], req["executor"], req["proposer"] = order, agent, agent
                            req["execution"] = "parallel" if mode == "parallel" else "sequential"
                            # 실제 수정 턴의 위험 동작만 즉시 멈춘다. free는 끝까지 의견을 듣는다.
                            rest = len(steps) - step - 1 + (total - turn) * len(order)
                            if req["kind"] != "turns" and role in ("edit", "final") and rest > 0:
                                req["resume"] = {"turn": turn, "pos": i, "next": steps[step + 1][0] if step + 1 < len(steps) else len(order),
                                                 "total": total, "mode": mode, "cont": cont, "task": task,
                                                 "commits": round_commits, "lead_skip": lead_skip}
                                immediate = [r for r in requests if r["kind"] != "turns"]
                                for item in immediate:
                                    item["order"], item["executor"], item["proposer"], item["resume"] = order, agent, agent, req["resume"]
                                msg["approval"] = combined_request(immediate)
                                paused = True
                                break
                            # 카드 표시자는 시스템, 실제 실행자는 최초 제안자다.
                            if req["kind"] == "turns":
                                old = next((x for x in deferred if x["kind"] == "turns"), None)
                                if old:
                                    req["executor"], req["proposer"] = old["executor"], old["proposer"]
                                    deferred[deferred.index(old)] = req   # 원래 자리를 지켜 수정 담당이 바뀌지 않게 한다.
                                req["executor"] = requested_executor(req["detail"], req["executor"])
                            if req["kind"] not in [x["kind"] for x in deferred]:
                                deferred.append(req)
                    # 승인 카드는 이어 진행에 필요한 커밋 목록까지 포함해 저장되어야 한다.
                    # 그렇지 않으면 멈추기 직전 수정이 다음 검토 diff에서 빠진다.
                    checkpointed = False
                    cp_pause = None
                    if paused and has_write_lock:
                        tag = f" ({turn}/{total}턴)" if total > 1 else ""
                        cp_pause = git_checkpoint(project, f"[MAGI] {AGENTS[agent]['name']}{tag}: {task}")
                        checkpointed = True
                        if cp_pause and cp_pause.get("sha"):
                            round_commits.append(cp_pause["sha"])
                        if msg.get("approval", {}).get("resume") is not None:
                            msg["approval"]["resume"]["commits"] = list(round_commits)
                    msg = self._emit_msg(project, tid, msg)
                    if ok:
                        self._extras(key, project, tid, agent, text)
                    answers.append((pos, ok, text))
                    if checkpointed:
                        self._emit_checkpoint(project, tid, round_id, cp_pause, "agent", agent=agent, turn=turn, total=total)
                        magi_after = magi_diff()
                        if magi_after and magi_after != magi_before:
                            self._emit_msg(project, tid, {"role": "system", "round": round_id, "agent": agent, "kind": "magi_touch",
                                                          "text": f"{AGENTS[agent]['name']}가 MAGI 폴더를 수정했습니다 "
                                                                  "(허브 코드는 자동 커밋하지 않습니다. 검토자에게 diff로 전달합니다)."})
                            BUS.emit({"type": "changes", "project": project, "thread": tid, "agent": agent, "magi": True})
                        with self.lock:
                            if key in self.rounds:
                                self.rounds[key]["write"] = False
                        self._release_write(key, project)
                    elif has_write_lock:
                        tag = f" ({turn}/{total}턴)" if total > 1 else ""
                        cp = git_checkpoint(project, f"[MAGI] {AGENTS[agent]['name']}{tag}: {task}")
                        sha = self._emit_checkpoint(project, tid, round_id, cp, "agent", agent=agent, turn=turn, total=total)
                        if sha:
                            round_commits.append(sha)
                        if (redo or (lead_skip and role in ("edit", "final"))) and round_commits:
                            # 이어 진행하거나 수정 담당을 이어받은 턴: 멈추기 전·앞 담당의 커밋까지 함께 검토한다.
                            # 승인 대기 중 다른 탭이 만든 커밋은 섞지 않고, 이 라운드가 만든 커밋만 쓴다.
                            diff = commits_diff(project, round_commits)
                        elif sha:
                            diff = last_diff(project)
                        elif not cp and pos == 0 and not round_commits:
                            diff = ""
                        magi_after = magi_diff()
                        # 재실행이면 멈추기 전에 고친 MAGI 변경도 검토자에게 넘긴다(재실행에서 더 바꾸지 않았어도).
                        if magi_after and (redo or magi_after != magi_before):
                            diff = (diff + "\n\n" if diff else "") + magi_after
                        if magi_after and magi_after != magi_before:
                            self._emit_msg(project, tid, {"role": "system", "round": round_id, "agent": agent, "kind": "magi_touch",
                                                          "text": f"{AGENTS[agent]['name']}가 MAGI 폴더를 수정했습니다 "
                                                                  "(허브 코드는 자동 커밋하지 않습니다. 검토자에게 diff로 전달합니다)."})
                            BUS.emit({"type": "changes", "project": project, "thread": tid, "agent": agent, "magi": True})
                        with self.lock:
                            if key in self.rounds:
                                self.rounds[key]["write"] = False
                        self._release_write(key, project)
                    if approve and role in CAN_WRITE and not handed:
                        # 한도로 실패해 수정을 넘겼다면 1회 승인도 이어받는 AI에게 넘긴다.
                        with self.lock:
                            self.rounds[key]["approve"] = ""   # 1회 승인은 첫 쓰기 차례 뒤 다음 턴으로 넘기지 않는다
                    if paused:
                        self._emit_msg(project, tid, {"role": "system", "round": round_id, "agent": agent,
                                                      "text": f"{AGENTS[agent]['name']}의 승인 요청으로 라운드를 멈췄습니다. "
                                                              "승인하거나 거절하면 남은 차례와 턴을 이어서 진행합니다."})
                        break
                if self._stopped(key) or paused:
                    break
                reviewers = [(ok, t) for i, ok, t in answers if i > 0]
                role0 = turn_role(turn, total, 0, cont)
                if turn < total and role0 in ("edit",) and reviewers and all(ok and AGREE.search(t) for ok, t in reviewers):
                    self._emit_msg(project, tid, {"role": "system", "round": round_id,
                                                  "text": f"검토자 모두 동의해서 남은 {total - turn}턴을 건너뜁니다."})
                    break
            if self._stopped(key):
                self._emit_msg(project, tid, {"role": "system", "round": round_id, "text": "사용자가 진행을 멈췄습니다."})
                # 다른 탭의 수정이 섞이지 않도록 이 스레드가 잠금을 보유했을 때만 저장한다.
                if (self.write_owner.get(project) or {}).get("key") == key:
                    cp = git_checkpoint(project, f"[MAGI] 멈춤 시점 저장: {task}")
                    self._emit_checkpoint(project, tid, round_id, cp, "stop")
            # 논의가 정상 종료된 뒤에만 요청을 한 번씩 표시한다. 카드가 마지막 AI의
            # 발언에 매달리지 않으므로, 마지막 AI가 '동의, 추가 없음'이어도 유실되지 않는다.
            if deferred and not paused and not self._stopped(key):
                self._emit_msg(project, tid, {"role": "system", "round": round_id,
                                              "text": "전원 의견을 모아 승인 요청을 정리했습니다.",
                                              "approval": combined_request(deferred)})
        finally:
            self._release_write(key, project)
            with self.lock:
                stopped = bool(self.rounds.get(key, {}).get("stop"))
                helps = (self.rounds.get(key) or {}).get("helps", []) if not stopped and not paused else []
                self.rounds.pop(key, None)
            self._start_helps(project, tid, helps)
            reason = "error" if had_error else ("approval" if paused or deferred else ("stopped" if stopped else "done"))
            self._status(project, tid, state="idle", order=[], current=None, reason=reason)
            BUS.emit({"type": "threads", "project": project})
            self._autosave_after(project, tid)

    def _autosave_after(self, project: str, tid: str) -> None:
        title = (STORE.thread(project, tid) or {}).get("title", tid)
        threading.Thread(target=magi_autosave, args=(f"{project} · {title}",), daemon=True).start()

    def _summarize(self, key: str, project: str, src: str, dst: str, agent: str, delete_src: bool = False) -> None:
        self._status(project, dst, state="thinking", kind="summary", order=[agent], current=agent)
        done = False
        try:
            t0 = time.time()
            ok, text = self._call(key, project, agent, build_summary_prompt(project, src, agent), summary=True)
            if self._stopped(key):
                self._emit_msg(project, dst, {"role": "system", "text": "요약을 멈췄습니다. 빈 대화로 시작합니다."})
                return
            if ok:
                self._emit_msg(project, dst, {"role": "summary", "agent": agent, "from": src,
                                              "text": text, "seconds": round(time.time() - t0, 1)})
                done = True
            else:
                if LIMIT_RE.search(text):
                    PREFS.mark_exhausted(agent, text)
                self._emit_msg(project, dst, {"role": "system", "agent": agent, "error": True,
                                              "text": f"{AGENTS[agent]['name']} 요약 실패 — {text}"})
        finally:
            with self.lock:
                self.rounds.pop(key, None)
            self._status(project, dst, state="idle", order=[], current=None)
            # 이전 대화 삭제는 요약이 성공했을 때만 한다. 실패·중단이면 원본을 남겨 다시 요약할 수 있게 한다.
            if done and delete_src and not self.busy(f"{project}/{src}") and STORE.delete(project, src):
                self._emit_msg(project, dst, {"role": "system", "text": "요약을 마쳐 이전 대화를 삭제했습니다. (기록은 휴지통 폴더에 남아 있습니다)"})
            BUS.emit({"type": "threads", "project": project})

    def _call(self, key: str, project: str, agent: str, prompt: str, summary: bool = False,
              sess_ctx: dict | None = None) -> tuple[bool, str]:
        PREFS.record(agent, len(prompt))
        if MOCK or AGENTS[agent].get("mock"):
            return self._mock(key, project, agent, summary)
        ok, text = self._call_once(key, project, agent, prompt, summary, sess_ctx)
        if not ok and "Error loading config" in text and not self._stopped(key):
            # 허용한 도구를 CLI 설정 덮어쓰기로 켜다가 설정을 깨뜨린 경우: 덮어쓰기 없이 다시 부른다.
            print(f"[도구] {AGENTS[agent]['name']} 설정 덮어쓰기 오류 → 도구 덮어쓰기 없이 다시 시도: {text[:200]}")
            with self.lock:
                if key in self.rounds:
                    self.rounds[key]["no_tool_overrides"] = True
            ok, text = self._call_once(key, project, agent, prompt, summary, sess_ctx)
        if not ok and LIMIT_RE.search(text) and not self._stopped(key):
            g = self._group_out(key, agent, text)
            if g:
                # Argon 같은 모델 전용 한도만 찬 것: 그 AI를 빼지 않고 대체 모델로 바로 다시 부른다.
                skey = self._session_key(key, agent, self._agent_write(self.rounds.get(key) or {}, agent))
                ctx = dict(sess_ctx, skey=skey, sess=None) if sess_ctx else None
                full = sess_ctx["full"]() if sess_ctx else prompt
                ok, text = self._call_once(key, project, agent, full, summary, ctx)
                if ok:
                    text = f"({g['label']} 한도가 차서 {g['fallback']}로 바꿔 대답했습니다)\n\n" + text
                return ok, text
        if (not ok and sess_ctx and sess_ctx.get("sess") and not LIMIT_RE.search(text)
                and not text.startswith(NO_RETRY_PREFIX) and not self._stopped(key)):
            # 이어 부르기가 실패하면(세션 만료·삭제, CLI 옵션 차이 등) 세션을 버리고 처음부터 한 번 다시 부른다.
            print(f"[세션] {AGENTS[agent]['name']} 이어 부르기 실패 → 새 세션으로 다시 시도: {text[:200]}")
            SESSIONS.drop(project, sess_ctx["tid"], sess_ctx["skey"])
            full = sess_ctx["full"]()
            PREFS.record(agent, len(full))
            ok, text = self._call_once(key, project, agent, full, summary, dict(sess_ctx, sess=None))
        return ok, text

    def _group_out(self, key: str, agent: str, reason: str) -> dict | None:
        """방금 실패한 모델이 대체 모델이 있는 묶음이면 그 묶음만 소진으로 표시한다."""
        with self.lock:
            r = self.rounds.get(key, {})
            a = (r.get("cfg") or {}).get(agent) or AGENTS[agent]
            prefs = _resolve_prefs(a, dict((r.get("prefs") or {}).get(agent) or {}), self._agent_write(r, agent), False)
        model = prefs.get("model") or ""
        for g in a.get("limit_groups") or []:
            if g.get("fallback") and any(model.startswith(m) for m in g.get("models", [])) and not model.startswith(g["fallback"]):
                until = reset_time_from_text(reason) or (time.time() + 3 * 3600)    # 모르면 3시간 뒤 다시 시도
                outs = dict(PREFS.get(agent).get("group_out") or {})
                outs[g["id"]] = until
                PREFS.set(agent, group_out=outs)
                try:
                    record_limit_hit(agent, f"{g['id']} {reason}", until)
                except Exception as e:
                    print(f"[사용량] 한도 기록 실패: {e!r}")
                return g
        return None

    def _session_key(self, key: str, agent: str, write: bool) -> str:
        """대화방 안에서 세션을 나누는 키: AI·수정/읽기·모델. 모델이 바뀌면 캐시가 깨지므로 따로 이어 간다."""
        with self.lock:
            r = self.rounds.get(key, {})
            a = (r.get("cfg") or {}).get(agent) or AGENTS[agent]
            prefs = resolve_prefs(a, dict((r.get("prefs") or {}).get(agent) or {}), write, False)
        if not session_kind(a):
            return ""
        return f"{agent}:{'w' if write else 'r'}:{prefs.get('model') or '-'}"

    def _attach_images(self, key: str, project: str, tid: str, agent: str, msg: dict) -> None:
        """AI가 그린 그림을 대화에 붙인다(대화 파일 폴더로 복사해 미리보기가 되게)."""
        with self.lock:
            imgs = list(((self.rounds.get(key) or {}).get("images") or {}).pop(agent, []) or [])
        atts = []
        for p in imgs[:6]:
            try:
                data = Path(p).read_bytes()
            except OSError:
                continue
            if len(data) <= 15 * 1024 * 1024:
                atts.append(save_upload(project, tid, Path(p).name, data))
        if atts:
            msg["attachments"] = (msg.get("attachments") or []) + atts

    def _last_usage(self, key: str, agent: str) -> dict:
        with self.lock:
            return dict((self.rounds.get(key) or {}).get("usage", {}).get(agent) or {})

    def _used_model(self, key: str, agent: str) -> str:
        with self.lock:
            return (self.rounds.get(key) or {}).get("used", {}).get(agent, "")

    def _call_once(self, key: str, project: str, agent: str, prompt: str, summary: bool = False,
                   sess_ctx: dict | None = None) -> tuple[bool, str]:
        cwd = project_path(PROJECTS[project])
        out_file = None
        args = []
        stdin_text = prompt
        with self.lock:
            r = self.rounds.get(key, {})
            write = self._agent_write(r, agent)
            approve = r.get("approve", "") if write else ""
            a = (r.get("cfg") or {}).get(agent) or AGENTS[agent]
            prefs = resolve_prefs(a, dict((r.get("prefs") or {}).get(agent) or {}), write, summary)
            if key in self.rounds:
                self.rounds[key].setdefault("used", {})[agent] = prefs.get("model") or ""
                self.rounds[key].setdefault("usage", {}).pop(agent, None)
        kind = session_kind(a) if sess_ctx and not summary else ""
        # 세션을 쓰지 않는 호출·요약도 같은 출력 형식으로 중간 응답을 표시한다.
        output_kind = kind or (_exe_stem(a["command"][0]) if _exe_stem(a["command"][0]) in SESSION_KINDS else "")
        sess = (sess_ctx or {}).get("sess") if kind else None
        preset_sid = ""
        command = a["command"] if write else a.get("read_command", a["command"])
        if _exe_stem(command[0]) == "agy":
            warn = agy_hooks_ensure(project)
            if warn:
                print(f"[경고] {warn}")
        with self.lock:
            worker = bool((self.rounds.get(key) or {}).get("watch"))
        hub_protect = worker and project_path(PROJECTS[project]).resolve() != ROOT.resolve()
        if hub_protect:
            # 제안서 작업자는 MAGI 허브 폴더를 작업 범위에 넣지 않는다(예전 사고 재발 방지).
            command = [x for i, x in enumerate(command)
                       if not (x == "{magi}" or (x == "--add-dir" and i + 1 < len(command) and command[i + 1] == "{magi}"))]
        for part in command:
            if part == "{prompt}":
                args.append(prompt)
                stdin_text = None
            elif part == "{claude_settings}":
                args.append(claude_settings_path())
            elif part == "{magi}":
                args.append(str(ROOT))
            elif part == "{out}":
                fd, out_file = tempfile.mkstemp(prefix="magi-", suffix=".txt")
                os.close(fd)
                args.append(out_file)
            else:
                args.append(part)
        extra = model_args(a, prefs)
        if extra:
            # codex exec는 마지막 '-'(표준입력 프롬프트) 앞에 옵션이 와야 한다.
            if args[-1] == "-":
                args[-1:-1] = extra
            else:
                args += extra
        if kind:
            spec = SESSION_KINDS[kind]
            add = list(spec["json"]) + ([x.replace("{sid}", sess["sid"]) for x in spec["resume"]] if sess else [])
            if not sess and spec.get("preset") and not PRESET_OFF.get(kind):
                preset_sid = str(uuid.uuid4())
                add += [x.replace("{sid}", preset_sid) for x in spec["preset"]]
            if spec["before_dash"] and args[-1] == "-":
                args[-1:-1] = add
            else:
                args += add
        elif output_kind:
            add = list(SESSION_KINDS[output_kind]["json"])
            if SESSION_KINDS[output_kind]["before_dash"] and args[-1] == "-":
                args[-1:-1] = add
            else:
                args += add
        tid = key.split("/", 1)[1]
        with self.lock:
            no_over = bool((self.rounds.get(key) or {}).get("no_tool_overrides"))
        if not no_over:
            args = apply_tool_allow(args, agent, allowed_tools(agent, project, tid))
        env = dict(os.environ)
        env.update(a.get("env", {}))
        if cli_name(agent) == "claude":
            allowed_now = allowed_tools(agent, project, tid) if not no_over else []
            if any(x.startswith("claude_ai_") for x in allowed_now) or any("mcp__claude_ai_" in p for p in args):
                env["ENABLE_CLAUDEAI_MCP_SERVERS"] = "true"
        allow = (STORE.thread(project, tid) or {}).get("allow", [])
        env["MAGI_APPROVE"] = ",".join(sorted(set([x for x in approve.split(",") if x] + list(allow))))
        env["MAGI_ROOTS"] = os.pathsep.join([str(cwd), str(ROOT)])
        if worker:
            # 제안서 작업은 사용자가 모든 위험 동작을 미리 허용했다. 단 허브 폴더는 승인과 상관없이 막는다.
            env["MAGI_APPROVE"] = ",".join(k for k in APPROVAL_LABEL if k != "turns")
            if hub_protect:
                env["MAGI_ROOTS"] = str(cwd)
                env["MAGI_DENY"] = str(ROOT)
        env["PATH"] = search_path(env.get("PATH", ""))
        exe = shutil.which(args[0], path=env["PATH"])
        if exe:
            args[0] = exe
        timeout = a.get("timeout", CONFIG.get("timeout_seconds", 600))
        try:
            # 별도 프로세스 그룹: 멈춤·재시작 때 CLI가 띄운 하위 프로세스까지 한 번에 끄고,
            # 서버만 내려가 CLI가 잠금 없이 계속 파일을 고치는 고아 상태를 막는다.
            call_t0 = time.time()
            popen_kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if IS_WIN else {"start_new_session": True}
            proc = subprocess.Popen(_win_wrap_cmd(args), cwd=str(cwd), env=env, text=True, **popen_kw,
                                    stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return False, f"'{args[0]}' 명령을 찾지 못했습니다. 설치와 PATH를 확인해 주세요."
        with self.lock:
            r = self.rounds.get(key)
            if not r or r.get("stop"):
                self._kill(proc)
                proc.communicate()
                return False, "사용자가 진행을 멈췄습니다."
            r.setdefault("procs", {})[agent] = proc
            if r.get("execution") != "parallel":
                r["proc"] = proc
        with self.lock:
            watch = bool((self.rounds.get(key) or {}).get("watch"))
        live = LiveOutput(output_kind)
        live_id = uuid.uuid4().hex
        live_lock = threading.Lock()
        live_dirty = threading.Event()
        live_done = threading.Event()

        def publish_live():
            with live_lock:
                data = {"id": live_id, "agent": agent, **live.snapshot()}
            with self.lock:
                r = self.rounds.get(key)
                if not r or r.get("stop"):
                    return
                r.setdefault("lives", {})[agent] = data
                if r.get("execution") != "parallel":
                    r["live"] = data
            BUS.emit({"type": "live", "project": project, "thread": tid, "live": data})

        def on_line(line):
            with live_lock:
                if live.feed(line):
                    live_dirty.set()

        def publish_loop():
            while not live_done.wait(0.15):
                if live_dirty.is_set():
                    live_dirty.clear()
                    publish_live()

        if output_kind == "agy":
            live.activity = "응답 생성 중 · 완료 후 본문 표시"
        publish_live()
        publisher = threading.Thread(target=publish_loop, daemon=True)
        publisher.start()
        capture = PipeCapture(proc, stdin_text, on_line)
        try:
            if not watch:
                proc.wait(timeout=timeout)
                self._kill(proc, FORCE_KILL)  # 남은 자식이 출력 파이프를 잡고 있지 않게 한다.
                stdout, stderr = capture.result()
            else:
                # 작업자는 시간으로 자르지 않는다. 프로젝트 파일이 한참 동안 전혀 바뀌지 않을 때만 멈춘다.
                stall = CONFIG.get("worker_stall_seconds", 1200)
                cap = CONFIG.get("worker_max_seconds", 7200)
                start = last = time.time()
                sig = progress_signature(project)
                while True:
                    try:
                        proc.wait(timeout=20)
                        self._kill(proc, FORCE_KILL)
                        stdout, stderr = capture.result()
                        break
                    except subprocess.TimeoutExpired:
                        pass
                    now = time.time()
                    cur = progress_signature(project)
                    if cur != sig:
                        sig, last = cur, now
                    if now - last > stall or now - start > cap:
                        self._kill(proc, FORCE_KILL)
                        proc.wait()
                        part, _ = capture.result()
                        if kind:
                            # 멈춘 세션도 이어 부를 수 있게 남긴다(미리 정한 ID 또는 출력에 찍힌 ID).
                            sid = preset_sid or parse_cli_output(kind, part or "").get("sid", "") or (sess or {}).get("sid", "")
                            if sid:
                                self._after_session_call(key, project, agent, sess_ctx, sess, {"sid": sid}, "")
                        why = f"{int(stall // 60)}분 동안 파일 변화가 없어" if now - last > stall else f"{int(cap // 60)}분 상한에 닿아"
                        return False, f"{NO_RETRY_PREFIX} — {why} 멈췄습니다. 다음 지시에서 이어서 합니다."
        except subprocess.TimeoutExpired:
            self._kill(proc, FORCE_KILL)
            proc.wait()
            capture.result()
            return False, f"{NO_RETRY_PREFIX} — {timeout}초 안에 답이 없어 중단했습니다."
        finally:
            live_done.set()
            publisher.join()
            with self.lock:
                if key in self.rounds:
                    r = self.rounds[key]
                    if r.get("procs", {}).get(agent) is proc:
                        r["procs"].pop(agent, None)
                    if r.get("proc") is proc:
                        r["proc"] = None
                    if r.get("lives", {}).get(agent, {}).get("id") == live_id:
                        r["lives"].pop(agent, None)
                    if (r.get("live") or {}).get("id") == live_id:
                        r.pop("live", None)
            BUS.emit({"type": "live", "project": project, "thread": tid, "agent": agent, "live": None, "id": live_id})
            self._kill(proc)   # CLI가 끝난 뒤 남은 하위 프로세스(MCP 서버 등) 정리
        text = stdout
        if out_file:
            try:
                text = Path(out_file).read_text(encoding="utf-8") or stdout
            finally:
                Path(out_file).unlink(missing_ok=True)
        text = (text or "").strip()
        parsed = parse_cli_output(output_kind, stdout or "") if output_kind else {}
        if output_kind and parsed and (output_kind != "codex" or not out_file or not text or text == (stdout or "").strip()):
            text = (parsed.get("text") or "").strip()
        if parsed.get("error"):
            stderr = f"{stderr or ''}\n{parsed['error']}"
        if preset_sid and proc.returncode != 0 and "session-id" in (stderr or "") and "unknown" in (stderr or "").lower():
            PRESET_OFF[kind] = True     # 이 CLI가 세션 ID 지정을 모르면 끄고 다시 부른다
            return self._call_once(key, project, agent, prompt, summary, sess_ctx)
        if proc.returncode != 0 or not text or parsed.get("error"):
            fallback = "CLI가 최종 응답을 완료하지 못했습니다." if output_kind in ("claude", "codex") else (stdout or "").strip()
            err = ((stderr or "").strip() or fallback).splitlines()[-4:]
            detail = " / ".join(err) if err else "출력 없음"
            print(f"[{a['name']} 실패] 종료 코드 {proc.returncode}\n  stderr: {(stderr or '').strip()[-800:]}\n  stdout: {(stdout or '').strip()[-800:]}")
            return False, f"종료 코드 {proc.returncode}. {detail}"
        if kind:
            self._after_session_call(key, project, agent, sess_ctx, sess, parsed, text)
        imgs = generated_images(_exe_stem(args[0]), stdout or "", text, call_t0, cwd)
        with self.lock:
            if key in self.rounds:
                self.rounds[key].setdefault("images", {})[agent] = imgs
        return True, text

    def _after_session_call(self, key: str, project: str, agent: str, sess_ctx: dict, sess: dict | None,
                            parsed: dict, text: str) -> None:
        usage = dict(parsed.get("usage") or {})
        usage["resumed"] = bool(sess)
        with self.lock:
            if key in self.rounds:
                self.rounds[key].setdefault("usage", {})[agent] = usage
        sid = parsed.get("sid") or (sess or {}).get("sid", "")
        if sid:
            SESSIONS.put(project, sess_ctx["tid"], sess_ctx["skey"], {
                "sid": sid, "last_id": sess_ctx.get("last_id", ""),
                "last_out": hashlib.sha1(text.encode("utf-8")).hexdigest()[:12] if text else "",
                "head": sess_ctx.get("head", ""), "calls": (sess or {}).get("calls", 0) + 1,
                "ctx": int(usage.get("input") or 0), "charter": charter_mtime(), "at": time.time(),
                "caps": hashlib.sha1(capabilities_text(project, sess_ctx["tid"]).encode("utf-8")).hexdigest()[:12]})
        try:
            DATA.mkdir(parents=True, exist_ok=True)
            with open(DATA / "usage.jsonl", "a", encoding="utf-8") as f:
                t = STORE.thread(project, sess_ctx["tid"]) or {}
                f.write(json.dumps({"ts": time.time(), "project": project, "thread": sess_ctx["tid"], "agent": agent,
                                    "session": sess_ctx["skey"], "model": (sess_ctx["skey"].split(":") + ["", "", ""])[2],
                                    "proposal": t.get("proposal", ""), **usage}, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _mock(self, key: str, project: str, agent: str, summary: bool) -> tuple[bool, str]:
        for _ in range(int(CONFIG.get("mock_delay", 1.5) * 10)):
            time.sleep(0.1)
            if self._stopped(key):
                return True, ""
        name = AGENTS[agent]["name"]
        if summary:
            return True, f"(모의 응답) {name}의 요약입니다.\n\n## 결정된 것\n- 모의 결정\n\n## 진행 중이거나 남은 질문\n없음\n\n## 맡은 일\n없음\n\n## 참고\n없음"
        tid = key.split("/", 1)[1]
        prev = next((m for m in reversed(STORE.all(project, tid)) if m["role"] != "system"), None)
        if prev and prev["role"] == "agent":
            return True, f"(모의 응답) {name}입니다. 앞서 {AGENTS[prev['agent']]['name']}의 의견에 이어서 덧붙입니다.\n\n---\n점수: 없음"
        return True, f"(모의 응답) {name}입니다. 사용자 질문에 먼저 답합니다.\n\n---\n점수: 없음"


RUNNER = Runner()


# ---------------------------------------------------------------- HTTP

def last_speaker(project: str, tid: str) -> str:
    """요약 담당: 참여할 수 있는 AI 중 마지막 발언자, 없으면 첫 가용 AI. 모두 소진이면 빈 문자열."""
    live = PREFS.available(list(AGENT_IDS))
    m = next((m for m in reversed(STORE.all(project, tid)) if m["role"] == "agent" and m.get("agent") in live), None)
    return m["agent"] if m else (live[0] if live else "")


class Handler(BaseHTTPRequestHandler):
    server_version = "MAGI/0.2"

    def log_message(self, fmt, *args):  # 조용히
        if CONFIG.get("verbose"):
            super().log_message(fmt, *args)

    def _json(self, code: int, obj) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def _allowed(self) -> bool:
        """같은 공유기(사설망)와 이 컴퓨터에서 오는 접속만 받는다."""
        if CONFIG.get("allow", "lan") == "any":
            return True
        try:
            ip = ipaddress.ip_address(self.client_address[0])
        except ValueError:
            return False
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        if ip.is_loopback or ip.is_link_local:
            return True
        return ip.is_private and CONFIG.get("allow", "lan") == "lan"

    def _deny(self) -> None:
        self._json(403, {"error": "로컬 네트워크에서만 접속할 수 있습니다."})

    def _ui_sid(self) -> str:
        raw = self.headers.get("Cookie") or ""
        if not raw:
            return ""
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except Exception:
            return ""
        morsel = jar.get("magi_ui_sid")
        return morsel.value if morsel else ""

    def _verify_ui_request(self) -> tuple[str, str]:
        """사용자가 연 브라우저 세션인지 확인한다. 성공하면 (sid, ''), 실패하면 ('', 오류코드)."""
        if self.headers.get("X-Magi-Ui") != "1":
            return "", "ui_only"
        sec_site = (self.headers.get("Sec-Fetch-Site") or "").lower()
        if sec_site and sec_site not in ("same-origin", "none"):
            return "", "cross_origin"
        sid = self._ui_sid()
        if not is_valid_ui_session(sid):
            return "", "session_expired"
        return sid, ""

    def _preview_path(self, project: str, raw: str) -> Path | None:
        """MAGI와 선택 프로젝트 안의 읽기 전용 미리보기 파일만 허용한다."""
        if project not in PROJECTS or not raw or "\x00" in raw:
            return None
        # file:///Users/... (로컬)와 file://host/... (NAS)를 모두 절대 경로로 정규화한다.
        raw = re.sub(r"^file://[^/]*", "", raw)
        candidate = Path(raw).expanduser()
        project_root = project_path(PROJECTS[project]).resolve()
        # NAS의 file://호스트 경로처럼 이 Mac에 없는 앞부분은 프로젝트 폴더명 뒤만 쓴다.
        marker = project_root.name + "/"
        if not candidate.exists() and marker in raw:
            candidate = project_root / raw.split(marker, 1)[1]
        for root in (project_root, ROOT.resolve()):
            path = (candidate if candidate.is_absolute() else root / candidate).resolve()
            try:
                rel = path.relative_to(root)
            except ValueError:
                continue
            # 미리보기는 로그인 없이 새 창으로 열리므로 토큰·대화 기록·숨김 파일은 내주지 않는다.
            if any(part.startswith(".") for part in rel.parts):
                continue
            if root == ROOT.resolve() and rel.parts and rel.parts[0] in ("data", "logs", "config.json"):
                continue
            if path.is_file():
                return path
        return None

    def do_GET(self):
        if not self._allowed():
            return self._deny()
        url = urlparse(self.path)
        if url.path in ("/", "/index.html"):
            body = (WEB / "index.html").read_bytes()
            sid, is_new = ensure_ui_session(self._ui_sid())
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            if is_new:
                self.send_header("Set-Cookie", f"magi_ui_sid={sid}; HttpOnly; SameSite=Strict; Path=/")
            self.end_headers()
            self.wfile.write(body)
        elif url.path == "/api/milestones":
            # 경로는 받지 않는다. 주차 이름만 받아 설정 폴더의 실제 파일 목록과 맞춰 본다.
            qs = parse_qs(url.query)
            project = qs.get("project", [""])[0]
            if project not in PROJECTS:
                return self._json(404, {"error": "unknown project"})
            weeks = milestone_weeks(project)
            if not weeks:
                return self._json(200, {"weeks": [], "configured": doc_dir(project, "milestones") is not None})
            week = qs.get("week", [weeks[-1]])[0]
            if week not in weeks:
                return self._json(400, {"error": "unknown week"})
            try:
                text = (doc_dir(project, "milestones") / f"{week}.md").read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as e:
                return self._json(500, {"error": str(e)})
            self._json(200, dict(parse_milestones(text), weeks=weeks, week=week, configured=True,
                                 path=f"{PROJECTS[project]['docs']['milestones']}/{week}.md"))
        elif url.path in ("/api/patchnotes", "/api/patchnote"):
            q = parse_qs(url.query)
            project = q.get("project", [""])[0]
            if project not in PROJECTS:
                return self._json(404, {"error": "unknown project"})
            if url.path == "/api/patchnotes":
                return self._json(200, patchnotes_summary(project))
            text = patchnote_text(project, q.get("version", [""])[0])
            return self._json(200 if text is not None else 404, {"text": text or ""})
        elif url.path in ("/api/unity", "/api/unity/result"):
            q = parse_qs(url.query)
            project = q.get("project", [""])[0]
            if project not in PROJECTS:
                return self._json(404, {"error": "unknown project"})
            if url.path == "/api/unity":
                return self._json(200, unity_status(project))
            return self._json(200, unity_result(project, q.get("id", [""])[0]))
        elif url.path == "/api/usage":
            return self._json(200, usage_summary())
        elif url.path == "/api/control":
            project = parse_qs(url.query).get("project", [""])[0]
            if project not in PROJECTS:
                return self._json(404, {"error": "unknown project"})
            return self._json(200, get_control_status(project))
        elif url.path in ("/api/proposals", "/api/proposal"):
            qs = parse_qs(url.query)
            project = qs.get("project", [""])[0]
            if project not in PROJECTS:
                return self._json(404, {"error": "unknown project"})
            if url.path == "/api/proposals":
                return self._json(200, proposals.list_all(project))
            d = proposals.detail(project, qs.get("id", [""])[0])
            return self._json(200, d) if d else self._json(404, {"error": "제안서를 찾지 못했습니다."})
        elif url.path == "/api/qa":
            qs = parse_qs(url.query)
            project = qs.get("project", [""])[0]
            if project not in PROJECTS:
                return self._json(404, {"error": "unknown project"})
            data = list_project_qa(project)
            self._json(200, data)
        elif url.path == "/api/calendar":
            qs = parse_qs(url.query)
            st = gcal.status()
            if not st.get("authorized"):
                return self._json(200, {"status": st, "events": []})
            start, end = qs.get("start", [""])[0], qs.get("end", [""])[0]
            if not (re.fullmatch(r"\d{4}-\d{2}-\d{2}", start) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", end)):
                return self._json(400, {"error": "bad range"})
            try:
                self._json(200, {"status": st, "events": gcal.list_events(start, end)})
            except Exception as e:
                self._json(502, {"status": st, "error": str(e)})
        elif url.path == "/api/state":
            qs = parse_qs(url.query)
            project = qs.get("project", [CONFIG["projects"][0]["name"]])[0]
            if project not in PROJECTS:
                return self._json(404, {"error": "unknown project"})
            tid = qs.get("thread", [""])[0]
            if not STORE.thread(project, tid):
                ts = STORE.threads(project)
                tid = ts[0]["id"] if ts else STORE.create_thread(project)["id"]
            _, _, cut = context_of(project, tid)
            try:   # 이 탭에서 다음 호출에 보낼 프롬프트 길이(첫 AI 기준 어림). HP 게이지가 탭마다 따로 보이게 한다.
                ctx_chars = len(build_prompt(project, tid, next(iter(AGENTS)), list(AGENTS), 0, "all"))
            except Exception:
                ctx_chars = 0
            self._json(200, {
                "projects": list(PROJECTS.keys()),
                "project_labels": {k: p.get("label") or k for k, p in PROJECTS.items()},   # 화면 표시용 이름. 식별자는 name 그대로.
                "project": project,
                "threads": [dict(t, busy=RUNNER.busy(f"{project}/{t['id']}"),
                                 round=RUNNER.snapshot(f"{project}/{t['id']}"),
                                 pending_approval=bool(pending_resume_approval(project, t["id"])))
                            for t in STORE.threads(project)],
                "thread": tid,
                "user_name": CONFIG.get("user_name", "사용자"),
                "agents": [{"id": aid, "name": a["name"], "color": a.get("color", "")}
                           for aid, a in AGENTS.items()],
                "messages": STORE.all(project, tid)[-300:],
                "round": RUNNER.snapshot(f"{project}/{tid}"),
                "pending_approval": pending_resume_approval(project, tid),
                "overflow": cut,
                "ctx_chars": ctx_chars,
                "context_messages": CONFIG.get("context_messages", 40),
                "default_summarizer": last_speaker(project, tid),
                "mock": MOCK,
            })
        elif url.path == "/api/agents":
            self._json(200, {"agents": PREFS.view(), "server": server_info()})
        elif url.path == "/api/changes":
            qs = parse_qs(url.query)
            project = qs.get("project", [CONFIG["projects"][0]["name"]])[0]
            if project not in PROJECTS:
                return self._json(404, {"error": "unknown project"})
            tid = qs.get("thread", [""])[0]
            cps = thread_checkpoints(project, tid) if STORE.thread(project, tid) else []
            proj_cwd = project_path(PROJECTS[project])
            same_repo = proj_cwd.resolve() == ROOT.resolve()
            proj_dirty = ([] if same_repo or PROJECTS[project].get("vcs", "git") != "git"
                          else repo_dirty_files(proj_cwd))
            self._json(200, {
                "project": project,
                "thread": tid,
                "same_repo": same_repo,
                "checkpoints": cps,
                "project_dirty": proj_dirty,
                "magi_dirty": repo_dirty_files(ROOT),
                "magi_suggest": magi_commit_suggest(project),
                "magi_ahead": repo_ahead_info(ROOT),
                "writing": RUNNER.writing_rounds(),
            })
        elif url.path == "/api/diff":
            self._get_diff(parse_qs(url.query))
        elif url.path == "/api/file":
            qs = parse_qs(url.query)
            project, tid, fid = (qs.get(k, [""])[0] for k in ("project", "thread", "id"))
            f = find_file(project, tid, fid) if project in PROJECTS else None
            if not f:
                return self._json(404, {"error": "not found"})
            meta = file_meta(f)
            data = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", meta["type"])
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", "inline; filename*=UTF-8''" + quote(meta["name"]))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)
        elif url.path == "/api/preview":
            qs = parse_qs(url.query)
            project, raw = (qs.get(k, [""])[0] for k in ("project", "path"))
            path = self._preview_path(project, raw)
            if not path:
                return self._json(404, {"error": "preview_not_found"})
            meta = file_meta(path)
            allowed = ("text/", "image/", "application/pdf", "application/json")
            if not any(meta["type"].startswith(t) for t in allowed):
                return self._json(415, {"error": "preview_unsupported"})
            data = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", meta["type"])
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", "inline; filename*=UTF-8''" + quote(path.name))
            self.send_header("X-Content-Type-Options", "nosniff")
            if meta["type"] == "text/html":
                self.send_header("Content-Security-Policy", "sandbox allow-scripts; default-src 'self' data: blob:; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'")
            self.end_headers()
            self.wfile.write(data)
        elif url.path == "/api/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            q = BUS.subscribe()
            try:
                self.wfile.write(b": hello\n\n")
                self.wfile.flush()
                while True:
                    try:
                        ev = q.get(timeout=15)
                        data = json.dumps(ev, ensure_ascii=False)
                        self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                BUS.unsubscribe(q)
        else:
            self._json(404, {"error": "not found"})

    def _get_diff(self, qs: dict) -> None:
        """체크포인트 또는 미커밋 파일 diff 조회. 경로·SHA를 검증하고 -- 뒤에 파일명을 고정한다."""
        scope = qs.get("scope", ["checkpoint"])[0]
        project = qs.get("project", [""])[0]
        tid = qs.get("thread", [""])[0]
        sha = qs.get("sha", [""])[0].strip().lower()
        path = qs.get("path", [""])[0]
        if "\x00" in path:
            return self._json(400, {"error": "bad path"})
        if scope == "checkpoint":
            if project not in PROJECTS or not STORE.thread(project, tid):
                return self._json(404, {"error": "unknown thread"})
            if not SHA_RE.fullmatch(sha):
                return self._json(400, {"error": "bad sha"})
            cps = thread_checkpoints(project, tid)
            cp = next((c for c in cps if c["sha"] == sha or c["short"] == sha or c["sha"].startswith(sha)), None)
            if not cp:
                return self._json(404, {"error": "checkpoint not in thread"})
            cwd = project_path(PROJECTS[project])
            if path:
                fmeta = next((f for f in cp["files"] if f["path"] == path), None)
                if not fmeta:
                    return self._json(404, {"error": "file not in checkpoint"})
                if fmeta.get("binary"):
                    return self._json(200, {"ok": True, "binary": True, "deleted": fmeta["status"] == "D",
                                            "status": fmeta["status"], "path": path, "sha": cp["short"],
                                            "diff": "", "truncated": False})
                ps = [fmeta["old_path"], path] if fmeta.get("old_path") else [path]
                code, out, err = git_raw(cwd, "show", "--format=", "--patch", "-M", cp["sha"], "--", *ps)
                if code != 0:
                    return self._json(500, {"error": (err or out)[-300:]})
                return self._json(200, {"ok": True, "binary": False, "deleted": fmeta["status"] == "D",
                                        "status": fmeta["status"], "path": path, "sha": cp["short"],
                                        "diff": out[:DIFF_LIMIT], "truncated": len(out) > DIFF_LIMIT})
            code, out, err = git_raw(cwd, "show", "--stat", "--patch", "-M", "--format=%h %s", cp["sha"])
            if code != 0:
                return self._json(500, {"error": (err or out)[-300:]})
            return self._json(200, {
                "ok": True, "binary": False,
                "has_binary": any(f.get("binary") for f in cp["files"]),
                "deleted": any(f.get("status") == "D" for f in cp["files"]),
                "path": "", "sha": cp["short"],
                "diff": out[:DIFF_LIMIT], "truncated": len(out) > DIFF_LIMIT,
            })
        if scope in ("project", "magi"):
            if scope == "project" and (project not in PROJECTS or PROJECTS[project].get("vcs", "git") != "git"):
                return self._json(404, {"error": "unknown project"})
            cwd = ROOT if scope == "magi" else project_path(PROJECTS[project])
            dirty = repo_dirty_files(cwd)
            if path:
                fmeta = next((f for f in dirty if f["path"] == path), None)
                if not fmeta:
                    return self._json(404, {"error": "file not modified"})
                if fmeta.get("binary"):
                    return self._json(200, {"ok": True, "binary": True, "deleted": fmeta["status"] == "D",
                                            "status": fmeta["status"], "path": path, "diff": "", "truncated": False})
                if fmeta.get("untracked"):
                    d_txt, is_bin, trunc = _untracked_diff(cwd, path)
                    return self._json(200, {"ok": True, "binary": is_bin, "deleted": False,
                                            "status": "A", "path": path, "diff": d_txt, "truncated": trunc})
                ps = [fmeta["old_path"], path] if fmeta.get("old_path") else [path]
                code, out, _ = git_raw(cwd, "diff", "HEAD", "-M", "--", *ps)
                if code != 0:
                    _, out, _ = git_raw(cwd, "diff", "--", *ps)
                return self._json(200, {"ok": True, "binary": False, "deleted": fmeta["status"] == "D",
                                        "status": fmeta["status"], "path": path,
                                        "diff": out[:DIFF_LIMIT], "truncated": len(out) > DIFF_LIMIT})
            code, out, _ = git_raw(cwd, "diff", "HEAD", "-M", "--stat", "--patch")
            if code != 0:
                _, out, _ = git_raw(cwd, "diff", "--stat", "--patch")
            ut = [f["path"] for f in dirty if f.get("untracked")]
            if ut:
                out = (out.rstrip() + "\n\n" if out.strip() else "") + "# 새 파일 (미추적)\n" + "\n".join(f"+ {p}" for p in ut)
            return self._json(200, {
                "ok": True, "binary": False,
                "has_binary": any(f.get("binary") for f in dirty),
                "deleted": any(f.get("status") == "D" for f in dirty),
                "path": "", "diff": out[:DIFF_LIMIT], "truncated": len(out) > DIFF_LIMIT,
            })
        self._json(400, {"error": "bad scope"})

    def _upload(self, url) -> None:
        qs = parse_qs(url.query)
        project, tid, name = (qs.get(k, [""])[0] for k in ("project", "thread", "name"))
        if project not in PROJECTS or not STORE.thread(project, tid):
            return self._json(404, {"error": "unknown thread"})
        n = int(self.headers.get("Content-Length") or 0)
        limit = int(CONFIG.get("max_upload_mb", 25) * 1024 * 1024)
        if n <= 0 or n > limit:
            return self._json(413, {"error": f"파일은 {CONFIG.get('max_upload_mb', 25)}MB까지 올릴 수 있습니다."})
        data = self.rfile.read(n)
        meta = save_upload(project, tid, name, data)
        meta.pop("path")
        self._json(200, meta)

    def do_POST(self):
        if not self._allowed():
            return self._deny()
        url = urlparse(self.path)
        if url.path == "/api/upload":
            return self._upload(url)
        try:
            body = self._body()
        except ValueError:
            return self._json(400, {"error": "bad json"})
        if SERVER["restart"] and url.path in ("/api/send", "/api/approve", "/api/thread/new", "/api/thread/delete", "/api/threads/reorder",
                                              "/api/message/revise", "/api/restart", "/api/magi/commit", "/api/magi/commit-token",
                                              "/api/milestones", "/api/qa", "/api/proposals", "/api/control"):
            return self._json(409, {"error": "restarting"})
        if url.path.startswith(("/api/agents/", "/api/config/", "/api/restart", "/api/magi/")):
            return self._server_post(url.path, body)
        project = body.get("project")
        if not project:
            qs = parse_qs(url.query)
            project = qs.get("project", [""])[0]
        if project not in PROJECTS:
            return self._json(404, {"error": "unknown project"})

        if url.path == "/api/milestones":
            # 마일스톤은 사용자가 연 MAGI 화면에서만 편집한다.
            _, err = self._verify_ui_request()
            if err:
                return self._json(403, {"error": err})
            code, data = update_milestone(project, body)
            return self._json(code, data)

        if url.path == "/api/usage":
            _, err = self._verify_ui_request()
            if err:
                return self._json(403, {"error": err})
            aid = str(body.get("agent") or "")
            if aid not in AGENTS:
                return self._json(400, {"error": "unknown agent"})
            if body.get("action") == "calibrate":
                try:
                    ok, msg = calibrate(aid, str(body.get("key") or ""), float(body.get("remaining")))
                except (TypeError, ValueError):
                    ok, msg = False, "숫자를 넣어 주세요."
                return self._json(200 if ok else 400, {"ok": ok, "error": msg})
            ok, msg = set_reset(aid, str(body.get("text") or ""))
            return self._json(200 if ok else 400, {"ok": ok, "error": msg})

        if url.path == "/api/unity":
            # 유니티 데이터 내려받기 등은 사용자가 연 MAGI 화면에서만 누른다.
            _, err = self._verify_ui_request()
            if err:
                return self._json(403, {"error": err})
            code, data = unity_run(project, str(body.get("action") or ""))
            return self._json(code, data)

        if url.path == "/api/control":
            # 상황실 조작(대화 멈춤, 소유권 해제, 단독 쓰기 제어권 반환)은 사용자가 연 화면에서만 한다.
            _, err = self._verify_ui_request()
            if err:
                return self._json(403, {"error": err})
            code, data = handle_control_action(project, body)
            return self._json(code, data)

        if url.path == "/api/proposals":
            # 제안서 생성·저장·PM 지정·승인·일시정지·재개·삭제는 사용자가 연 화면에서 한다.
            # AI는 안방에서 P-NNN.md를 직접 고친다(자기 항목 체크, PM 칸 기록 등).
            _, err = self._verify_ui_request()
            if err:
                return self._json(403, {"error": err})
            code, data = proposals.handle(project, body)
            return self._json(code, data)

        if url.path == "/api/qa":
            # QA는 사용자가 연 MAGI 화면에서만 등록/편집한다.
            _, err = self._verify_ui_request()
            if err:
                return self._json(403, {"error": err})
            code, data = handle_qa_action(project, body)
            return self._json(code, data)

        if url.path == "/api/calendar":
            # 일정 등록·수정·삭제는 사용자가 연 MAGI 화면에서만 한다. AI는 프롬프트의 일정 요약만 읽는다.
            _, err = self._verify_ui_request()
            if err:
                return self._json(403, {"error": err})
            action = body.get("action")
            text = lambda k: (str(body[k]) if body.get(k) is not None else None)  # noqa: E731
            meta = {"color": text("color"), "progress": body.get("progress"),
                    "done": bool(body["done"]) if body.get("done") is not None else None}
            try:
                if action == "create":
                    ev = gcal.create_event(text("title") or "", text("start") or "", text("end"), text("description") or "",
                                           repeat=text("repeat"), **meta)
                elif action == "update" and body.get("id"):
                    ev = gcal.update_event(str(body["id"]), text("title"), text("start"), text("end"), text("description"), **meta)
                elif action == "delete" and body.get("id"):
                    # series=true면 반복 일정 전체(원본 id)를, 아니면 그 회차만 지운다.
                    gcal.delete_event(str(body["series_id"] if body.get("series") and body.get("series_id") else body["id"]))
                    ev = None
                else:
                    return self._json(400, {"error": "bad action"})
            except ValueError:
                return self._json(400, {"error": "날짜 형식이 맞지 않거나 끝이 시작보다 앞섭니다."})
            except Exception as e:
                return self._json(502, {"error": str(e)})
            CAL_CACHE["at"] = 0.0  # 다음 회의 프롬프트에 바로 반영
            return self._json(200, {"ok": True, "event": ev})

        if url.path == "/api/thread/new":
            src = body.get("summarize_from")
            if src and not STORE.thread(project, src):
                return self._json(404, {"error": "unknown thread"})
            if src and RUNNER.busy(f"{project}/{src}"):
                return self._json(409, {"error": "busy"})
            agent = ""
            if src:
                agent = body.get("summarizer")
                if agent not in AGENTS:
                    agent = last_speaker(project, src)
                if not agent or PREFS.exhausted(agent):
                    # 요약할 AI가 없으면 빈 대화만 남지 않도록 만들기 전에 거절한다.
                    return self._json(409, {"error": "exhausted"})
            t = STORE.create_thread(project, body.get("title") or "", source=src)
            if src:
                src_title = STORE.thread(project, src)["title"]
                if not (body.get("title") or "").strip():
                    STORE.rename(project, t["id"], f"{src_title} (이어서)")
                RUNNER.summarize(project, src, t["id"], agent, delete_src=bool(body.get("delete_src")))
            BUS.emit({"type": "threads", "project": project})
            return self._json(200, {"ok": True, "thread": t["id"]})

        tid = body.get("thread")
        if not STORE.thread(project, tid):
            return self._json(404, {"error": "unknown thread"})
        key = f"{project}/{tid}"

        if url.path == "/api/send":
            text = (body.get("text") or "").strip()
            atts = []
            for fid in body.get("attachments") or []:
                f = find_file(project, tid, fid)
                if f:
                    atts.append(file_meta(f))
            if not text and not atts:
                return self._json(400, {"error": "empty"})
            if not text:
                text = "(첨부파일)"
            if RUNNER.busy(key):
                return self._json(409, {"error": "busy"})
            last_user = next((m for m in reversed(STORE.all(project, tid)) if m["role"] == "user"), None)
            if last_user and last_user["text"] == text and not atts and not body.get("revised") and time.time() - last_user["ts"] < 30:
                return self._json(409, {"error": "duplicate"})
            targets = body.get("targets") or []
            ordered = bool(body.get("ordered"))
            order = resolve_order(project, text, targets, ordered)
            if not order:
                return self._json(409, {"error": "exhausted"})
            mode = "single" if len(order) == 1 else "all"
            execution = body.get("execution", "sequential")
            if execution not in ("sequential", "parallel"):
                return self._json(400, {"error": "invalid execution"})
            if execution == "parallel" and len(order) > 1:
                mode = "parallel"
            # 사용자가 직접 정한 턴 수는 상한을 두지 않는다. max_turns는 AI의 턴 요청에만 적용한다.
            turns = max(1, int(body.get("turns") or 1))
            msg = {"role": "user", "text": text, "targets": order, "mode": mode, "execution": execution}
            if turns > 1 and len(order) > 1:
                msg["turns"] = turns
            if atts:
                msg["attachments"] = atts
            msg = STORE.add(project, tid, msg)
            BUS.emit({"type": "message", "project": project, "thread": tid, "message": msg})
            if not RUNNER.start(project, tid, order, mode, turns):
                # 위 검사와 시작 사이에 재시작이 시작됐거나 같은 대화가 먼저 시작됐다.
                return self._json(409, {"error": "restarting" if SERVER["restart"] else "busy"})
            self._json(200, {"ok": True, "order": order})
        elif url.path == "/api/stop":
            RUNNER.stop(key)
            self._json(200, {"ok": True})
        elif url.path == "/api/message/revise":
            # 사용자 질문만 수정·삭제할 수 있다. 실행 중이면 먼저 멈추고, 해당 질문부터
            # 뒤 기록을 revisions/에 보관한 다음 화면이 새 질문을 보낼 수 있게 한다.
            _, err = self._verify_ui_request()
            if err:
                return self._json(403, {"error": err})
            action = body.get("action")
            mid = body.get("message")
            if action not in ("edit", "delete") or not isinstance(mid, str):
                return self._json(400, {"error": "bad request"})
            if RUNNER.summarizing_from(project, tid):
                return self._json(409, {"error": "busy"})
            if RUNNER.busy(key) and not RUNNER.stop_and_wait(key):
                return self._json(409, {"error": "busy"})
            revised = STORE.revise_from_user(project, tid, mid, action)
            if not revised:
                return self._json(404, {"error": "user message not found"})
            BUS.emit({"type": "threads", "project": project})
            self._json(200, {"ok": True, "action": action, "removed": revised["removed"],
                             "message": revised["message"] if action == "edit" else None})
        elif url.path == "/api/approve":
            mid, decision = body.get("message"), body.get("decision")
            root_note = str(body.get("note") or "").strip()[:1000]
            target = next((m for m in STORE.all(project, tid) if m.get("id") == mid), None)
            if not target or not target.get("approval") or decision not in ("once", "thread", "deny", "always", "install"):
                return self._json(400, {"error": "bad request"})
            if approval_decided(project, tid, mid):
                return self._json(409, {"error": "decided"})
            if target["approval"].get("kind") == "tool":
                return self._json(*decide_tool(project, tid, target, decision))
            busy = RUNNER.busy(key)
            if decision != "deny" and busy:
                return self._json(409, {"error": "busy", "thread": tid})
            req = target["approval"]
            # 통합 카드는 시스템이 표시한다. 실행 담당은 카드 표시자가 아니라
            # 최초 제안자/합의된 executor로 보존한다.
            agent = req.get("executor") or target.get("agent")
            if agent not in AGENTS:
                return self._json(400, {"error": "missing executor"})
            kinds = request_kinds(req)
            label = ", ".join(APPROVAL_LABEL.get(kind, kind) for kind in kinds)
            resume = req.get("resume")
            turns = req.get("turns") or (req.get("n") if req.get("kind") == "turns" else None)
            pool = req.get("order") or [agent]
            if resume:
                # 멈춘 뒤 사용자가 새로 말했거나 다른 AI가 대답했다면, 멈춘 라운드는 이미 지나간 것이다.
                later = STORE.all(project, tid)
                later = later[next(i for i, m in enumerate(later) if m.get("id") == mid) + 1:]
                if any(m["role"] in ("user", "agent") for m in later):
                    resume = None
            if decision != "deny":
                # 남은 일정에 참여할 수 있는 AI가 있는지만 본다. 멈춘 수정 담당이 소진이면
                # 이어 진행하는 라운드 안에서 다음 AI가 그 자리를 이어받는다(_run의 lead_skip).
                if resume:
                    p, n = resume["pos"], resume["next"]
                    cand = pool if resume["turn"] < resume["total"] else pool[p:p + 1] + pool[n:]
                elif turns:
                    cand = pool
                else:
                    cand = [agent] + [x for x in pool if x != agent]
                live = PREFS.available(cand)
                if not live:
                    return self._json(409, {"error": "exhausted"})
                if not resume and not turns:
                    agent = live[0]   # 요청한 AI가 소진이면 같은 대화의 남은 AI가 승인 범위를 실행한다.
            if turns:
                if not kinds:
                    decision = "once" if decision == "thread" else decision
                turn_detail = req.get("turn_detail") or req["detail"]
                if decision == "deny":
                    text = f"턴 추가 거절: {turn_detail}."
                    if kinds:
                        text += f" 거절: {label}."
                    text += " 지금까지 논의한 범위에서 마무리해."
                else:
                    text = f"턴 추가 승인: +{turns}턴 — {turn_detail}."
                    if kinds:
                        scope = "이 대화 동안 일괄 허용" if decision == "thread" else "이번 1회 허용"
                        text += f" 승인({scope}): {label}."
                        if decision == "thread":
                            for kind in kinds:
                                STORE.allow(project, tid, kind)
                    text += " 이어서 진행해."
            elif decision == "deny":
                text = f"거절: {label} — {req['detail']}. 그 동작은 하지 말고, 필요하면 대안을 제안해."
            else:
                scope = "이 대화 동안 일괄 허용" if decision == "thread" else "이번 1회 허용"
                text = f"승인({scope}): {label} — {req['detail']}. 승인한 범위만 진행해."
                if decision == "thread":
                    for kind in kinds:
                        STORE.allow(project, tid, kind)
            if resume:
                text += " 끝나면 멈췄던 라운드의 남은 차례와 턴을 이어서 진행한다."
            order = req.get("order") or [agent]
            if not resume:
                order = [agent] + [x for x in order if x != agent]   # 요청한 AI가 선행(수정 담당)
                if decision != "deny":
                    order = PREFS.available(order)   # 표시 대상과 single/all 판단을 실제 참여자에 맞춘다
            # 이어 진행은 순서의 칸 번호(pos·next)를 쓰므로 소진된 AI도 자리를 지킨 채 넘긴다.
            if root_note:
                text += f"\n사용자 지시: {root_note}"
            msg = STORE.add(project, tid, {"role": "user", "text": text,
                                           "targets": order if turns or resume else [agent],
                                           "mode": resume["mode"] if resume else "single", "approval_note": root_note,
                                           "execution": req.get("execution", "sequential"),
                                           "approval_of": mid, "decision": decision})
            BUS.emit({"type": "message", "project": project, "thread": tid, "message": msg})
            if resume:
                RUNNER.start(project, tid, order, resume["mode"], approve="" if decision == "deny" else ",".join(kinds),
                             cont=resume["cont"], resume=resume, root_note=root_note)
            elif decision != "deny":
                if turns:
                    next_mode = "parallel" if req.get("execution") == "parallel" else "all"
                    RUNNER.start(project, tid, order, next_mode if len(order) > 1 else "single", turns, approve=",".join(kinds), cont=True,
                                 root_note=root_note)
                elif (STORE.thread(project, tid) or {}).get("room"):
                    RUNNER.start_worker(project, tid, agent, approve=",".join(kinds))
                else:
                    RUNNER.start(project, tid, [agent], "single", 1, approve=",".join(kinds), root_note=root_note)
            BUS.emit({"type": "threads", "project": project})
            self._json(200, {"ok": True})
        elif url.path == "/api/allow/revoke":
            STORE.allow(project, tid, body.get("kind") or "", remove=True)
            BUS.emit({"type": "threads", "project": project})
            self._json(200, {"ok": True})
        elif url.path == "/api/thread/rename":
            if not STORE.rename(project, tid, body.get("title") or ""):
                return self._json(400, {"error": "bad title"})
            BUS.emit({"type": "threads", "project": project})
            self._json(200, {"ok": True})
        elif url.path in ("/api/threads/reorder", "/api/thread/reorder"):
            _, err = self._verify_ui_request()
            if err:
                return self._json(403, {"error": err})
            thread_ids = body.get("thread_ids") or []
            if not isinstance(thread_ids, list):
                return self._json(400, {"error": "thread_ids must be a list"})
            if not STORE.reorder(project, thread_ids):
                return self._json(400, {"error": "reorder failed"})
            BUS.emit({"type": "threads", "project": project})
            return self._json(200, {"ok": True})
        elif url.path == "/api/thread/delete":
            # 대화 삭제는 사용자가 연 MAGI 화면에서만 한다.
            _, err = self._verify_ui_request()
            if err:
                return self._json(403, {"error": err})
            if RUNNER.busy(key) or RUNNER.summarizing_from(project, tid):
                return self._json(409, {"error": "busy"})
            if len(STORE.threads(project)) <= 1:
                return self._json(409, {"error": "last"})
            if not STORE.delete(project, tid):
                return self._json(400, {"error": "delete failed"})
            BUS.emit({"type": "threads", "project": project})
            self._json(200, {"ok": True})
        else:
            self._json(404, {"error": "not found"})

    def _server_post(self, path: str, body: dict) -> None:
        """프로젝트와 무관한 허브 설정: AI 모델·수준·참여, 설정 다시 읽기, 서버 재시작."""
        if path == "/api/agents/set":
            aid = body.get("agent")
            if aid not in AGENTS:
                return self._json(400, {"error": "unknown agent"})
            a, kw = AGENTS[aid], {}
            if "model" in body:
                model = (body.get("model") or "").strip()
                if model and not (a.get("model_args") and MODEL_ID_RE.fullmatch(model)):
                    return self._json(400, {"error": "bad model"})
                kw["model"] = model
                cur = PREFS.get(aid)
                if model != cur.get("model", "") and cur.get("exhausted") and cur.get("reason") != MANUAL_OUT \
                        and "exhausted" not in body:
                    kw.update(exhausted=False, reason="", exhausted_at=None)
            if "effort" in body:
                effort = body.get("effort") or ""
                if effort and effort not in a.get("efforts", []):
                    return self._json(400, {"error": "bad effort"})
                kw["effort"] = effort
            if "exhausted" in body:
                if body["exhausted"]:
                    kw.update(exhausted=True, reason=MANUAL_OUT, exhausted_at=time.time())
                else:
                    kw.update(exhausted=False, reason="", exhausted_at=None)
            PREFS.set(aid, **kw)
            return self._json(200, {"ok": True, "agents": PREFS.view()})
        if path == "/api/agents/models":
            aid = body.get("agent")
            if aid not in AGENTS:
                return self._json(400, {"error": "unknown agent"})
            PREFS.fetch_models(aid)
            return self._json(200, {"ok": True})
        if path == "/api/config/reload":
            err = reload_config()
            BUS.emit({"type": "agents"})
            return self._json(200 if not err else 409, {"ok": not err, "error": err})
        if path == "/api/restart":
            # 응답을 보내기 전에 재시작 표시를 먼저 차지한다. 두 번째 재시작이나 새 라운드는 그 즉시 막힌다.
            active = RUNNER.active()
            if active and not body.get("force"):
                return self._json(409, {"error": "active", "active": active})
            with RUNNER.lock:
                taken = SERVER["restart"]
                SERVER["restart"] = True
            if taken:
                return self._json(409, {"error": "restarting"})
            self._json(200, {"ok": True, "stopping": len(active)})
            threading.Thread(target=restart_server, daemon=True).start()
            return
        if path == "/api/magi/commit-token":
            sid, err = self._verify_ui_request()
            if err:
                return self._json(403, {"error": err})
            return self._json(200, {"ok": True, "token": issue_commit_token(sid)})
        if path == "/api/magi/commit":
            sid, err = self._verify_ui_request()
            if err:
                return self._json(403, {"error": err})
            if not consume_commit_token(sid, str(body.get("token") or "")):
                return self._json(403, {"error": "bad_token"})
            code, resp = commit_magi_files(body.get("message") or "", body.get("files"), repo=ROOT)
            return self._json(code, resp)
        if path == "/api/magi/push":
            sid, err = self._verify_ui_request()
            if err:
                return self._json(403, {"error": err})
            if not consume_commit_token(sid, str(body.get("token") or "")):
                return self._json(403, {"error": "bad_token"})
            code, resp = push_magi_repo(repo=ROOT)
            return self._json(code, resp)
        self._json(404, {"error": "not found"})


UI_AUTH_LOCK = threading.Lock()
UI_SESSIONS: dict[str, float] = {}                  # sid -> last_seen
COMMIT_TOKENS: dict[str, tuple[str, float]] = {}    # token -> (sid, expires_at)
COMMIT_TOKEN_TTL = 300.0


def ensure_ui_session(sid: str) -> tuple[str, bool]:
    now = time.time()
    with UI_AUTH_LOCK:
        if sid and sid in UI_SESSIONS:
            UI_SESSIONS[sid] = now
            return sid, False
        if len(UI_SESSIONS) >= 128:
            oldest = min(UI_SESSIONS, key=UI_SESSIONS.get)
            UI_SESSIONS.pop(oldest, None)
        new_sid = secrets.token_urlsafe(24)
        UI_SESSIONS[new_sid] = now
        return new_sid, True


def is_valid_ui_session(sid: str) -> bool:
    if not sid:
        return False
    with UI_AUTH_LOCK:
        if sid not in UI_SESSIONS:
            return False
        UI_SESSIONS[sid] = time.time()
        return True


def issue_commit_token(sid: str) -> str:
    now = time.time()
    tok = secrets.token_urlsafe(24)
    with UI_AUTH_LOCK:
        expired = [k for k, (_, exp) in COMMIT_TOKENS.items() if exp <= now]
        for k in expired:
            COMMIT_TOKENS.pop(k, None)
        if len(COMMIT_TOKENS) >= 128:
            oldest = min(COMMIT_TOKENS, key=lambda k: COMMIT_TOKENS[k][1])
            COMMIT_TOKENS.pop(oldest, None)
        COMMIT_TOKENS[tok] = (sid, now + COMMIT_TOKEN_TTL)
    return tok


def consume_commit_token(sid: str, token: str) -> bool:
    if not sid or not token:
        return False
    now = time.time()
    with UI_AUTH_LOCK:
        entry = COMMIT_TOKENS.pop(token, None)
    return bool(entry and entry[0] == sid and entry[1] > now)


def commit_magi_files(message: str, req_files, repo: Path = ROOT) -> tuple[int, dict]:
    """사용자가 화면 확인창에서 체크한 MAGI 파일만 스테이징해 커밋한다 (git add -A 금지)."""
    msg = message.strip()
    if not msg:
        return 400, {"error": "empty_message"}
    if len(msg) > 500:
        return 400, {"error": "message_too_long"}
    if not isinstance(req_files, list) or not req_files or any(not isinstance(p, str) or not p or "\x00" in p for p in req_files):
        return 400, {"error": "bad_files"}
    with MAGI_COMMIT_LOCK:
        if repo == ROOT:
            writing = RUNNER.writing_rounds()
            if writing:
                return 409, {"error": "ai_writing", "writing": writing}
        dirty = repo_dirty_files(repo)
        dirty_map = {f["path"]: f for f in dirty}
        picked = list(dict.fromkeys(req_files))
        missing = [p for p in picked if p not in dirty_map]
        if missing:
            return 409, {"error": "stale_files", "missing": missing}
        stage_paths: list[str] = []
        for p in picked:
            stage_paths.append(p)
            old_p = dirty_map[p].get("old_path")
            if old_p and old_p not in stage_paths:
                stage_paths.append(old_p)
        hc, _, _ = git_raw(repo, "rev-parse", "--verify", "HEAD")
        if hc == 0:
            # 체크하지 않은 다른 파일이 index에 미리 올라가 있었다면 내려서 선택 파일만 커밋되게 한다.
            unpicked_staged = [f["path"] for f in dirty if f["path"] not in picked and not f.get("untracked")]
            for f in dirty:
                if f["path"] not in picked and f.get("old_path"):
                    unpicked_staged.append(f["old_path"])
            if unpicked_staged:
                git_raw(repo, "reset", "-q", "HEAD", "--", *unpicked_staged)
        ac, aout, aerr = git_raw(repo, "add", "--", *stage_paths)
        if ac != 0:
            return 500, {"error": (aerr or aout)[-300:] or "git add 실패"}
        cc, cout, cerr = git_raw(repo, "commit", "-q", "-m", msg)
        if cc != 0:
            return 500, {"error": (cerr or cout)[-300:] or "git commit 실패"}
        _, sha_out, _ = git_raw(repo, "rev-parse", "--short", "HEAD")
        sha = sha_out.strip()
    if repo == ROOT:
        BUS.emit({"type": "changes", "scope": "magi", "committed": sha})
    return 200, {"ok": True, "sha": sha, "count": len(picked)}


def push_magi_repo(repo: Path = ROOT) -> tuple[int, dict]:
    """사용자 화면 확인 후 원격 저장소로 안전하게 git push를 실행한다."""
    with MAGI_COMMIT_LOCK:
        if repo == ROOT:
            writing = RUNNER.writing_rounds()
            if writing:
                return 409, {"error": "ai_writing", "writing": writing}
        info = repo_ahead_info(repo)
        if not info.get("upstream"):
            return 400, {"error": "no_upstream", "detail": "원격 브랜치(origin)가 설정되어 있지 않습니다."}
        if info.get("ahead", 0) <= 0:
            return 400, {"error": "nothing_to_push", "detail": "푸시할 새 로컬 커밋이 없습니다."}
        branch = info.get("branch", "main")
        git_env = os.environ.copy()
        git_env["GIT_TERMINAL_PROMPT"] = "0"
        rc, out, err = git_raw(repo, "push", "origin", branch, env=git_env, timeout=60)
        if rc != 0:
            detail = (err or out).strip()
            if "could not read Username" in detail or "Authentication failed" in detail:
                detail = "Git 원격 인증 정보가 없습니다 (HTTPS/SSH 인증 필요)."
            return 500, {"error": "push_failed", "detail": detail[-500:] or "git push 실패"}
    BUS.emit({"type": "changes", "scope": "magi", "pushed": info["ahead"]})
    return 200, {"ok": True, "pushed": info["ahead"], "branch": branch}


SERVER: dict = {"srv": None, "restart": False}


def server_info() -> dict:
    code = [ROOT / "server" / name for name in ("magi.py", "guard.py", "proposals.py", "live_output.py")]
    cfg = [ROOT / "config.json", ROOT / "config.local.json"]
    newer = lambda files, ts: any(f.exists() and f.stat().st_mtime > ts for f in files)
    return {"started": STARTED, "pid": os.getpid(), "stale": newer(code, STARTED),
            "config_stale": newer(cfg, CONFIG_LOADED), "active": RUNNER.active(), "restarting": SERVER["restart"]}


def restart_server() -> None:
    """진행 중인 라운드를 멈추고(멈춤 시점 저장까지) 기다린 뒤, 서버 루프를 끝낸다.
    실제 교체(os.execv)는 main()이 소켓을 닫은 다음에 한다."""
    SERVER["restart"] = True
    BUS.emit({"type": "agents"})
    if not RUNNER.shutdown_all():
        SERVER["restart"] = False
        print("[오류] 진행 중인 대화가 정리되지 않아 재시작을 취소했습니다. 멈춤 시점 저장이 끝난 뒤 다시 시도하세요.", flush=True)
        BUS.emit({"type": "agents"})
        return
    if SERVER["srv"]:
        SERVER["srv"].shutdown()


# ---------------------------------------------------------------- 상황실

def ai_handoff_file(project: str) -> Path | None:
    p = PROJECTS.get(project)
    if not p:
        return None
    f = project_path(p) / "Docs" / "AI_HANDOFF.md"
    return f if f.is_file() else None


def parse_ai_handoff(project: str) -> list[dict]:
    """AI_HANDOFF.md의 '진행 중'·'미커밋 소유권' 절에 있는 `- 작업 소유: 작업자 / 대상 / 범위` 줄."""
    f = ai_handoff_file(project)
    if not f:
        return []
    try:
        lines = f.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    in_section, items = False, []
    for idx, ln in enumerate(lines):
        s = ln.strip()
        if s.startswith("## "):
            head = s[3:].strip()
            in_section = "진행 중" in head or "미커밋 소유권" in head
            continue
        if in_section and (s.startswith("- 작업 소유:") or s.startswith("- [작업 소유:")):
            content = s.lstrip("- [").rstrip("]")
            if content.startswith("작업 소유:"):
                content = content[len("작업 소유:"):].strip()
            parts = [x.strip() for x in content.split(" / ", 2)] + ["", "", ""]
            items.append({"id": hashlib.sha1(s.encode("utf-8")).hexdigest()[:10], "line": idx + 1, "raw": s,
                          "worker": parts[0], "target": parts[1], "scope": parts[2]})
    return items


def revoke_ai_ownership(project: str, line_id: str) -> tuple[bool, str]:
    f = ai_handoff_file(project)
    if not f:
        return False, "AI_HANDOFF.md 파일을 찾을 수 없습니다."
    lines = f.read_text(encoding="utf-8").splitlines(keepends=True)
    kept = [ln for ln in lines if hashlib.sha1(ln.strip().encode("utf-8")).hexdigest()[:10] != line_id]
    if len(kept) == len(lines):
        return False, "해당 소유권 항목을 찾을 수 없습니다(이미 삭제되었을 수 있습니다)."
    atomic_write(f, "".join(kept))
    return True, ""


def get_control_status(project: str) -> dict:
    """상황실: 실행 중인 대화·제안서, AI_HANDOFF 소유권, 단독 쓰기 제어권, AI 상태."""
    with RUNNER.write_cv:
        wo = RUNNER.write_owner.get(project)
        write_owner = dict(wo) if wo else None
    active_threads = []
    for item in RUNNER.active():
        if item.get("project") != project:
            continue
        snap = RUNNER.snapshot(f"{project}/{item['thread']}") or {}
        t = STORE.thread(project, item["thread"]) or {}
        active_threads.append({"thread": item["thread"], "title": item["title"], "kind": item["kind"],
                               "state": snap.get("state"), "current": snap.get("current"),
                               "started": snap.get("started"), "proposal": t.get("proposal", "")})
    props = [p for p in proposals.list_all(project).get("items", []) if p["state"] in ("진행 중", "일시정지")]
    agents_status = {}
    for aid, a in AGENTS.items():
        agents_status[aid] = {"id": aid, "name": a.get("name", aid), "color": a.get("color", ""),
                              "exhausted": PREFS.exhausted(aid), "reason": PREFS.get(aid).get("reason", ""),
                              "busy": any(t.get("current") == aid for t in active_threads)}
    keys = {f"thread:{t['thread']}" for t in active_threads}
    if write_owner:
        keys.add(f"thread:{write_owner.get('thread')}" if write_owner.get("thread") else f"write:{write_owner.get('key')}")
    return {"project": project, "tools": TOOLS.status(project), "proposals": props, "ownerships": parse_ai_handoff(project),
            "write_owner": write_owner, "active_threads": active_threads, "agents": agents_status,
            "active_count": len(keys),
            "has_warning": any(a["exhausted"] for a in agents_status.values()) or any(p["state"] == "일시정지" for p in props)}


def handle_control_action(project: str, body: dict) -> tuple[int, dict]:
    action = str(body.get("action") or "")
    if action == "revoke_ownership":
        ok, err = revoke_ai_ownership(project, str(body.get("id") or ""))
        if not ok:
            return 400, {"error": err}
        BUS.emit({"type": "control", "project": project})
        return 200, {"ok": True, "note": "소유권을 AI_HANDOFF.md에서 지웠습니다. 안방에서 돌던 AI 세션은 필요하면 직접 멈춰 주세요."}
    if action == "release_write":
        with RUNNER.write_cv:
            orig = RUNNER.write_owner.get(project)
            orig = dict(orig) if orig else None
        if not orig:
            return 200, {"ok": True, "released": False, "note": "점유 중인 단독 쓰기 제어권이 없습니다."}
        stopped = False
        key = orig.get("key")
        if key and RUNNER.busy(key):
            if not RUNNER.stop_and_wait(key, timeout=4.0) and RUNNER.busy(key):
                return 409, {"error": "쓰기 중인 대화가 제때 멈추지 않아 제어권을 회수하지 못했습니다. 잠시 뒤 다시 시도해 주세요."}
            stopped = True
        with RUNNER.write_cv:
            cur = RUNNER.write_owner.get(project)
            if cur and cur.get("key") == key:
                RUNNER.write_owner.pop(project, None)
                RUNNER.write_cv.notify_all()
            elif cur:
                return 409, {"error": f"그사이 제어권이 {cur.get('agent')}에게 넘어갔습니다. 다시 확인해 주세요."}
        BUS.emit({"type": "control", "project": project})
        BUS.emit({"type": "threads", "project": project})
        return 200, {"ok": True, "note": "단독 쓰기 제어권을 반환했습니다." + (" (쓰던 대화를 멈췄습니다)" if stopped else "")}
    if action == "tools_scan":
        TOOLS.scan_all()
        return 200, {"ok": True, "note": "세 AI의 도구 목록을 다시 받는 중입니다."}
    if action == "tool_allow":
        aid, tool, on = str(body.get("agent") or ""), str(body.get("tool") or ""), bool(body.get("on"))
        if aid not in AGENTS or not TOOL_NAME_RE.match(tool):
            return 400, {"error": "잘못된 도구"}
        cur = [x for x in (PREFS.get(aid).get("tools") or []) if x != tool]
        PREFS.set(aid, tools=(cur + [tool]) if on else (cur or None))
        BUS.emit({"type": "control", "project": project})
        return 200, {"ok": True, "note": f"{AGENTS[aid]['name']} · {tool}: {'항상 허용' if on else '허용 해제'}"}
    if action == "stop_thread":
        tid = str(body.get("thread") or "")
        key = f"{project}/{tid}"
        stopped = RUNNER.stop_and_wait(key, timeout=3.0)
        BUS.emit({"type": "control", "project": project})
        BUS.emit({"type": "threads", "project": project})
        if not stopped and RUNNER.busy(key):
            return 409, {"error": "대화가 3초 안에 멈추지 않았습니다. 잠시 뒤 다시 시도해 주세요."}
        return 200, {"ok": True, "note": "대화를 멈췄습니다."}
    return 400, {"error": f"알 수 없는 동작: {action}"}


IMG_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif")
IMG_PATH_RE = re.compile(r"((?:~/|/|\b)[\w./\-가-힣]+?\.(?:png|jpe?g|webp|gif))\b", re.I)
# CLI가 그림을 저장하는 곳(파일 경로를 대답에 안 적어도 찾는다)
IMAGE_DIRS = {"codex": [".codex/generated_images"], "agy": [".gemini/antigravity/brain", ".gemini/generated_images"],
              "claude": []}


def generated_images(cli: str, stdout: str, text: str, since: float, cwd: Path | None = None) -> list[str]:
    """이번 호출에서 AI가 만든 그림 파일: 대답·출력에 적힌 경로 + CLI 그림 폴더의 새 파일."""
    found: list[str] = []

    def add(p: str) -> None:
        try:
            q = Path(os.path.expanduser(p.strip()))
            q = (q if q.is_absolute() or not cwd else cwd / q).resolve()
        except (OSError, RuntimeError):
            return
        if q.suffix.lower() in IMG_EXT and q.is_file() and str(q) not in found:
            # 대답에 적힌 경로는 이번 호출 전에 있던 그림이어도 보여 준다(예: '이 파일을 보세요').
            found.append(str(q))
    for m in IMG_PATH_RE.finditer(text or ""):        # 대답에 적힌 그림 경로(절대·~/·프로젝트 기준)
        add(m.group(1))
    for rel in IMAGE_DIRS.get(cli, []):
        root = Path.home() / rel
        if not root.is_dir():
            continue
        try:
            for f in root.rglob("*"):
                if f.suffix.lower() in IMG_EXT and f.is_file() and f.stat().st_mtime >= since - 2:
                    add(str(f))
        except OSError:
            pass
    return found[:6]


def decide_tool(project: str, tid: str, target: dict, decision: str) -> tuple[int, dict]:
    """도구 요청 카드: 이 대화만(thread)·항상(always)·설치하고 허용(install)·거절(deny)."""
    req = target["approval"]
    agent, name_ = req.get("executor"), req.get("tool", "")
    if agent not in AGENTS or not TOOL_NAME_RE.match(name_):
        return 400, {"error": "bad request"}
    if is_codex_cua(agent, name_):
        msg = STORE.add(project, tid, {"role": "system", "approval_of": target["id"],
                                       "decision": "deny", "text": CODEX_CUA_NOTICE})
        BUS.emit({"type": "message", "project": project, "thread": tid, "message": msg})
        BUS.emit({"type": "threads", "project": project})
        return 200, {"ok": True}
    note = ""
    if decision == "install":
        parts = install_allowed(agent, req.get("install", ""))
        if not parts:
            return 400, {"error": "허용되지 않은 설치 명령입니다 (그 AI의 CLI의 mcp add / plugin install만 실행합니다)."}
        ok, out = run_install(agent, parts)
        STORE.add(project, tid, {"role": "system", "text": f"설치 {'완료' if ok else '실패'}: {' '.join(parts)}\n{out[-800:]}", "error": not ok})
        if not ok:
            STORE.add(project, tid, {"role": "system", "approval_of": target["id"], "decision": "deny", "text": "설치 실패로 도구 요청을 닫았습니다."})
            BUS.emit({"type": "threads", "project": project})
            return 200, {"ok": False, "note": "설치에 실패했습니다."}
        threading.Thread(target=TOOLS.scan, args=(agent,), daemon=True).start()
        decision, note = "thread", " (설치함)"
    if decision in ("once", "thread"):
        with STORE.lock:
            t = STORE.thread(project, tid)
            if t is not None:
                lst = t.setdefault("tools", {}).setdefault(agent, [])
                if name_ not in lst:
                    lst.append(name_)
                STORE._save_index(project)
    elif decision == "always":
        cur = list(PREFS.get(agent).get("tools") or [])
        if name_ not in cur:
            PREFS.set(agent, tools=cur + [name_])
    label = {"thread": "이 대화에서 허용", "once": "이 대화에서 허용", "always": "항상 허용", "deny": "거절"}[decision] + note
    text = (f"도구 {label}: {AGENTS[agent]['name']} · {name_}. " + ("필요했던 일을 이어서 해 주세요." if decision != "deny" else "그 도구 없이 할 수 있는 방법을 찾거나 다른 AI에게 도움을 요청해 주세요."))
    msg = STORE.add(project, tid, {"role": "user", "text": text, "targets": [agent], "mode": "single",
                                   "approval_of": target["id"], "decision": decision})
    BUS.emit({"type": "message", "project": project, "thread": tid, "message": msg})
    BUS.emit({"type": "control", "project": project})
    if not RUNNER.busy(f"{project}/{tid}") and not PREFS.exhausted(agent):
        if (STORE.thread(project, tid) or {}).get("room"):
            RUNNER.start_worker(project, tid, agent)
        else:
            RUNNER.start(project, tid, [agent], "single", 1)
    BUS.emit({"type": "threads", "project": project})
    return 200, {"ok": True}


def lan_ip() -> str:
    """이 컴퓨터의 공유기 내부 주소 (패킷은 보내지 않는다)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.168.0.1", 9))
        return s.getsockname()[0]
    except OSError:
        return "<맥 IP>"
    finally:
        s.close()


def main() -> None:
    host = os.environ.get("MAGI_HOST", CONFIG.get("host", "127.0.0.1"))
    port = int(os.environ.get("MAGI_PORT", CONFIG.get("port", 8765)))
    for p in PROJECTS.values():
        if not project_path(p).exists():
            print(f"[경고] 프로젝트 '{p['name']}' 경로가 없습니다: {project_path(p)}")
    if not MOCK:
        path = search_path(os.environ.get("PATH", ""))
        for aid, a in AGENTS.items():
            cmd = a["command"][0]
            found = shutil.which(cmd, path=path)
            print(f"  {a['name']:<5} {cmd:<8} " + (found if found else "→ 찾지 못함 (설치 또는 PATH 확인)"))
    try:
        srv = ThreadingHTTPServer((host, port), Handler)
        proposals.init(sys.modules[__name__])
        TOOLS.scan_all()
    except OSError as e:
        if e.errno in (48, 98, 10048):  # macOS / Linux / Windows: 주소 사용 중
            print(f"\n{port}번 포트를 이미 다른 MAGI가 쓰고 있습니다. 먼저 켜둔 허브를 끄고 다시 실행하세요.")
            if IS_WIN:
                print(f"  확인 명령: netstat -ano | findstr :{port}")
            else:
                print(f"  끄는 명령: lsof -ti :{port} | xargs kill")
            sys.exit(1)
        raise
    srv.daemon_threads = True
    SERVER["srv"] = srv
    # kill(SIGTERM)로 꺼져도 AI CLI 프로세스 그룹을 정리하고 나간다(별도 그룹이라 함께 죽지 않는다).
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=srv.shutdown, daemon=True).start())
    for aid in AGENTS:
        PREFS.fetch_models(aid)
    print(f"MAGI 허브 실행 중" + ("  (모의 모드)" if MOCK else ""))
    print(f"  이 컴퓨터에서:    http://127.0.0.1:{port}")
    if host in ("0.0.0.0", "::"):
        print(f"  같은 공유기에서:  http://{lan_ip()}:{port}   (로컬 네트워크만 허용)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n종료합니다.")
    finally:
        if not SERVER["restart"]:
            RUNNER.shutdown_all(wait=10)
        srv.server_close()
    if SERVER["restart"]:
        print("\n서버를 다시 시작합니다.", flush=True)
        cmd = [sys.executable, str(Path(__file__).resolve())] + sys.argv[1:]
        if IS_WIN:
            subprocess.Popen(cmd, cwd=str(ROOT))
            return
        os.execv(sys.executable, cmd)


if __name__ == "__main__":
    main()

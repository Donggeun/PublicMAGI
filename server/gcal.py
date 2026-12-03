"""Google Calendar 연동 (표준 라이브러리만 사용).

원본은 구글 캘린더의 전용 캘린더(기본 이름 `MAGI`) 하나다. MAGI는 사본을 두지 않고
읽기·등록·수정·삭제를 모두 구글 API로 바로 한다. 그래서 동기화 충돌이 생기지 않는다.

파일 (모두 data/ 아래, git 제외)
    data/gcal_client.json   구글 클라우드 콘솔에서 받은 데스크톱 OAuth 클라이언트 파일
    data/gcal_token.json    승인 후 받은 토큰과 캘린더 ID

클라이언트 파일이 없으면 이 기능만 꺼지고 나머지 MAGI는 그대로 동작한다.

명령줄 시험 (서버 연결 전 단독 확인용)
    python3 server/gcal.py status
    python3 server/gcal.py auth            # 브라우저 승인 → 토큰 저장
    python3 server/gcal.py list [일수]      # 오늘부터 N일(기본 14) 일정
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
CLIENT_FILE = DATA / "gcal_client.json"
TOKEN_FILE = DATA / "gcal_token.json"

CALENDAR_NAME = "MAGI"
TZ_NAME = "Asia/Seoul"
KST = timezone(timedelta(hours=9))

# 사용자 소유 캘린더의 일정만 다루는 최소 권한 + 전용 캘린더를 이름으로 찾기 위한 목록 읽기.
# 개인 캘린더 전체 권한(calendar)은 요청하지 않는다.
SCOPES = [
    "https://www.googleapis.com/auth/calendar.events.owned",
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
]
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://www.googleapis.com/calendar/v3"

# 색은 구글 일정 색(colorId 1~11)을 그대로 쓴다. 의미 라벨 없이 색으로만 구분하고, 아이폰 캘린더에서도 같은 색으로 보인다.
# 진행률·완료는 구글 일정에 해당 속성이 없어 extendedProperties.private에 둔다. 완료는 색을 바꾸지 않는다.
COLORS = {str(i) for i in range(1, 12)}
DEFAULT_COLOR = "9"  # 블루베리
# 반복은 구글 RRULE로 등록한다. 조회는 singleEvents=true라 회차별로 펼쳐져 오고, 회차 수정·삭제는 그 회차에만 적용된다.
REPEAT_RULES = {
    "daily": "RRULE:FREQ=DAILY",
    "weekdays": "RRULE:FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR",
    "weekly": "RRULE:FREQ=WEEKLY",  # 시작일의 요일 기준
    "monthly": "RRULE:FREQ=MONTHLY",  # 시작일의 날짜 기준
}
_OLD_PRIORITY_COLOR = {"urgent": "11", "soon": "6", "event": "9", "later": "8"}  # 이전 우선순위 저장분 호환

_lock = threading.Lock()


def _ssl_context() -> ssl.SSLContext:
    # python.org 설치판 파이썬은 인증서 묶음이 비어 있어 HTTPS 검증에 실패한다
    # ("Install Certificates.command" 미실행). 기본 경로에 인증서가 없으면 macOS 시스템 묶음을 쓴다.
    ctx = ssl.create_default_context()
    if not ctx.get_ca_certs() and Path("/etc/ssl/cert.pem").exists():
        ctx = ssl.create_default_context(cafile="/etc/ssl/cert.pem")
    return ctx


_SSL = _ssl_context()


class GCalError(Exception):
    pass


# ── 파일 ────────────────────────────────────────────────

def _client() -> dict:
    if not CLIENT_FILE.exists():
        raise GCalError("data/gcal_client.json이 없습니다. 구글 클라우드 콘솔에서 받은 OAuth 클라이언트 파일을 넣어 주세요.")
    raw = json.loads(CLIENT_FILE.read_text(encoding="utf-8"))
    c = raw.get("installed") or raw.get("web") or raw
    if not c.get("client_id"):
        raise GCalError("gcal_client.json에 client_id가 없습니다. '데스크톱 앱' 유형으로 만든 파일인지 확인해 주세요.")
    return c


def _load_token() -> dict:
    if not TOKEN_FILE.exists():
        return {}
    return json.loads(TOKEN_FILE.read_text(encoding="utf-8"))


def _save_token(tok: dict) -> None:
    DATA.mkdir(exist_ok=True)
    tmp = TOKEN_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(tok, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    tmp.replace(TOKEN_FILE)


def status() -> dict:
    tok = _load_token()
    return {
        "client": CLIENT_FILE.exists(),
        "authorized": bool(tok.get("refresh_token")),
        "calendar_id": tok.get("calendar_id"),
        "calendar_name": CALENDAR_NAME,
    }


# ── OAuth (데스크톱 앱 + PKCE + loopback) ─────────────────

def begin_auth(redirect_uri: str) -> tuple[str, dict]:
    """승인 URL과, 콜백에서 확인할 값(state·verifier)을 돌려준다."""
    c = _client()
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(24)
    q = {
        "client_id": c["client_id"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return AUTH_URL + "?" + urllib.parse.urlencode(q), {"state": state, "verifier": verifier, "redirect_uri": redirect_uri}


def finish_auth(code: str, pending: dict) -> dict:
    c = _client()
    tok = _post_form(TOKEN_URL, {
        "code": code,
        "client_id": c["client_id"],
        "client_secret": c.get("client_secret", ""),
        "redirect_uri": pending["redirect_uri"],
        "grant_type": "authorization_code",
        "code_verifier": pending["verifier"],
    })
    if not tok.get("refresh_token"):
        raise GCalError("refresh_token을 받지 못했습니다. 구글 계정의 '서드파티 앱 연결'에서 MAGI를 지우고 다시 승인해 주세요.")
    tok["expires_at"] = time.time() + int(tok.get("expires_in", 3600)) - 60
    old = _load_token()
    if old.get("calendar_id"):
        tok["calendar_id"] = old["calendar_id"]
    _save_token(tok)
    return status()


def _access_token() -> str:
    with _lock:
        tok = _load_token()
        if not tok.get("refresh_token"):
            raise GCalError("구글 캘린더 승인이 아직 없습니다.")
        if tok.get("access_token") and tok.get("expires_at", 0) > time.time():
            return tok["access_token"]
        c = _client()
        new = _post_form(TOKEN_URL, {
            "client_id": c["client_id"],
            "client_secret": c.get("client_secret", ""),
            "refresh_token": tok["refresh_token"],
            "grant_type": "refresh_token",
        })
        tok["access_token"] = new["access_token"]
        tok["expires_at"] = time.time() + int(new.get("expires_in", 3600)) - 60
        _save_token(tok)
        return tok["access_token"]


# ── HTTP ────────────────────────────────────────────────

def _post_form(url: str, form: dict) -> dict:
    req = urllib.request.Request(url, data=urllib.parse.urlencode(form).encode(), method="POST")
    return _send(req)


def _api(method: str, path: str, query: dict | None = None, body: dict | None = None) -> dict:
    url = API + path + ("?" + urllib.parse.urlencode(query) if query else "")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Bearer " + _access_token())
    if data is not None:
        req.add_header("Content-Type", "application/json")
    return _send(req)


def _send(req: urllib.request.Request) -> dict:
    try:
        with urllib.request.urlopen(req, timeout=20, context=_SSL) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:400]
        if e.code == 400 and "invalid_grant" in detail:
            raise GCalError("승인이 만료됐거나 취소됐습니다. 다시 승인해 주세요.") from None
        raise GCalError(f"구글 API 오류 {e.code}: {detail}") from None
    except urllib.error.URLError as e:
        raise GCalError(f"구글에 연결하지 못했습니다: {e.reason}") from None
    return json.loads(raw) if raw else {}


# ── 캘린더 ──────────────────────────────────────────────

def calendar_id() -> str:
    """전용 캘린더 ID. 처음 한 번 이름으로 찾아 토큰 파일에 적어 둔다."""
    tok = _load_token()
    if tok.get("calendar_id"):
        return tok["calendar_id"]
    page = None
    while True:
        q = {"minAccessRole": "owner"}
        if page:
            q["pageToken"] = page
        res = _api("GET", "/users/me/calendarList", q)
        for cal in res.get("items", []):
            if cal.get("summary", "").strip() == CALENDAR_NAME:
                with _lock:
                    tok = _load_token()
                    tok["calendar_id"] = cal["id"]
                    _save_token(tok)
                return cal["id"]
        page = res.get("nextPageToken")
        if not page:
            break
    raise GCalError(f"'{CALENDAR_NAME}' 캘린더를 찾지 못했습니다. 구글 캘린더에서 같은 이름으로 새 캘린더를 만들어 주세요.")


def _when(value: str) -> dict:
    """'2026-11-05' → 종일, '2026-11-05 14:00' → 한국 시간 지정."""
    value = value.strip()
    if len(value) == 10:
        datetime.strptime(value, "%Y-%m-%d")
        return {"date": value}
    dt = datetime.strptime(value.replace("T", " ")[:16], "%Y-%m-%d %H:%M")
    return {"dateTime": dt.replace(tzinfo=KST).isoformat(), "timeZone": TZ_NAME}


def _next_day(value: str) -> str:
    return (datetime.strptime(value.strip(), "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")


def _simplify(ev: dict) -> dict:
    s, e = ev.get("start", {}), ev.get("end", {})
    priv = (ev.get("extendedProperties") or {}).get("private") or {}
    try:
        progress = max(0, min(100, int(priv.get("magi_progress") or 0)))
    except ValueError:
        progress = 0
    all_day = "date" in s
    if all_day:
        start = s["date"]
        end = (datetime.strptime(e["date"], "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")  # 구글은 종료일이 다음 날
    else:
        start = datetime.fromisoformat(s["dateTime"]).astimezone(KST).strftime("%Y-%m-%d %H:%M")
        end = datetime.fromisoformat(e["dateTime"]).astimezone(KST).strftime("%Y-%m-%d %H:%M")
    return {
        "id": ev.get("id"),
        "title": ev.get("summary", ""),
        "start": start,
        "end": end,
        "all_day": all_day,
        "description": ev.get("description", ""),
        # 다른 기기에서 바꾼 색도 그대로 따른다. 색이 없으면 예전 우선순위 값 → 기본색 순으로 정한다.
        "color": ev.get("colorId") if ev.get("colorId") in COLORS
        else _OLD_PRIORITY_COLOR.get(priv.get("magi_priority", ""), DEFAULT_COLOR),
        "progress": progress,
        "done": priv.get("magi_done") == "1",
        "series_id": ev.get("recurringEventId", ""),
        "link": ev.get("htmlLink", ""),
        "updated": ev.get("updated", ""),
    }


def list_events(start: str, end: str) -> list[dict]:
    """start·end는 'YYYY-MM-DD'(한국 날짜). end 날짜도 포함한다."""
    tmin = datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=KST)
    tmax = datetime.strptime(end, "%Y-%m-%d").replace(tzinfo=KST) + timedelta(days=1)
    out, page = [], None
    while True:
        q = {"timeMin": tmin.isoformat(), "timeMax": tmax.isoformat(), "singleEvents": "true",
             "orderBy": "startTime", "maxResults": "250", "timeZone": TZ_NAME}
        if page:
            q["pageToken"] = page
        res = _api("GET", f"/calendars/{urllib.parse.quote(calendar_id())}/events", q)
        out += [_simplify(ev) for ev in res.get("items", []) if ev.get("status") != "cancelled"]
        page = res.get("nextPageToken")
        if not page:
            return out


def _body(title: str | None, start: str | None, end: str | None, description: str | None,
          color: str | None = None, progress=None, done: bool | None = None,
          repeat: str | None = None) -> dict:
    b: dict = {}
    if title is not None:
        b["summary"] = " ".join(title.split())
    if description is not None:
        b["description"] = description
    if start is not None:
        b["start"] = _when(start)
        if "date" in b["start"]:
            b["end"] = {"date": _next_day(end or start)}
        elif end and len(end.strip()) > 10:
            b["end"] = _when(end)
        else:  # 시각 일정에 끝 시각이 없으면 1시간으로 둔다
            one_hour = datetime.fromisoformat(b["start"]["dateTime"]) + timedelta(hours=1)
            b["end"] = {"dateTime": one_hour.isoformat(), "timeZone": TZ_NAME}
        if ("date" in b["start"] and b["end"]["date"] <= b["start"]["date"]) or \
                ("dateTime" in b["start"] and b["end"]["dateTime"] < b["start"]["dateTime"]):
            raise ValueError("end before start")  # 끝이 시작보다 앞서면 날짜 형식 오류와 같이 안내한다
    if repeat:
        if repeat not in REPEAT_RULES:
            raise GCalError(f"알 수 없는 반복입니다: {repeat}")
        b["recurrence"] = [REPEAT_RULES[repeat]]
    meta: dict = {}
    if color is not None:
        if color not in COLORS:
            raise GCalError(f"알 수 없는 색입니다: {color}")
        b["colorId"] = color
    if progress is not None:
        meta["magi_progress"] = str(max(0, min(100, int(progress))))
    if done is not None:
        meta["magi_done"] = "1" if done else "0"
    if meta:
        b["extendedProperties"] = {"private": meta}
    return b


def create_event(title: str, start: str, end: str | None = None, description: str = "",
                 color: str | None = None, progress=None, done: bool | None = None,
                 repeat: str | None = None) -> dict:
    if not title.strip():
        raise GCalError("제목이 비었습니다.")
    ev = _api("POST", f"/calendars/{urllib.parse.quote(calendar_id())}/events",
              body=_body(title, start, end, description, color or DEFAULT_COLOR, progress, done, repeat))
    return _simplify(ev)


def update_event(event_id: str, title: str | None = None, start: str | None = None,
                 end: str | None = None, description: str | None = None,
                 color: str | None = None, progress=None, done: bool | None = None) -> dict:
    # 반복 회차의 id로 고치면 그 회차만 바뀐다(구글이 예외 회차로 저장). 반복 규칙 자체는 이번 단계에서 고치지 않는다.
    b = _body(title, start, end, description, color, progress, done)
    # PATCH는 하위 객체를 합치므로, 종일↔시각을 바꿀 때 남는 반대쪽 필드를 null로 지운다.
    for k in ("start", "end"):
        if k in b:
            b[k].update({"dateTime": None, "timeZone": None} if "date" in b[k] else {"date": None})
    ev = _api("PATCH", f"/calendars/{urllib.parse.quote(calendar_id())}/events/{urllib.parse.quote(event_id)}",
              body=b)
    return _simplify(ev)


def delete_event(event_id: str) -> None:
    _api("DELETE", f"/calendars/{urllib.parse.quote(calendar_id())}/events/{urllib.parse.quote(event_id)}")


def prompt_summary(days: int = 14) -> str:
    """회의 프롬프트에 넣을 한 줄. 연결 전이거나 실패하면 빈 문자열."""
    try:
        today = datetime.now(KST).strftime("%Y-%m-%d")
        until = (datetime.now(KST) + timedelta(days=days)).strftime("%Y-%m-%d")
        evs = list_events(today, until)
    except Exception:
        return ""
    evs = [ev for ev in evs if not ev["done"]]  # 완료한 일정은 요약에서 뺀다
    if not evs:
        return f"캘린더: 앞으로 {days}일 일정 없음"
    parts = []
    for ev in evs[:8]:
        d = (datetime.strptime(ev["start"][:10], "%Y-%m-%d").date() - datetime.now(KST).date()).days
        pct = f" {ev['progress']}%" if 0 < ev["progress"] < 100 else ""
        parts.append(f"{ev['title']} {'D-day' if d <= 0 else f'D-{d}'}({ev['start'][5:]}){pct}")
    more = f" 외 {len(evs) - 8}건" if len(evs) > 8 else ""
    return "캘린더: " + " · ".join(parts) + more


# ── 명령줄 시험 ──────────────────────────────────────────

def _cli_auth() -> None:
    result: dict = {}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            result.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write("MAGI: 승인 결과를 받았습니다. 이 창은 닫아도 됩니다.".encode())

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    url, pending = begin_auth(f"http://127.0.0.1:{srv.server_port}/")
    print("아래 주소를 브라우저에서 열어 승인해 주세요:\n" + url)
    try:
        import webbrowser
        webbrowser.open(url)
    except Exception:
        pass
    srv.timeout = 300
    srv.handle_request()
    srv.server_close()
    if result.get("state") != pending["state"]:
        raise GCalError("승인 응답의 state가 맞지 않습니다. 다시 시도해 주세요.")
    if "error" in result:
        raise GCalError("승인이 거절됐습니다: " + result["error"])
    print(json.dumps(finish_auth(result["code"], pending), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    try:
        if cmd == "status":
            print(json.dumps(status(), ensure_ascii=False, indent=2))
        elif cmd == "auth":
            _cli_auth()
        elif cmd == "list":
            n = int(sys.argv[2]) if len(sys.argv) > 2 else 14
            today = datetime.now(KST)
            for ev in list_events(today.strftime("%Y-%m-%d"), (today + timedelta(days=n)).strftime("%Y-%m-%d")):
                print(f"{ev['start']}  {ev['title']}")
            print(prompt_summary(n))
        else:
            print(__doc__)
    except GCalError as e:
        print("오류:", e)
        sys.exit(1)

#!/usr/bin/env python3
"""MAGI 공용 Google Sheets / Google Docs API 도구 (표준 라이브러리만 사용).

세 AI(클로드·코덱스·제미나이) 모두 브라우저나 앱 플러그인 없이
Google Sheets / Docs를 직접 읽고 수정할 수 있도록 만든 로컬 CLI.

인증 파일 (data/ 아래, git 제외)
    data/gcal_client.json   기존 Google OAuth 데스크톱 클라이언트 파일 재사용
    data/gdoc_token.json    Sheets/Docs 전용 OAuth 토큰 (권한 600)

사용법
    python3 tools/gdoc_tool.py status
    python3 tools/gdoc_tool.py auth

    # Google Sheets
    python3 tools/gdoc_tool.py sheet info <ID_또는_URL>
    python3 tools/gdoc_tool.py sheet read <ID_또는_URL> <범위> [--tsv]
    python3 tools/gdoc_tool.py sheet find <ID_또는_URL> <탭이름> <검색어> [--case-sensitive]
    python3 tools/gdoc_tool.py sheet write <ID_또는_URL> <범위> '<JSON 2차원 배열>' [--raw]
    python3 tools/gdoc_tool.py sheet write <ID_또는_URL> <범위> --stdin [--raw]
    python3 tools/gdoc_tool.py sheet append <ID_또는_URL> <범위> '<JSON 2차원 배열>' [--raw]

    # Google Docs
    python3 tools/gdoc_tool.py doc read <ID_또는_URL>
    python3 tools/gdoc_tool.py doc replace <ID_또는_URL> <찾을문구> <바꿀문구> [--match-case]
    python3 tools/gdoc_tool.py doc append <ID_또는_URL> <추가할텍스트>
    python3 tools/gdoc_tool.py doc append <ID_또는_URL> --stdin
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import secrets
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
CLIENT_FILE = DATA / "gcal_client.json"
TOKEN_FILE = DATA / "gdoc_token.json"

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/documents",
]
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SHEETS_API = "https://sheets.googleapis.com/v4/spreadsheets"
DOCS_API = "https://docs.googleapis.com/v1/documents"

DOC_URL_RE = re.compile(r"/d/([A-Za-z0-9_-]{10,})")


def _ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if not ctx.get_ca_certs() and Path("/etc/ssl/cert.pem").exists():
        ctx = ssl.create_default_context(cafile="/etc/ssl/cert.pem")
    return ctx


_SSL = _ssl_context()


class GDocError(Exception):
    pass


def extract_id(value: str) -> str:
    value = value.strip()
    m = DOC_URL_RE.search(value)
    if m:
        return m.group(1)
    if not re.fullmatch(r"[A-Za-z0-9_-]{10,}", value):
        raise GDocError(f"유효한 Google 문서/시트 ID 또는 URL이 아닙니다: {value}")
    return value


# ── OAuth & 토큰 ─────────────────────────────────────────

def _client() -> dict:
    if not CLIENT_FILE.exists():
        raise GDocError(
            f"{CLIENT_FILE}이 없습니다. Google Cloud Console에서 데스크톱 앱 OAuth 클라이언트 JSON을 넣어 주세요."
        )
    raw = json.loads(CLIENT_FILE.read_text(encoding="utf-8"))
    c = raw.get("installed") or raw.get("web") or raw
    if not c.get("client_id"):
        raise GDocError("OAuth 클라이언트 JSON에 client_id가 없습니다.")
    return c


def _load_token() -> dict:
    if not TOKEN_FILE.exists():
        return {}
    return json.loads(TOKEN_FILE.read_text(encoding="utf-8"))


def _save_token(tok: dict) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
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
        "token_file": str(TOKEN_FILE),
        "scopes": tok.get("scope", "").split() if tok.get("scope") else [],
    }


def _send(req: urllib.request.Request) -> dict:
    try:
        with urllib.request.urlopen(req, timeout=30, context=_SSL) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:600]
        if e.code == 400 and "invalid_grant" in detail:
            raise GDocError(
                "Google 인증 토큰이 만료됐거나 취소됐습니다. `python3 tools/gdoc_tool.py auth`로 다시 승인해 주세요."
            ) from None
        if e.code == 403 and ("SERVICE_DISABLED" in detail or "has not been used in project" in detail):
            raise GDocError(
                "GCP 프로젝트에서 Google Sheets API 또는 Google Docs API가 아직 켜져 있지 않습니다. "
                f"Google Cloud Console에서 해당 API를 활성화해 주세요.\n상세: {detail}"
            ) from None
        raise GDocError(f"Google API 오류 {e.code}: {detail}") from None
    except urllib.error.URLError as e:
        raise GDocError(f"Google API에 연결하지 못했습니다: {e.reason}") from None
    return json.loads(raw) if raw else {}


def _post_form(url: str, form: dict) -> dict:
    req = urllib.request.Request(url, data=urllib.parse.urlencode(form).encode(), method="POST")
    return _send(req)


def _access_token() -> str:
    tok = _load_token()
    if not tok.get("refresh_token"):
        raise GDocError(
            "Google Sheets/Docs 인증이 아직 없습니다. 터미널에서 `python3 tools/gdoc_tool.py auth`를 1회 실행해 승인해 주세요."
        )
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


def _api(method: str, url: str, query: dict | None = None, body: dict | None = None) -> dict:
    if query:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(query)
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Bearer " + _access_token())
    if data is not None:
        req.add_header("Content-Type", "application/json; charset=utf-8")
    return _send(req)


def run_auth() -> dict:
    c = _client()
    result: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            result.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write("MAGI Google Sheets/Docs 승인이 완료되었습니다. 이 창을 닫아도 됩니다.".encode("utf-8"))

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    redirect_uri = f"http://127.0.0.1:{srv.server_port}/"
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
    url = AUTH_URL + "?" + urllib.parse.urlencode(q)
    print("아래 주소를 브라우저에서 열어 승인해 주세요:\n" + url, flush=True)
    try:
        import webbrowser
        webbrowser.open(url)
    except Exception:
        pass
    srv.timeout = 300
    srv.handle_request()
    srv.server_close()

    if result.get("state") != state:
        raise GDocError("승인 응답의 state가 맞지 않습니다. 다시 시도해 주세요.")
    if "error" in result:
        raise GDocError("승인이 거절됐습니다: " + result["error"])
    if not result.get("code"):
        raise GDocError("승인 코드를 받지 못했습니다.")

    tok = _post_form(TOKEN_URL, {
        "code": result["code"],
        "client_id": c["client_id"],
        "client_secret": c.get("client_secret", ""),
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
        "code_verifier": verifier,
    })
    if not tok.get("refresh_token"):
        raise GDocError(
            "refresh_token을 받지 못했습니다. Google 계정의 '서드파티 앱 연결'에서 기존 앱을 제거한 뒤 다시 승인해 주세요."
        )
    tok["expires_at"] = time.time() + int(tok.get("expires_in", 3600)) - 60
    _save_token(tok)
    return status()


# ── Google Sheets ────────────────────────────────────────

def sheet_info(doc_ref: str) -> dict:
    sid = extract_id(doc_ref)
    res = _api("GET", f"{SHEETS_API}/{sid}", {"fields": "properties.title,sheets.properties"})
    sheets = []
    for s in res.get("sheets", []):
        p = s.get("properties", {})
        grid = p.get("gridProperties", {})
        sheets.append({
            "sheetId": p.get("sheetId"),
            "title": p.get("title"),
            "rows": grid.get("rowCount"),
            "cols": grid.get("columnCount"),
        })
    return {"spreadsheetId": sid, "title": (res.get("properties") or {}).get("title", ""), "sheets": sheets}


def sheet_read(doc_ref: str, rng: str) -> dict:
    sid = extract_id(doc_ref)
    enc = urllib.parse.quote(rng, safe="")
    res = _api("GET", f"{SHEETS_API}/{sid}/values/{enc}")
    return {"range": res.get("range", rng), "values": res.get("values", [])}


def sheet_find(doc_ref: str, sheet_name: str, query: str, case_sensitive: bool = False) -> dict:
    data = sheet_read(doc_ref, sheet_name)
    rows = data.get("values", [])
    needle = query if case_sensitive else query.lower()
    matches = []
    for idx, row in enumerate(rows, start=1):
        hit = any((needle in str(cell)) if case_sensitive else (needle in str(cell).lower()) for cell in row)
        if hit:
            matches.append({"row": idx, "values": row})
    return {"sheet": sheet_name, "query": query, "count": len(matches), "matches": matches}


def _parse_values(raw_json: str | None, use_stdin: bool) -> list[list]:
    text = sys.stdin.read() if use_stdin else (raw_json or "")
    if not text.strip():
        raise GDocError("쓸 값(JSON 2차원 배열)이 비어 있습니다.")
    try:
        vals = json.loads(text)
    except json.JSONDecodeError as e:
        raise GDocError(f"JSON 파싱 실패: {e}") from None
    if not isinstance(vals, list) or not all(isinstance(r, list) for r in vals):
        raise GDocError('값은 JSON 2차원 배열이어야 합니다. 예: [["셀1", "셀2"]]')
    return vals


def sheet_write(doc_ref: str, rng: str, values: list[list], raw_mode: bool = False) -> dict:
    sid = extract_id(doc_ref)
    enc = urllib.parse.quote(rng, safe="")
    opt = "RAW" if raw_mode else "USER_ENTERED"
    return _api(
        "PUT",
        f"{SHEETS_API}/{sid}/values/{enc}",
        {"valueInputOption": opt},
        {"range": rng, "majorDimension": "ROWS", "values": values},
    )


def sheet_append(doc_ref: str, rng: str, values: list[list], raw_mode: bool = False) -> dict:
    sid = extract_id(doc_ref)
    enc = urllib.parse.quote(rng, safe="")
    opt = "RAW" if raw_mode else "USER_ENTERED"
    return _api(
        "POST",
        f"{SHEETS_API}/{sid}/values/{enc}:append",
        {"valueInputOption": opt, "insertDataOption": "INSERT_ROWS"},
        {"range": rng, "majorDimension": "ROWS", "values": values},
    )


# ── Google Docs ──────────────────────────────────────────

def _extract_doc_text(elements: list[dict]) -> str:
    parts: list[str] = []
    for el in elements or []:
        if "paragraph" in el:
            line = "".join(
                (pe.get("textRun") or {}).get("content", "")
                for pe in el["paragraph"].get("elements", [])
            )
            parts.append(line)
        elif "table" in el:
            for row in el["table"].get("tableRows", []):
                cells = [
                    _extract_doc_text(cell.get("content", [])).strip().replace("\n", " ")
                    for cell in row.get("tableCells", [])
                ]
                parts.append("\t".join(cells) + "\n")
    return "".join(parts)


def doc_read(doc_ref: str) -> dict:
    did = extract_id(doc_ref)
    res = _api("GET", f"{DOCS_API}/{did}")
    body = (res.get("body") or {}).get("content", [])
    end_index = max((el.get("endIndex", 1) for el in body), default=1)
    return {
        "documentId": did,
        "title": res.get("title", ""),
        "endIndex": end_index,
        "text": _extract_doc_text(body),
    }


def doc_replace(doc_ref: str, find_text: str, replace_text: str, match_case: bool = False) -> dict:
    did = extract_id(doc_ref)
    body = {
        "requests": [{
            "replaceAllText": {
                "containsText": {"text": find_text, "matchCase": match_case},
                "replaceText": replace_text,
            }
        }]
    }
    res = _api("POST", f"{DOCS_API}/{did}:batchUpdate", body=body)
    replies = res.get("replies") or [{}]
    changed = (replies[0].get("replaceAllText") or {}).get("occurrencesChanged", 0)
    return {"documentId": did, "occurrencesChanged": changed}


def doc_append(doc_ref: str, text: str) -> dict:
    did = extract_id(doc_ref)
    info = doc_read(did)
    insert_at = max(1, info["endIndex"] - 1)
    body = {
        "requests": [{
            "insertText": {
                "location": {"index": insert_at},
                "text": text,
            }
        }]
    }
    _api("POST", f"{DOCS_API}/{did}:batchUpdate", body=body)
    return {"documentId": did, "insertedAt": insert_at, "length": len(text)}


# ── CLI ──────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="MAGI 공용 Google Sheets / Docs API 도구")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="인증 상태 확인")
    sub.add_parser("auth", help="브라우저에서 Google Sheets/Docs 권한 승인")

    sp = sub.add_parser("sheet", help="Google Sheets 조회·수정")
    ss = sp.add_subparsers(dest="action", required=True)

    s_info = ss.add_parser("info", help="문서 제목과 탭 목록 조회")
    s_info.add_argument("target", help="스프레드시트 ID 또는 URL")

    s_read = ss.add_parser("read", help="지정 범위 읽기")
    s_read.add_argument("target", help="스프레드시트 ID 또는 URL")
    s_read.add_argument("range", help="범위 (예: Item!A1:F20)")
    s_read.add_argument("--tsv", action="store_true", help="탭 구분 텍스트로 출력")

    s_find = ss.add_parser("find", help="특정 탭에서 텍스트가 포함된 행 검색")
    s_find.add_argument("target", help="스프레드시트 ID 또는 URL")
    s_find.add_argument("sheet_name", help="탭 이름")
    s_find.add_argument("query", help="검색어")
    s_find.add_argument("--case-sensitive", action="store_true")

    for act in ("write", "append"):
        s_w = ss.add_parser(act, help="셀 값 쓰기" if act == "write" else "행 추가")
        s_w.add_argument("target", help="스프레드시트 ID 또는 URL")
        s_w.add_argument("range", help="범위 (예: Item!C299:D299)")
        s_w.add_argument("values", nargs="?", help='JSON 2차원 배열 (예: [["값1","값2"]])')
        s_w.add_argument("--stdin", action="store_true", help="표준입력에서 JSON 2차원 배열 읽기")
        s_w.add_argument("--raw", action="store_true", help="수식 해석 없이 원문 그대로 입력")

    dp = sub.add_parser("doc", help="Google Docs 조회·수정")
    ds = dp.add_subparsers(dest="action", required=True)

    d_read = ds.add_parser("read", help="문서 본문 읽기")
    d_read.add_argument("target", help="문서 ID 또는 URL")

    d_rep = ds.add_parser("replace", help="문서 내 텍스트 치환")
    d_rep.add_argument("target", help="문서 ID 또는 URL")
    d_rep.add_argument("find", help="찾을 문구")
    d_rep.add_argument("replace", help="바꿀 문구")
    d_rep.add_argument("--match-case", action="store_true")

    d_app = ds.add_parser("append", help="문서 끝에 텍스트 추가")
    d_app.add_argument("target", help="문서 ID 또는 URL")
    d_app.add_argument("text", nargs="?", help="추가할 텍스트")
    d_app.add_argument("--stdin", action="store_true", help="표준입력에서 텍스트 읽기")

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "status":
            print(json.dumps(status(), ensure_ascii=False, indent=2))
        elif args.cmd == "auth":
            print(json.dumps(run_auth(), ensure_ascii=False, indent=2))
        elif args.cmd == "sheet":
            if args.action == "info":
                print(json.dumps(sheet_info(args.target), ensure_ascii=False, indent=2))
            elif args.action == "read":
                res = sheet_read(args.target, args.range)
                if args.tsv:
                    for row in res.get("values", []):
                        print("\t".join(str(c) for c in row))
                else:
                    print(json.dumps(res, ensure_ascii=False, indent=2))
            elif args.action == "find":
                res = sheet_find(args.target, args.sheet_name, args.query, args.case_sensitive)
                print(json.dumps(res, ensure_ascii=False, indent=2))
            elif args.action == "write":
                vals = _parse_values(args.values, args.stdin)
                print(json.dumps(sheet_write(args.target, args.range, vals, args.raw), ensure_ascii=False, indent=2))
            elif args.action == "append":
                vals = _parse_values(args.values, args.stdin)
                print(json.dumps(sheet_append(args.target, args.range, vals, args.raw), ensure_ascii=False, indent=2))
        elif args.cmd == "doc":
            if args.action == "read":
                print(json.dumps(doc_read(args.target), ensure_ascii=False, indent=2))
            elif args.action == "replace":
                print(json.dumps(doc_replace(args.target, args.find, args.replace, args.match_case), ensure_ascii=False, indent=2))
            elif args.action == "append":
                txt = sys.stdin.read() if args.stdin else (args.text or "")
                if not txt:
                    raise GDocError("추가할 텍스트가 비어 있습니다.")
                print(json.dumps(doc_append(args.target, txt), ensure_ascii=False, indent=2))
        return 0
    except GDocError as e:
        print(f"오류: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

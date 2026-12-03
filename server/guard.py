#!/usr/bin/env python3
"""MAGI 작업 가드 — AI가 도구를 쓰기 직전에 불려서, 사용자 승인이 필요한 동작만 막는다.

기본은 모두 허용이고, 아래 다섯 가지만 승인 전에 막는다.
  delete     파일·에셋 삭제 (rm, git rm, git clean, find -delete, Unity MCP 삭제 동작 등)
  play       Unity Play Mode 진입, PlayMode 테스트
  push       git push 등 원격 저장소 변경
  pkg        외부 패키지 설치·외부 스크립트 실행 (npm/pip/brew install, curl | sh)
  ext_write  프로젝트·MAGI 폴더 밖 파일 쓰기

또한 헌장 규칙("git 커밋은 허브가 한다")에 따라, AI가 직접 `git commit`을 실행하거나
허브 전용 `/api/magi/commit` API를 호출하는 동작은 승인 대상이 아닌 금지 동작으로 항상 막는다.

승인되면 허브가 MAGI_APPROVE 환경변수(쉼표로 구분한 종류)를 붙여 부르므로 그 종류는 통과시킨다.
허용 폴더는 MAGI_ROOTS 환경변수(os.pathsep으로 구분)로 받는다.

입력 형식
  Claude Code PreToolUse:  {"tool_name", "tool_input"}  → 막을 때 종료 코드 2 + stderr 이유
  Antigravity PreToolUse:  {"toolCall": {"name", "args"}} → stdout {"decision": "deny", "reason"}
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile

SEP = r"(?:^|[;&|`(\n]|&&|\|\|)\s*(?:sudo\s+)?"
DELETE_CMD = re.compile(
    SEP + r"(?:rm|rmdir|unlink|trash|srm|shred)(?:\s|$)"
    r"|\bgit\s+(?:rm|clean)\b"
    r"|\bfind\s[^;|&]*\s-delete\b|\bfind\s[^;|&]*-exec\s+rm\b"
    r"|\bos\.(?:remove|unlink|rmdir)\(|\bshutil\.rmtree\(|\.unlink\(|File\.Delete\(|Directory\.Delete\(|AssetDatabase\.DeleteAsset\(",
)
PUSH_CMD = re.compile(r"\bgit\s+push\b|\bgh\s+(?:pr\s+(?:create|merge)|release\s+create|repo\s+(?:create|delete))\b")
FORBID_COMMIT_CMD = re.compile(
    r"\bgit(?:\s+(?:-[cC]\s+(?:\"[^\"]*\"|'[^']*'|\S+)|--[a-z0-9-]+(?:=\S+)?|-[a-zA-Z0-9]+))*\s+commit(?:\s|$)"
    r"|/api/magi/commit(?:-token)?(?:\b|/|$)"
)
PKG_CMD = re.compile(
    r"\b(?:npm|pnpm|yarn|bun)\s+(?:i|install|add)\b|\bnpx\s|\bpip3?\s+install\b|\bpython3?\s+-m\s+pip\s+install\b"
    r"|\bbrew\s+install\b|\bgem\s+install\b|\bcargo\s+install\b|\bgo\s+install\b|\bdotnet\s+tool\s+install\b"
    r"|\b(?:curl|wget)\s[^|]*\|\s*(?:ba|z)?sh\b",
)
PLAY_WORDS = re.compile(r"\b(play|enter_?play_?mode|start_?play|playmode)\b", re.IGNORECASE)
WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit", "write_to_file", "replace_file_content",
               "multi_replace_file_content", "write_file", "edit_file"}
SHELL_TOOLS = {"Bash", "run_command", "shell", "exec_command"}


def roots() -> list[str]:
    out = [os.path.normcase(os.path.realpath(p)) for p in os.environ.get("MAGI_ROOTS", "").split(os.pathsep) if p]
    tmp = os.path.normcase(os.path.realpath(tempfile.gettempdir()))
    if tmp not in out:
        out.append(tmp)
    return out


def outside(path: str) -> bool:
    if not path:
        return False
    p = os.path.normcase(os.path.realpath(os.path.expanduser(path)))
    return not any(p == r or p.startswith(r + os.sep) for r in roots())


def denied_roots() -> list[str]:
    """MAGI_DENY: 승인과 상관없이 절대 고치지 못하는 폴더(제안서 작업자에게 MAGI 허브 폴더)."""
    return [os.path.normcase(os.path.realpath(p)) for p in os.environ.get("MAGI_DENY", "").split(os.pathsep) if p]


def in_denied(path: str) -> bool:
    if not path:
        return False
    p = os.path.normcase(os.path.realpath(os.path.expanduser(path)))
    return any(p == r or p.startswith(r + os.sep) for r in denied_roots())


SHELL_WRITE = re.compile(r">|\b(?:rm|rmdir|mv|cp|tee|touch|truncate|sed\s+-i|perl\s+-i|chmod|ln)\b|\.write|open\(")


def classify(tool: str, inp: dict) -> tuple[str, str] | None:
    """승인이 필요한 동작이면 (종류, 무엇을)."""
    text = json.dumps(inp, ensure_ascii=False)
    deny = denied_roots()
    if deny:
        if tool in WRITE_TOOLS:
            path = str(inp.get("file_path") or inp.get("notebook_path") or inp.get("TargetFile") or inp.get("path") or "")
            if in_denied(path):
                return "forbid_hub", path
        if tool in SHELL_TOOLS:
            cmd = str(inp.get("command") or inp.get("CommandLine") or inp.get("cmd") or "")
            if any(r in cmd for r in deny) and SHELL_WRITE.search(cmd):
                return "forbid_hub", cmd
    if tool in SHELL_TOOLS:
        cmd = str(inp.get("command") or inp.get("CommandLine") or inp.get("cmd") or "")
        if FORBID_COMMIT_CMD.search(cmd):
            return "forbid_commit", cmd
        if DELETE_CMD.search(cmd):
            return "delete", cmd
        if PUSH_CMD.search(cmd):
            return "push", cmd
        if PKG_CMD.search(cmd):
            return "pkg", cmd
        if re.search(r"EditorApplication\.(isPlaying\s*=\s*true|EnterPlaymode)", cmd):
            return "play", cmd
        return None
    if tool in WRITE_TOOLS:
        path = str(inp.get("file_path") or inp.get("notebook_path") or inp.get("TargetFile") or inp.get("path") or "")
        if outside(path):
            return "ext_write", path
        return None
    if tool.startswith("mcp__") or tool.startswith("mcp_"):
        name = re.split(r"__|_mcp_", tool)[-1].lower()
        action = str(inp.get("action", "")).lower()
        if "delete" in name or action in ("delete", "remove", "destroy", "delete_asset", "remove_component"):
            return "delete", f"{name} {action}".strip()
        if name.endswith("manage_editor") and PLAY_WORDS.search(action):
            return "play", f"{name} {action}"
        if name.endswith("execute_menu_item") and re.search(r"Edit/Play", str(inp.get("menu_path", inp.get("menuPath", "")))):
            return "play", "Edit/Play"
        if name.endswith("run_tests") and re.search(r"play", str(inp.get("mode", inp.get("testMode", ""))), re.IGNORECASE):
            return "play", "PlayMode 테스트"
        if re.search(r"EditorApplication\.(isPlaying\s*=\s*true|EnterPlaymode)", text):
            return "play", name
        if re.search(r"AssetDatabase\.DeleteAsset|File\.Delete|Directory\.Delete", text):
            return "delete", name
    return None


LABEL = {"delete": "파일·에셋 삭제", "play": "Play Mode 실행", "push": "원격 저장소 변경(git push 등)",
         "pkg": "외부 패키지 설치·외부 스크립트 실행", "ext_write": "프로젝트 밖 파일 쓰기"}
WORD = {"delete": "삭제", "play": "플레이 모드", "push": "푸시", "pkg": "패키지 설치", "ext_write": "외부 쓰기"}


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return 0
    agy = "toolCall" in data
    if agy:
        call = data.get("toolCall") or {}
        tool, inp = call.get("name", ""), call.get("args") or {}
    else:
        tool = data.get("tool_name") or data.get("toolName") or ""
        inp = data.get("tool_input") or data.get("toolInput") or {}
    inp = inp if isinstance(inp, dict) else {}
    if tool == "call_mcp_tool":
        # agy는 MCP 도구를 call_mcp_tool 하나로 부른다. 실제 도구 이름과 인자를 꺼내 mcp__서버__도구 형식으로 판단한다.
        name = str(inp.get("ToolName") or inp.get("toolName") or inp.get("name") or "")
        server = str(inp.get("ServerName") or inp.get("serverName") or inp.get("server") or "mcp")
        sub = inp.get("Arguments") or inp.get("arguments") or inp.get("args") or {}
        if isinstance(sub, str):
            try:
                sub = json.loads(sub)
            except ValueError:
                sub = {"raw": sub}
        tool, inp = f"mcp__{server}__{name}", (sub if isinstance(sub, dict) else {})
    # MAGI가 부른 실행이 아니면(안티그래비티 IDE 등) 아무것도 막지 않는다.
    hit = classify(tool, inp) if os.environ.get("MAGI_ROOTS") else None
    approved = {x.strip() for x in os.environ.get("MAGI_APPROVE", "").split(",") if x.strip()}
    log = os.environ.get("MAGI_GUARD_LOG")
    if log:
        try:
            with open(log, "a", encoding="utf-8") as f:
                f.write(json.dumps({"tool": tool, "hit": hit, "approved": sorted(approved)}, ensure_ascii=False) + "\n")
        except OSError:
            pass
    if hit and hit[0] == "forbid_hub":
        reason = (f"제안서 작업 중에는 MAGI 허브 폴더를 고칠 수 없다(헌장 규칙). 프로젝트 파일만 고쳐라 ({hit[1][:120]}).")
        if agy:
            print(json.dumps({"decision": "deny", "reason": reason}, ensure_ascii=False))
            return 0
        print(reason, file=sys.stderr)
        return 2
    if hit and hit[0] == "forbid_commit":
        reason = (f"git 커밋은 MAGI 허브만 수행한다(헌장 규칙). 직접 git commit이나 /api/magi/commit을 호출하지 말고 "
                  f"파일 수정과 검증만 마친 뒤 보고해라 ({hit[1][:120]}).")
        if agy:
            print(json.dumps({"decision": "deny", "reason": reason}, ensure_ascii=False))
            return 0
        print(reason, file=sys.stderr)
        return 2
    if not hit or hit[0] in approved:
        if agy:
            print(json.dumps({"decision": "allow"}))
        return 0
    kind, what = hit
    reason = (f"{LABEL[kind]}는 사용자 승인이 필요해서 막혔다 ({what[:120]}). 이 동작은 하지 말고 나머지 작업을 마친 뒤, "
              f"대답 마지막에 한 줄로 '승인 요청: {WORD[kind]} — <무엇을 왜>'를 남겨라. 승인되면 허브가 다시 불러준다.")
    if agy:
        print(json.dumps({"decision": "deny", "reason": reason}, ensure_ascii=False))
        return 0
    print(reason, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())

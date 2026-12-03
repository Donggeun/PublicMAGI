#!/usr/bin/env python3
"""안티그래비티 CLI(agy) 전역 권한 규칙 설정 — MAGI용.

헤드리스(-p) 모드에서는 승인 창을 띄울 수 없어서, 미리 허용하지 않은 셸 명령은 모두 거부된다.
이 스크립트는 ~/.gemini/config/config.json 에 아래 규칙을 넣는다.

  허용: 모든 셸 명령, 모든 MCP 도구
  금지: 없음. 예전 버전이 넣은 금지 규칙(삭제·push·설치)은 지운다.
  위험 동작은 MAGI 실행 때 .agents/hooks.json의 guard.py가 막고, 승인(MAGI_APPROVE)을 받으면 통과시킨다.
  MAGI 밖(안티그래비티 IDE 등)에서는 guard.py가 아무것도 막지 않는다.

주의: 전역 설정이라 안티그래비티 IDE에도 똑같이 적용된다.

사용법
  python3 agy_permissions.py            # 확인만: 현재 설정과 바뀔 내용을 보여준다 (아무것도 안 바꿈)
  python3 agy_permissions.py --apply    # 백업을 만든 뒤 적용
  python3 agy_permissions.py --undo     # 마지막 백업으로 되돌리기
"""
from __future__ import annotations

import json
import re
import shutil
import sys
import time
from pathlib import Path

HOME = Path.home()
CONFIG = HOME / ".gemini" / "config" / "config.json"
DOCS = HOME / ".gemini" / "antigravity-cli" / "builtin"

ALLOW = ["command(*)", "mcp(*)"]
# 위험 동작(삭제·푸시·설치·Play Mode·외부 쓰기) 차단은 .agents/hooks.json → server/guard.py가 맡는다.
# 전역 deny는 MAGI_APPROVE(1회·일괄 승인)를 읽지 못해 승인해도 막으므로 두지 않는다.
DENY: list[str] = []
# 예전 버전이 넣던 규칙. --apply 하면 전역 설정에서 지운다.
LEGACY_DENY = [
    r"command(regex:(^|.*[;&|(]\s*)(sudo\s+)?(rm|rmdir|unlink|shred|trash|srm)(\s.*|$))",
    r"command(regex:.*\bgit\s+(push|clean|rm)\b.*)",
    r"command(regex:.*\bfind\s.*\s-delete\b.*)",
    r"command(regex:.*\b(npm|pnpm|yarn|bun)\s+(i|install|add)\b.*)",
    r"command(regex:.*\b(pip3?|python3?\s+-m\s+pip)\s+install\b.*)",
    r"command(regex:.*\b(brew|gem|cargo|go)\s+install\b.*)",
    r"command(regex:.*\b(curl|wget)\s.*\|\s*(ba|z)?sh\b.*)",
]
SECRET = re.compile(r"token|secret|key|password|auth|cookie", re.IGNORECASE)


def masked(obj, depth=0):
    if isinstance(obj, dict):
        return {k: ("***" if SECRET.search(k) and not isinstance(v, (dict, list)) else masked(v, depth + 1)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [masked(v, depth + 1) for v in obj]
    return obj


def show_docs() -> None:
    """설치된 agy 내장 문서에서 권한 설정 관련 줄을 찾아 보여준다 (형식 확인용)."""
    if not DOCS.exists():
        print("  (내장 문서 폴더 없음)")
        return
    hits = 0
    for f in sorted(DOCS.rglob("*.md")):
        try:
            lines = f.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for i, line in enumerate(lines):
            if re.search(r"globalPermissionGrants|permissionGrants|\"deny\"|permissions\.deny|command\(regex", line):
                print(f"  {f.relative_to(DOCS)}:{i + 1}: {line.strip()[:160]}")
                hits += 1
                if hits >= 25:
                    return
    if not hits:
        print("  (관련 줄을 찾지 못함)")


def plan(cfg: dict) -> dict:
    new = json.loads(json.dumps(cfg))
    grants = new.setdefault("userSettings", {}).setdefault("globalPermissionGrants", {})
    for k, rules in (("allow", ALLOW), ("deny", DENY)):
        cur = grants.setdefault(k, [])
        for r in rules:
            if r not in cur:
                cur.append(r)
    grants["deny"] = [r for r in grants["deny"] if r not in LEGACY_DENY]
    return new


def main() -> int:
    if "--undo" in sys.argv:
        backups = sorted(CONFIG.parent.glob("config.json.magi-backup-*"))
        if not backups:
            print("되돌릴 백업이 없습니다.")
            return 1
        shutil.copy2(backups[-1], CONFIG)
        print(f"되돌렸습니다: {backups[-1].name} → config.json")
        return 0

    if not CONFIG.exists():
        print(f"설정 파일이 없습니다: {CONFIG}")
        return 1
    try:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8") or "{}")
    except ValueError as e:
        print(f"config.json을 읽지 못했습니다 (JSON 형식 오류): {e}")
        return 1

    print("== 현재 config.json (민감해 보이는 값은 *** 처리) ==")
    print(json.dumps(masked(cfg), ensure_ascii=False, indent=2)[:4000])
    print("\n== agy 내장 문서의 권한 설정 관련 줄 ==")
    show_docs()

    new = plan(cfg)
    print("\n== 적용 후 userSettings.globalPermissionGrants ==")
    print(json.dumps(new["userSettings"]["globalPermissionGrants"], ensure_ascii=False, indent=2))

    if "--apply" not in sys.argv:
        print("\n확인만 했습니다. 적용하려면: python3 " + sys.argv[0] + " --apply")
        return 0
    backup = CONFIG.with_name(f"config.json.magi-backup-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(CONFIG, backup)
    CONFIG.write_text(json.dumps(new, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n적용했습니다. 백업: {backup}")
    print("되돌리기: python3 " + sys.argv[0] + " --undo")
    return 0


if __name__ == "__main__":
    sys.exit(main())

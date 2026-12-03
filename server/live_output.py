"""CLI 출력을 소비하면서 공개 응답·도구 이름만 추출한다. 추론·인자는 노출하지 않는다."""
import json
import threading


class LiveOutput:
    def __init__(self, kind):
        self.kind = kind
        self.messages = {}
        self.blocks = {}
        self.activity = "응답 준비 중"

    def feed(self, line):
        try:
            ev = json.loads(line)
        except (ValueError, TypeError):
            return False
        if not isinstance(ev, dict):
            return False
        before = self.snapshot()
        if self.kind == "codex":
            item = ev.get("item") or {}
            typ = item.get("type")
            if ev.get("type") in ("item.started", "item.updated", "item.completed"):
                if typ == "agent_message":
                    self.messages[item.get("id", "message")] = item.get("text") or ""
                    self.activity = "응답 작성 중"
                elif typ in ("command_execution", "mcp_tool_call", "web_search", "file_change"):
                    name = {"command_execution": "셸", "web_search": "웹 검색", "file_change": "파일 변경"}.get(typ)
                    name = name or str(item.get("tool") or "MCP 도구")[:100]
                    self.activity = name + (" 완료" if ev["type"] == "item.completed" else " 실행 중")
        elif self.kind == "claude":
            typ = ev.get("type")
            if typ == "stream_event":
                event = ev.get("event") or {}
                idx = event.get("index", 0)
                if event.get("type") == "message_start":
                    self.blocks = {}
                elif event.get("type") == "content_block_start":
                    block = event.get("content_block") or {}
                    if block.get("type") == "text":
                        self.blocks[idx] = block.get("text") or ""
                    elif block.get("type") == "tool_use":
                        self.activity = str(block.get("name") or "도구")[:100] + " 실행 중"
                elif event.get("type") == "content_block_delta":
                    delta = event.get("delta") or {}
                    if delta.get("type") == "text_delta":
                        self.blocks[idx] = self.blocks.get(idx, "") + (delta.get("text") or "")
                        self.activity = "응답 작성 중"
            elif typ == "assistant":
                message = ev.get("message") or {}
                parts = message.get("content") or []
                self.messages[message.get("id", "message")] = "".join(
                    p.get("text", "") for p in parts if p.get("type") == "text")
                self.blocks = {}
                for part in parts:
                    if part.get("type") == "tool_use":
                        self.activity = str(part.get("name") or "도구")[:100] + " 실행 중"
        return before != self.snapshot()

    def snapshot(self):
        text = "\n\n".join(t for t in self.messages.values() if t)
        partial = "".join(self.blocks[k] for k in sorted(self.blocks))
        if partial:
            text += ("\n\n" if text else "") + partial
        return {"text": text[-64000:], "activity": self.activity}


class PipeCapture:
    """stdout/stderr를 동시에 비워 교착을 피하고 기존 최종 파서용 원문을 보존한다."""
    def __init__(self, proc, stdin_text, on_line):
        self.stdout = []
        self.stderr = []
        self.readers = []

        def read(pipe, parts, callback=None):
            try:
                for line in pipe:
                    parts.append(line)
                    if callback:
                        try:
                            callback(line)
                        except Exception:
                            # CLI 버전별로 모르는 이벤트가 와도 파이프 소비는 계속한다.
                            pass
            finally:
                pipe.close()

        for pipe, parts, callback in ((proc.stdout, self.stdout, on_line), (proc.stderr, self.stderr, None)):
            t = threading.Thread(target=read, args=(pipe, parts, callback), daemon=True)
            t.start()
            self.readers.append(t)

        def write():
            try:
                proc.stdin.write(stdin_text)
                proc.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
            finally:
                try:
                    proc.stdin.close()
                except (BrokenPipeError, OSError):
                    pass   # 중단된 CLI는 닫는 순간에도 버퍼를 받을 수 없다.

        self.writer = None
        if stdin_text is not None:
            self.writer = threading.Thread(target=write, daemon=True)
            self.writer.start()

    def result(self):
        for t in self.readers:
            t.join()
        if self.writer:
            self.writer.join()
        return "".join(self.stdout), "".join(self.stderr)

"""실제 AI 호출·운영 기록 쓰기 없이 스트림/종료/최종 파서 회귀 검증."""
import json
import io
import signal
import subprocess
import sys
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch
from types import SimpleNamespace

from live_output import LiveOutput, PipeCapture
import magi as h


class LiveOutputTest(unittest.TestCase):
    def feed(self, output, **event):
        output.feed(json.dumps(event))

    def test_codex_public_messages_and_tool_names_only(self):
        out = LiveOutput("codex")
        for typ in ("reasoning", "command_execution", "mcp_tool_call"):
            self.feed(out, type="item.started", item={"id": typ, "type": typ,
                "text": "secret", "command": "secret", "arguments": "secret", "tool": "read_file"})
        self.feed(out, type="item.completed", item={"id": "1", "type": "agent_message", "text": "첫 응답"})
        self.feed(out, type="item.updated", item={"id": "1", "type": "agent_message", "text": "첫 응답 보완"})
        self.feed(out, type="item.completed", item={"id": "2", "type": "agent_message", "text": "최종"})
        self.assertEqual(out.snapshot()["text"], "첫 응답 보완\n\n최종")
        self.assertNotIn("secret", json.dumps(out.snapshot()))

    def test_claude_partial_snapshot_dedup_and_multiple_messages(self):
        out = LiveOutput("claude")
        for text in ("안녕", "하세요"):
            self.feed(out, type="stream_event", event={"type": "content_block_delta", "index": 0,
                "delta": {"type": "text_delta", "text": text}})
        self.assertEqual(out.snapshot()["text"], "안녕하세요")
        self.feed(out, type="assistant", message={"id": "1", "content": [
            {"type": "text", "text": "안녕하세요"}, {"type": "tool_use", "name": "Read", "input": "secret"}]})
        self.feed(out, type="stream_event", event={"type": "content_block_delta", "index": 1,
            "delta": {"type": "thinking_delta", "thinking": "secret"}})
        self.assertEqual(out.snapshot(), {"text": "안녕하세요", "activity": "Read 실행 중"})
        self.feed(out, type="stream_event", event={"type": "message_start"})
        self.feed(out, type="stream_event", event={"type": "content_block_delta", "index": 0,
            "delta": {"type": "text_delta", "text": "다음"}})
        self.assertEqual(out.snapshot()["text"], "안녕하세요\n\n다음")

    def test_invalid_lines_and_preview_limit(self):
        out = LiveOutput("codex")
        for line in ("not json", "[]", "null", "{}"):
            self.assertFalse(out.feed(line))
        self.feed(out, type="item.completed", item={"type": "agent_message", "text": "가" * 70000})
        self.assertEqual(len(out.snapshot()["text"]), 64000)

    def test_capture_streams_before_exit_and_drains_stderr(self):
        event = threading.Event()
        code = ('import sys,time; print("미리보기",flush=True); '
                'sys.stderr.write("x"*200000); sys.stderr.flush(); time.sleep(.4); print(sys.stdin.read())')
        proc = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
        capture = PipeCapture(proc, "입력" * 100000, lambda line: event.set())
        try:
            self.assertTrue(event.wait(2))
            self.assertIsNone(proc.poll())
            proc.wait(timeout=5)
            stdout, stderr = capture.result()
            self.assertTrue(stdout.startswith("미리보기"))
            self.assertIn("입력" * 100000, stdout)
            self.assertEqual(len(stderr), 200000)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()

    def test_bad_callback_does_not_block_output(self):
        proc = subprocess.Popen([sys.executable, "-c", 'print("one"); print("two")'],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        capture = PipeCapture(proc, None, Mock(side_effect=ValueError("bad event")))
        proc.wait(timeout=5)
        self.assertEqual(capture.result()[0], "one\ntwo\n")

    def test_stopping_cli_while_stdin_closes_does_not_crash_writer(self):
        stdin = Mock()
        stdin.write.side_effect = BrokenPipeError()
        stdin.close.side_effect = BrokenPipeError()
        errors = []
        proc = SimpleNamespace(stdin=stdin, stdout=io.StringIO(""), stderr=io.StringIO(""))
        with patch.object(threading, "excepthook", side_effect=errors.append):
            self.assertEqual(PipeCapture(proc, "입력", lambda line: None).result(), ("", ""))
        self.assertEqual(errors, [])

    def test_final_parsers_keep_session_and_usage(self):
        claude = {"type": "result", "session_id": "sid", "result": "최종", "usage": {
            "input_tokens": 10, "cache_read_input_tokens": 20, "output_tokens": 3}}
        text = json.dumps({"type": "stream_event"}) + "\n" + json.dumps(claude)
        self.assertEqual(h.parse_cli_output("claude", text), {"sid": "sid", "text": "최종",
            "usage": {"input": 30, "cached": 20, "output": 3}})
        events = [{"type": "thread.started", "thread_id": "sid"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "최종"}},
            {"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 2}}]
        parsed = h.parse_cli_output("codex", "\n".join(map(json.dumps, events)))
        self.assertEqual((parsed["sid"], parsed["text"], parsed["usage"]["output"]), ("sid", "최종", 2))
        self.assertEqual(h.parse_cli_output("agy", '{"response":"기존","conversation_id":"g"}')["text"], "기존")


class RunnerStreamTest(unittest.TestCase):
    def call(self, code, timeout=3, watch=False, stop=False, executable="codex", resume=False):
        runner = h.Runner()
        runner.rounds["test/thread"] = {"cfg": {"codex": {"name": "코덱스", "command": [executable, "exec", "-"],
            "timeout": timeout}}, "stop": False, "watch": watch}
        events = []
        popen = subprocess.Popen
        processes = []

        def launch(*args, **kw):
            command = args[0]
            if executable == "claude":
                self.assertIn("stream-json", command)
                self.assertIn("--include-partial-messages", command)
            else:
                self.assertIn("--json", command)
            if resume:
                self.assertIn("sid", command)
            proc = popen([sys.executable, "-c", code], **kw)
            processes.append(proc)
            return proc

        def emit(ev):
            events.append(ev)
            if stop and ev.get("live") and ev["live"].get("text"):
                runner.rounds["test/thread"]["stop"] = True
                runner._kill(processes[0], getattr(signal, "SIGKILL", signal.SIGTERM))

        with ExitStack() as stack:
            for name, value in {
                "PROJECTS": {"test": {"path": str(Path(__file__).parent.parent)}},
                "resolve_prefs": lambda *a: {}, "model_args": lambda *a: [],
                "allowed_tools": lambda *a: [], "apply_tool_allow": lambda args, *a: args,
                "cli_name": lambda *a: "codex", "generated_images": lambda *a: [],
                "progress_signature": lambda *a: (),
            }.items():
                stack.enter_context(patch.object(h, name, value))
            stack.enter_context(patch.object(h.STORE, "thread", return_value={}))
            stack.enter_context(patch.object(h.BUS, "emit", side_effect=emit))
            stack.enter_context(patch.object(h.subprocess, "Popen", side_effect=launch))
            saved = stack.enter_context(patch.object(runner, "_after_session_call"))
            ctx = {"sess": {"sid": "sid"}} if resume else None
            result = runner._call_once("test/thread", "test", "codex", "prompt", sess_ctx=ctx)
            if resume:
                saved.assert_called_once()
                self.assertEqual(saved.call_args.args[-1], result[1])
        self.assertIsNone(runner.snapshot("test/thread").get("live"))
        self.assertIsNone(runner.rounds["test/thread"]["proc"])
        self.assertIsNone(events[-1]["live"])
        self.assertTrue(all(p.poll() is not None for p in processes))
        return result, events

    def test_success_and_worker_keep_final_answer(self):
        event = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "최종"}})
        for watch in (False, True):
            with self.subTest(watch=watch):
                result, events = self.call(f"import time; print({event!r}, flush=True); time.sleep(.3)", watch=watch)
                self.assertEqual(result, (True, "최종"))
                self.assertTrue(any(e.get("live", {}).get("text") == "최종" for e in events if e.get("live")))

    def test_timeout_clears_preview(self):
        result, _ = self.call("import time; time.sleep(3)", timeout=.1)
        self.assertFalse(result[0])
        self.assertIn("중단", result[1])

    def test_stop_clears_preview(self):
        event = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "중간"}})
        result, _ = self.call(f"import time; print({event!r}, flush=True); time.sleep(3)", stop=True)
        self.assertFalse(result[0])

    def test_claude_stream_result_and_resume(self):
        event = json.dumps({"type": "result", "session_id": "sid", "result": "최종", "usage": {}})
        result, _ = self.call(f"print({event!r})", executable="claude", resume=True)
        self.assertEqual(result, (True, "최종"))

    def test_codex_resume(self):
        event = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "이어서"}})
        result, _ = self.call(f"print({event!r})", resume=True)
        self.assertEqual(result, (True, "이어서"))


if __name__ == "__main__":
    unittest.main()

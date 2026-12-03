"""동시 응답의 맥락 격리·역할·중단·HTTP 전달 검증. 운영 기록과 AI는 사용하지 않는다."""
import subprocess
import sys
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

import magi as h


class ParallelTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.agents = {a: {"name": a.upper(), "command": ["codex", "exec", "-"]} for a in "abc"}
        self.messages = [{"id": "question", "role": "user", "text": "공통 질문", "ts": 0}]
        self.events = []
        self.runner = h.Runner()
        self.prefs = Mock()
        self.prefs.available.side_effect = lambda order: list(order)
        self.prefs.exhausted.return_value = False
        self.prefs.get.return_value = {}
        self.store = Mock(state={})
        self.store.all.side_effect = lambda *args: list(self.messages)
        self.store.thread.return_value = {"title": "시험"}

        def add(project, tid, msg):
            saved = {**msg, "id": str(len(self.messages)), "ts": 0}
            self.messages.append(saved)
            return saved

        self.store.add.side_effect = add
        for name, value in {
            "AGENTS": self.agents, "AGENT_IDS": list(self.agents), "PREFS": self.prefs,
            "PROJECTS": {"test": {"path": str(Path(__file__).parent.parent), "vcs": "none"}},
            "STORE": self.store, "read_charter": lambda: "헌장", "shared_context": lambda *a: "",
            "capabilities_text": lambda *a: "", "record_rule": lambda *a: "",
            "project_head": lambda *a: "", "magi_diff": lambda *a: "",
            "last_diff": lambda *a: "수정된 diff", "git_checkpoint": Mock(return_value=None),
        }.items():
            self.stack.enter_context(patch.object(h, name, value))
        self.stack.enter_context(patch.object(h.BUS, "emit", side_effect=lambda e: self.events.append(e)))
        for name in ("_extras", "_autosave_after", "_start_helps"):
            self.stack.enter_context(patch.object(self.runner, name))
        self.stack.enter_context(patch.object(self.runner, "_session_key", return_value=""))

    def run_round(self, callback, mode="parallel", total=1):
        self.runner._claim("test/thread", list(self.agents), "round")
        self.runner.rounds["test/thread"]["execution"] = "parallel" if mode == "parallel" else "sequential"
        with patch.object(self.runner, "_call", side_effect=callback):
            self.runner._run("test/thread", "test", "thread", list(self.agents), mode, total, False)

    def test_single_turn_starts_all_with_same_conversation_and_one_writer(self):
        barrier = threading.Barrier(3)
        prompts, writes = {}, {}

        def call(key, project, agent, prompt, **kw):
            prompts[agent] = prompt
            writes[agent] = self.runner._agent_write(self.runner.rounds[key], agent)
            barrier.wait(timeout=3)
            return True, f"answer-{agent}"

        self.run_round(call)
        self.assertEqual(writes, {"a": True, "b": False, "c": False})
        for prompt in prompts.values():
            self.assertIn("공통 질문", prompt)
            self.assertNotIn("answer-", prompt)
        self.assertEqual([m["agent"] for m in self.messages if m["role"] == "agent"], list("abc"))
        self.assertFalse(self.runner.busy("test/thread"))
        self.assertEqual(self.events[-2]["reason"], "done")

    def test_multi_turn_plans_together_then_edits_before_parallel_review(self):
        plans = threading.Barrier(3)
        reviews = threading.Barrier(2)
        edited = threading.Event()
        seen = []

        def call(key, project, agent, prompt, **kw):
            first = "연속 턴 1/2" in prompt
            write = self.runner._agent_write(self.runner.rounds[key], agent)
            seen.append((first, agent, write, prompt))
            if first:
                self.assertFalse(write)
                plans.wait(timeout=3)
                return True, f"plan-{agent}"
            for a in "abc":
                self.assertIn(f"plan-{a}", prompt)
            if agent == "a":
                self.assertTrue(write)
                edited.set()
                return True, "edited-result"
            self.assertTrue(edited.is_set())
            self.assertFalse(write)
            self.assertIn("edited-result", prompt)
            self.assertNotIn("review-", prompt)
            reviews.wait(timeout=3)
            return True, f"review-{agent}"

        self.run_round(call, total=2)
        self.assertEqual(len(seen), 6)
        self.assertFalse(any(m.get("error") for m in self.messages))
        self.assertEqual(h.git_checkpoint.call_count, 2)

    def test_sequential_preserves_chained_context(self):
        seen = []

        def call(key, project, agent, prompt, **kw):
            for prev in seen:
                self.assertIn(f"answer-{prev}", prompt)
            seen.append(agent)
            return True, f"answer-{agent}"

        self.run_round(call, mode="all")
        self.assertEqual(seen, list("abc"))

    def test_parallel_call_exception_does_not_lose_other_answers(self):
        def call(key, project, agent, *args, **kw):
            if agent == "b":
                raise ValueError("실패 시험")
            return True, agent

        self.run_round(call)
        self.assertEqual([m["agent"] for m in self.messages if m["role"] == "agent"], ["a", "c"])
        self.assertTrue(any(m.get("error") and m["agent"] == "b" for m in self.messages))

    def test_turn_request_keeps_parallel_mode(self):
        self.run_round(lambda *args, **kw: (True, "턴 요청: 2 — 추가 작업"))
        card = next(m["approval"] for m in self.messages if m.get("approval"))
        self.assertEqual(card["execution"], "parallel")
        self.assertEqual(card["order"], list("abc"))

    def test_snapshot_and_stop_track_all_real_cli_processes(self):
        ready = threading.Event()
        processes = []
        launch = subprocess.Popen
        self.stack.enter_context(patch.object(h, "resolve_prefs", return_value={}))
        self.stack.enter_context(patch.object(h, "model_args", return_value=[]))
        self.stack.enter_context(patch.object(h, "allowed_tools", return_value=[]))
        self.stack.enter_context(patch.object(h, "apply_tool_allow", side_effect=lambda args, *a: args))
        self.stack.enter_context(patch.object(h, "cli_name", return_value="codex"))
        self.stack.enter_context(patch.object(h, "generated_images", return_value=[]))

        def popen(*args, **kw):
            code = ('import json,time,sys; sys.stdin.read(); '
                    'print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"준비"}}),flush=True); '
                    'time.sleep(10)')
            proc = launch([sys.executable, "-c", code], **kw)
            processes.append(proc)
            return proc

        def emit(ev):
            self.events.append(ev)
            snap = self.runner.snapshot("test/thread")
            if snap and len(snap.get("lives", {})) == 3 and all(v.get("text") for v in snap["lives"].values()):
                ready.set()

        self.stack.enter_context(patch.object(h.subprocess, "Popen", side_effect=popen))
        self.stack.enter_context(patch.object(h.BUS, "emit", side_effect=emit))
        self.runner._claim("test/thread", list(self.agents), "round")
        self.runner.rounds["test/thread"]["execution"] = "parallel"
        with patch.object(self.runner, "_call", side_effect=self.runner._call_once):
            worker = threading.Thread(target=self.runner._run,
                args=("test/thread", "test", "thread", list(self.agents), "parallel", 1, False))
            worker.start()
            try:
                self.assertTrue(ready.wait(4))
                snap = self.runner.snapshot("test/thread")
                self.assertEqual(set(snap["active"]), set("abc"))
                self.assertEqual(set(snap["lives"]), set("abc"))
                self.assertTrue(self.runner.stop_and_wait("test/thread", timeout=4))
            finally:
                self.runner.stop("test/thread")
                for proc in processes:
                    if proc.poll() is None:
                        self.runner._kill(proc)
                worker.join(timeout=5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(processes), 3)
        self.assertTrue(all(p.poll() is not None for p in processes))
        self.assertFalse(any(m["role"] == "agent" for m in self.messages))

    def request(self, body, path="/api/send"):
        handler = h.Handler.__new__(h.Handler)
        handler.path = path
        handler._allowed = lambda: True
        handler._body = lambda: {"project": "test", "thread": "thread", "text": "새 질문", **body}
        handler._json = Mock()
        runner = Mock()
        runner.busy.return_value = False
        with patch.object(h, "RUNNER", runner), patch.object(h, "resolve_order", return_value=body.get("targets", list("abc"))), \
                patch.object(h, "approval_decided", return_value=False):
            handler.do_POST()
        return handler._json.call_args.args, runner

    def test_send_defaults_to_sequential_and_accepts_parallel(self):
        for execution, expected in ((None, "all"), ("parallel", "parallel")):
            with self.subTest(execution=execution):
                body = {} if execution is None else {"execution": execution}
                result, runner = self.request(body)
                self.assertEqual(result[0], 200)
                self.assertEqual(runner.start.call_args.args[3], expected)

    def test_send_rejects_unknown_mode_and_single_agent_stays_single(self):
        result, runner = self.request({"execution": "unknown"})
        self.assertEqual(result[0], 400)
        runner.start.assert_not_called()
        result, runner = self.request({"execution": "parallel", "targets": ["a"]})
        self.assertEqual(result[0], 200)
        self.assertEqual(runner.start.call_args.args[3], "single")

    def test_approved_turn_request_keeps_parallel_execution(self):
        self.messages.append({"id": "approval", "role": "system", "text": "요청", "approval": {
            "kind": "turns", "n": 2, "detail": "계속", "order": list("abc"), "executor": "a", "execution": "parallel"}})
        result, runner = self.request({"message": "approval", "decision": "once"}, path="/api/approve")
        self.assertEqual(result[0], 200)
        self.assertEqual(runner.start.call_args.args[3:5], ("parallel", 2))


if __name__ == "__main__":
    unittest.main()

"""참여 AI 제한 회귀 검증. 실제 파일·AI·실행 중인 허브는 변경하지 않는다."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import proposals as p


class ParticipantsTest(unittest.TestCase):
    def setUp(self):
        names = {"claude": "클로드", "codex": "코덱스", "gemini": "제미나이"}
        aliases = {**{a: a for a in names}, **{n: a for a, n in names.items()}}
        self.hub = SimpleNamespace(
            AGENT_IDS=list(names), AGENTS={a: {"name": n} for a, n in names.items()},
            agent_by_word=lambda w: aliases.get(w), BUS=Mock(), RUNNER=Mock())
        self.hub.RUNNER.busy.return_value = False
        self.patch = patch.object(p, "H", self.hub)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.text = ("# 시험\n상태: 초안\nPM: 클로드\n참여 AI: 코덱스\n"
                     "## 체크리스트\n### 작업 → BP1\n"
                     "- [ ] [A1] 구현 — 담당: 클로드 · 파일: app.py · 검증: 동작 확인\n")

    def api(self, body, run=None, text=None):
        path = Mock()
        path.read_text.return_value = text or self.text
        path.stat.return_value.st_mtime = 100
        with patch.object(p, "prop_path", return_value=path), \
                patch.object(p, "load_run", return_value=run), \
                patch.object(p, "write_text") as write, \
                patch.object(p, "save_run") as save, patch.object(p, "log_line"):
            result = p.handle("test", {"id": "P-001", **body})
        return result[0], write, save

    def test_legacy_defaults_to_all(self):
        self.assertEqual(p.parse("# 기존\n")["participants"], self.hub.AGENT_IDS)

    def test_invalid_and_empty_headers_fail_closed(self):
        for value in ("", "unknown", "코덱스, unknown"):
            with self.subTest(value=value):
                doc = p.parse(f"# 시험\n참여 AI: {value}\n")
                self.assertEqual(doc["participants"], [])
                self.assertTrue(doc["errors"])

    def test_aliases_and_duplicates(self):
        self.assertEqual(p.parse_participants("Codex".lower() + ", 코덱스 / 제미나이")[0],
                         ["codex", "gemini"])

    def test_pm_cannot_escape_selected_pool(self):
        with patch.object(p, "available", return_value=self.hub.AGENT_IDS), \
                patch.object(p, "score_counts", return_value={"claude": 100}):
            self.assertEqual(p.choose_pm("test", p.parse(self.text))[0], "codex")

    def test_exhausted_selected_ai_has_no_fallback(self):
        with patch.object(p, "available", return_value=["claude", "gemini"]):
            self.assertIsNone(p.choose_pm("test", p.parse(self.text))[0])

    def test_api_rejects_empty_or_unknown_selection(self):
        for selected in ([], ["unknown"], "codex", [None]):
            code, write, _ = self.api({"action": "set_participants", "participants": selected})
            self.assertEqual(code, 400)
            write.assert_not_called()

    def test_api_persists_selection_and_resets_excluded_pm(self):
        code, write, _ = self.api({"action": "set_participants", "participants": ["gemini"]})
        self.assertEqual(code, 200)
        doc = p.parse(write.call_args.args[2])
        self.assertEqual(doc["participants"], ["gemini"])
        self.assertEqual(doc["header"]["PM"], "자동")

    def test_running_change_blocked_in_api_and_raw_editor(self):
        for body in ({"action": "set_participants", "participants": ["gemini"]},
                     {"action": "save", "text": self.text.replace("참여 AI: 코덱스", "참여 AI: 제미나이")}):
            code, write, save = self.api(body, {"status": "running"})
            self.assertEqual(code, 409)
            write.assert_not_called()
            save.assert_not_called()

    def test_paused_busy_worker_blocks_change(self):
        self.hub.RUNNER.busy.return_value = True
        code, write, _ = self.api({"action": "set_participants", "participants": ["gemini"]},
                                  {"status": "paused", "jobs": {"codex": {"room": "worker"}}})
        self.assertEqual(code, 409)
        write.assert_not_called()

    def test_paused_change_discards_previous_review_and_jobs(self):
        run = {"status": "paused", "phase": "vote", "pm": "codex",
               "jobs": {"codex": {"room": "worker"}}, "votes": {"codex": {"yes": True}}}
        code, _, save = self.api({"action": "set_participants", "participants": ["gemini"]}, run)
        self.assertEqual(code, 200)
        self.assertEqual(run["jobs"], {})
        self.assertEqual(run["votes"], {})
        self.assertIsNone(run["pm"])
        self.assertEqual(run["phase"], "work")
        save.assert_called_once()

    def test_stale_raw_editor_cannot_reset_run(self):
        run = {"status": "paused", "phase": "vote"}
        code, write, save = self.api({"action": "save", "mtime": 99,
                                    "text": self.text.replace("참여 AI: 코덱스", "참여 AI: 제미나이")}, run)
        self.assertEqual(code, 409)
        write.assert_not_called()
        save.assert_not_called()

    def test_excluded_pm_rejected(self):
        code, write, _ = self.api({"action": "set_pm", "pm": "gemini"})
        self.assertEqual(code, 400)
        write.assert_not_called()

    def test_dispatch_refuses_excluded_agent(self):
        with patch.object(p, "read_text", return_value=self.text), patch.object(p, "room") as room:
            self.assertFalse(p.dispatch("test", "P-001", {}, "claude", "review", "시험"))
            room.assert_not_called()

    def test_engine_passes_only_selected_ai_to_each_phase(self):
        doc = p.parse(self.text)
        for phase in ("work", "review", "vote"):
            with patch.object(p, "available", return_value=self.hub.AGENT_IDS), \
                    patch.object(p, "do_" + phase) as handler:
                p.decide("test", "P-001", {"phase": phase, "bp": "BP1"}, doc)
                self.assertEqual(handler.call_args.args[-1], ["codex"])

    def test_remaining_work_reassigned_to_single_participant(self):
        doc = p.parse(self.text)
        with patch.object(p, "read_text", return_value=self.text), \
                patch.object(p, "write_text") as write, patch.object(p, "log_line"):
            p.do_work("test", "P-001", {"jobs": {}}, doc, doc["sections"][0], ["codex"])
            self.assertEqual(p.parse(write.call_args.args[2])["items"][0]["owner_id"], "codex")

    def test_single_participant_review_can_finish(self):
        doc = p.parse(self.text.replace("[ ]", "[x]"))
        run = {"pm": "codex", "reviewed": ["codex"], "lap_fixes": [], "lap": 1}
        with patch.object(p, "pass_bp") as passed:
            p.do_review("test", "P-001", run, doc, doc["sections"][0], ["codex"])
            passed.assert_called_once()

    def test_vote_ignores_excluded_votes(self):
        doc = p.parse(self.text)
        run = {"votes": {"codex": {"yes": True}, "claude": {"yes": False}, "gemini": {"yes": False}}}
        with patch.object(p, "pass_bp") as passed, patch.object(p, "pause") as paused:
            p.do_vote("test", "P-001", run, doc, doc["sections"][0], ["codex"])
            passed.assert_called_once()
            paused.assert_not_called()


if __name__ == "__main__":
    unittest.main()

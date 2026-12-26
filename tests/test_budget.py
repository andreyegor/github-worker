"""Check BB counter selection, configuration and worker stop conditions offline."""
import io
import json
import subprocess
from contextlib import redirect_stdout
from unittest.mock import patch

from tests.support import EXAMPLE, REPO, OfflineCase, settings, worker

budget = worker.budget


def snapshot(seq, total, cached=0, turn="main"):
    usage = {"totalTokens": total, "cachedInputTokens": cached, "reasoningOutputTokens": 100}
    return {"type": "thread/tokenUsage/updated", "seq": seq, "scope": {"turnId": turn},
            "data": {"tokenUsage": {"total": usage}}}


class Budget(OfflineCase):
    def setUp(self):
        super().setUp()
        self.config = settings.load(EXAMPLE)
        self.rules = self.config["budget"]
        self.window = {"kind": "weekly", "usedPercent": 69.9}
        self.provider = {"status": "ok", "windows": [self.window]}
        self.events = [snapshot(1, 100)]
        self.replace(budget, "query", self.query)

    def query(self, config, *args):
        if args[0] == "settings":
            return {"codex": self.provider}
        self.assertEqual(args, ("thread", "log", "thr_test", "--all"))
        return self.events

    def test_latest_main_total_across_turns_without_double_counting(self):
        self.events = [snapshot(10, 600000, 100001), snapshot(2, 400000, turn="old"),
                       {"type": "turn/started", "scope": {"turnId": "child"}, "data": {"parentToolCallId": "tool"}},
                       snapshot(12, 100, turn="child")]
        result = budget.tokens(self.config, "thr_test")
        self.assertEqual(result["used"], 499999)
        self.assertFalse(result["blocked"])
        self.events.append(snapshot(13, 600000, 100000))
        self.assertEqual(budget.tokens(self.config, "thr_test")["status"], "limit")
        self.rules["tokens"]["include_cached_input"] = True
        self.assertEqual(budget.tokens(self.config, "thr_test")["used"], 600000)

    def test_configured_window_and_threshold(self):
        self.provider["windows"].insert(0, {"kind": "short", "usedPercent": 100})
        self.assertFalse(budget.subscription(self.config)["blocked"])
        self.rules["subscription"]["window"] = "short"
        self.assertTrue(budget.subscription(self.config)["blocked"])
        self.rules["subscription"].update(window="weekly", max_used_percent=60)
        self.assertTrue(budget.subscription(self.config)["blocked"])

    def test_missing_and_invalid_usage_pauses_by_default(self):
        for events in ([], [snapshot(1, 10, 11)], [snapshot(1, None)], [snapshot(1, 50, None)]):
            self.events = events
            self.assertTrue(budget.tokens(self.config, "thr_test")["blocked"])
        for change in ({"usedPercent": None}, {"usedPercent": False}, {"usedPercent": -1},
                       {"usedPercent": 101}, {"kind": "other"}, {"resetsAt": "2000-01-01T00:00:00Z"}):
            with patch.dict(self.window, change):
                result = budget.subscription(self.config)
                self.assertEqual(result["status"], "unavailable")
                self.assertTrue(result["blocked"])
        self.provider["status"] = "error"
        self.assertTrue(budget.subscription(self.config)["blocked"])
        self.rules["on_unavailable"] = "allow"
        self.assertFalse(budget.subscription(self.config)["blocked"])
        self.assertFalse(budget.tokens(self.config, "thr_test")["blocked"])

    def test_bb_timeout_and_disabled_limits(self):
        with patch.object(budget, "query", side_effect=subprocess.TimeoutExpired("bb", 1)) as query:
            self.assertTrue(budget.subscription(self.config)["blocked"])
            self.assertTrue(budget.tokens(self.config, "thr_test")["blocked"])
            query.reset_mock()
            self.rules["subscription"]["enabled"] = False
            self.rules["tokens"]["enabled"] = False
            self.assertFalse(budget.subscription(self.config)["blocked"])
            self.assertFalse(budget.tokens(self.config, "thr_test")["blocked"])
            query.assert_not_called()

    def test_bad_config_rejected(self):
        path = self.temporary_folder() / "config.json"
        for section, key, value in (("tokens", "limit", 0), ("tokens", "enabled", 1),
                                    ("tokens", "include_cached_input", "false"), ("tokens", "on_limit", "push"),
                                    ("tokens", "notice", ""), ("subscription", "resume_after_reset", 1),
                                    ("subscription", "max_used_percent", 101),
                                    ("subscription", "max_used_percent", 0),
                                    ("subscription", "window", ""), (None, "on_unavailable", "ignore")):
            with patch.dict(self.rules[section] if section else self.rules, {key: value}):
                path.write_text(json.dumps(self.config))
                with self.assertRaises(SystemExit):
                    settings.load(path)

    def test_old_configs_do_not_opt_in_to_publication(self):
        path = self.temporary_folder() / "config.json"
        del self.rules["tokens"]["on_limit"], self.rules["tokens"]["notice"]
        del self.rules["subscription"]["resume_after_reset"]
        path.write_text(json.dumps(self.config))
        rules = settings.load(path)["budget"]
        self.assertEqual(rules["tokens"]["on_limit"], "pause")
        self.assertTrue(rules["subscription"]["resume_after_reset"])

    def test_finish_requires_a_real_limit_and_explicit_configuration(self):
        self.replace(worker, "guard", lambda diagnostic: "thr_test")
        self.window["usedPercent"] = 100
        with patch.object(worker, "locked_finish") as finish, redirect_stdout(io.StringIO()):
            for events in ([], [snapshot(1, 499999)]):
                self.events = events
                with self.assertRaises(SystemExit):
                    worker.main([REPO, "finish", "12"])
            self.events = [snapshot(2, 500000)]
            with patch.dict(worker.CONFIG["budget"]["tokens"], on_limit="pause"), self.assertRaises(SystemExit):
                worker.main([REPO, "finish", "12"])
            finish.assert_not_called()
            worker.main([REPO, "finish", "12", "--staged"])
            self.assertTrue(finish.call_args.kwargs["staged"])

    def test_worker_stops_before_writes_and_reports_only_aggregates(self):
        self.replace(worker, "guard", lambda diagnostic: "thr_test")
        self.replace(worker, "read", self.unexpected)
        self.replace(worker, "remember_pause", lambda *args: None)
        self.events = [snapshot(2, 500001)]
        for action in ("eligible", "commit", "push", "reply", "open"):
            with redirect_stdout(io.StringIO()), self.assertRaisesRegex(SystemExit, "Исчерпан бюджет"):
                worker.main([REPO, action, "12"])
        self.provider["accountKey"] = "private"
        self.events = [snapshot(3, 10)]
        with redirect_stdout(io.StringIO()) as out:
            worker.main(["budget"])
        self.assertNotIn("private", out.getvalue())
        self.assertEqual(json.loads(out.getvalue())["tokens"]["used"], 10)

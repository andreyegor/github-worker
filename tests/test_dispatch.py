"""Check delivery, acknowledgements and recovery using an in-memory BB stand-in."""
import io
import json
import os
import sys
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

from tests.support import REPO, OfflineCase, watch, worker

PROJECT = "proj_test"


class Dispatch(OfflineCase):
    def setUp(self):
        super().setUp()
        self.path = self.temporary_folder() / f"{PROJECT}.json"
        self.events = {"2": {"issue": "initial"}}
        self.deliveries = []
        self.status = "idle"
        self.queries = []
        self.percent = 0
        self.tokens = {}
        self.finish = self.replace(worker, "locked_finish", Mock(return_value="draft"))
        self.replace(watch, "snapshot", lambda repo: self.events)
        self.replace(watch, "bb", self.bb)
        self.replace(watch.budget, "query", self.query)
        self.assertFalse(self.tick())
        self.assertEqual(self.state()["seen"], self.events)

    def query(self, config, *args):
        self.queries.append(args)
        if args[0] == "settings":
            self.assertEqual(args, ("settings", "usage", "--machine", worker.HOST, "--refresh"))
            return {"codex": {"status": "ok", "windows": [{"kind": "weekly", "usedPercent": self.percent}]}}
        self.assertEqual(args, ("thread", "log", args[2], "--all"))
        total = {"totalTokens": self.tokens.get(args[2], 100) + 10, "cachedInputTokens": 10}
        return [dict(type="thread/tokenUsage/updated", scope={"turnId": "a"}, seq=5,
                     data={"tokenUsage": {"total": total}})]

    def bb(self, *args, message=None):
        self.assertEqual(args[0], "thread")
        if args[1] in {"list", "spawn"}:
            self.assertEqual(args[args.index("--machine") + 1], worker.HOST)
            self.assertEqual(args[args.index("--project") + 1], PROJECT)
        if args[1] == "list":
            if self.status == "missing":
                return []
            return [dict(id=args[args.index("--thread") + 1], status=self.status, archivedAt=None)]
        if args[1] == "show":
            return {"thread": dict(id=args[2], status=self.status, projectId=PROJECT, environmentId="env",
                                   archivedAt=None, queuedMessageCount=0),
                    "environment": dict(id="env", projectId=PROJECT, hostId=worker.HOST,
                                        managed=True, isWorktree=True, path=str(self.path.parent))}
        if args[1] == "retry":
            self.deliveries.append((args, message))
            return {"ok": True, "delivery": "sent"}
        self.assertIn(REPO, message)
        self.deliveries.append((args, message))
        if args[1] == "spawn":
            self.assertEqual(args[args.index("--new-environment") + 1], "worktree")
            self.assertEqual(args[args.index("--prompt-file") + 1], "-")
            return {"id": "thr_" + args[args.index("--title") + 1].split("#")[1]}
        self.assertEqual(args[1], "tell")
        self.assertEqual(args[args.index("--mode") + 1], "queue")
        return {"delivery": "queued"}

    def tick(self):
        with redirect_stdout(io.StringIO()) as out:
            watch.tick(self.path, PROJECT, REPO)
        return out.getvalue()

    def state(self):
        return json.loads(self.path.read_text())

    def spawn(self):
        self.events["3"] = {"issue": "another"}
        self.assertTrue(self.tick())
        self.assertEqual(self.state()["threads"]["3"], "thr_3")
        self.assertEqual(len(self.deliveries), 1)

    def test_approval_delegates_to_agent_with_or_without_comments(self):
        self.events["2"].update({"pr 53": "ready APPROVED", "approval 53 7": "sha"})
        self.assertTrue(self.tick())
        message = self.deliveries[-1][1]
        self.assertIn("approval 53 7", message)
        self.assertIn("сам выполни слияние", message)
        self.assertNotIn("Не меняй код", message)
        self.assertFalse(self.tick())
        self.events["2"]["inline 53 8"] = "body"
        self.assertTrue(self.tick())
        message = self.deliveries[-1][1]
        self.assertIn("approval 53 7", message)
        self.assertIn("Ответь", message)
        self.assertIn("сам выполни слияние", message)
        del self.events["2"]["approval 53 7"]
        self.events["2"]["pr 53"] = "ready"
        self.assertTrue(self.tick())
        self.assertNotIn("выполни слияние", self.deliveries[-1][1])

    def test_board_only_after_upgrade(self):
        state = self.state()
        del state["pr_tracking"]
        self.path.write_text(json.dumps(state))
        self.events["2"]["pr 53"] = "draft"
        self.assertFalse(self.tick())
        self.events["2"]["pr 53"] = "ready"
        self.assertTrue(self.tick())
        message = self.deliveries[-1][1]
        self.assertIn("pr 53 ready", message)
        self.assertIn("worker board", message)
        self.assertIn("Не меняй код", message)
        self.assertFalse(self.tick())
        self.events["2"].update({"pr 53": "draft", "comment 53 5": "v1"})
        self.assertTrue(self.tick())
        message = self.deliveries[-1][1]
        self.assertIn("worker board", message)
        self.assertIn("Ответь", message)

    def test_provider_and_model_only_on_spawn(self):
        with patch.dict(watch.AUTOMATION, provider="pi", model="vendor/model", effort="high"), \
                patch.dict(worker.CONFIG["budget"]["subscription"], enabled=False):
            self.spawn()
            args = self.deliveries[-1][0]
            self.assertEqual(args[args.index("--provider") + 1], "pi")
            self.assertEqual(args[args.index("--model") + 1], "vendor/model")
            self.assertEqual(args[args.index("--reasoning-level") + 1], "high")
            self.events["3"]["comment 3 182"] = "detail"
            self.assertTrue(self.tick())
            args = self.deliveries[-1][0]
            self.assertEqual(args[1], "tell")
            self.assertNotIn("--model", args)
            self.assertNotIn("--reasoning-level", args)
            self.assertNotIn("--provider", args)

    def test_effort_with_default_model(self):
        with patch.dict(watch.AUTOMATION, effort="xhigh"):
            self.spawn()
            args = self.deliveries[-1][0]
            self.assertNotIn("--model", args)
            self.assertEqual(args[args.index("--reasoning-level") + 1], "xhigh")

    def test_idle_and_unchanged(self):
        self.assertFalse(self.tick())
        self.assertFalse(self.deliveries)
        self.assertFalse(self.queries)
        self.spawn()
        self.assertNotIn("--model", self.deliveries[-1][0])
        self.assertNotIn("--reasoning-level", self.deliveries[-1][0])
        self.assertEqual([q[0] for q in self.queries], ["settings"])
        self.queries.clear()
        self.assertFalse(self.tick())
        self.assertEqual(self.queries, [("thread", "log", "thr_3", "--all")])
        self.queries.clear()
        self.assertFalse(self.tick())
        self.assertFalse(self.queries)
        self.assertEqual(len(self.deliveries), 1)

    def test_subscription_defers_both_new_and_existing_threads_until_reset(self):
        self.percent = 70
        self.events["3"] = {"issue": "another"}
        self.tick()
        self.assertFalse(self.deliveries)
        self.assertNotIn("3", self.state()["seen"])
        self.assertFalse(self.state().get("sending"))
        self.percent = 69
        self.spawn()
        before = self.state()
        self.events["3"]["comment 3 182"] = "detail"
        self.events["4"] = {"issue": "new"}
        self.percent = 70
        self.tick()
        self.assertEqual(len(self.deliveries), 1)
        self.assertEqual(self.state(), before)
        self.percent = 0
        self.tick()
        self.assertEqual(self.deliveries[1][0][1:3], ("tell", "thr_3"))
        self.assertEqual(self.state()["threads"]["4"], "thr_4")
        self.assertEqual(self.state()["seen"], self.events)
        self.assertEqual(len(self.deliveries), 3)

    def test_token_limit_only_holds_affected_thread(self):
        self.spawn()
        self.tokens["thr_3"] = 500000
        self.events["3"]["issue"] = "changed"
        self.events["4"] = {"issue": "new"}
        self.tick()
        self.finish.assert_called_once_with(REPO, "3", self.path.parent)
        self.assertEqual(self.state()["threads"]["4"], "thr_4")
        self.assertNotEqual(self.state()["seen"]["3"], self.events["3"])
        self.assertFalse(self.state().get("sending"))
        with patch.dict(worker.CONFIG["budget"]["tokens"], limit=500001):
            self.tick()
        self.assertEqual(self.deliveries[-1][0][1:3], ("tell", "thr_3"))
        self.assertEqual(self.state()["seen"], self.events)
        self.assertEqual(len(self.deliveries), 3)

    def test_last_reply_exhausts_tokens_without_another_event(self):
        self.spawn()
        self.tokens["thr_3"] = 500001
        self.percent = 70
        self.status = "active"
        self.assertFalse(self.tick())
        self.finish.assert_not_called()
        self.status = "idle"
        self.assertIn("draft", self.tick())
        self.percent = 0
        self.events["3"]["issue"] = "changed"
        self.assertFalse(self.tick())
        self.finish.assert_called_once_with(REPO, "3", self.path.parent)
        self.assertEqual(len(self.deliveries), 1)

    def test_legacy_or_disabled_publication_and_missing_usage(self):
        self.spawn()
        self.tokens["thr_3"] = 500000
        with patch.dict(worker.CONFIG["budget"]["tokens"], on_limit="pause"):
            self.assertFalse(self.tick())
        with patch.object(watch.budget, "query", side_effect=TimeoutError):
            self.assertFalse(self.tick())
        self.finish.assert_not_called()
        self.assertEqual(len(self.deliveries), 1)

    def test_failed_publication_is_rechecked_without_calling_the_agent(self):
        self.spawn()
        self.tokens["thr_3"] = 500000
        with patch.object(worker, "locked_finish", side_effect=TimeoutError), self.assertRaises(SystemExit):
            self.tick()
        self.assertIn("draft", self.tick())
        self.assertFalse(self.tick())
        self.assertEqual(len(self.deliveries), 1)

    def test_retry_after_reset_respects_shared_budget_and_existing_queue(self):
        self.spawn()
        self.status = "error"
        with patch.object(watch, "retry_request", return_value=""):
            self.assertFalse(self.tick())
        self.percent = 70
        with patch.object(watch, "retry_request", return_value="req_3"):
            self.assertFalse(self.tick())
            self.percent = 1
            self.tick()
        self.assertEqual(self.deliveries[-1][0], ("thread", "retry", "thr_3", "--turn", "req_3"))
        self.status = "idle"
        self.assertFalse(self.tick())
        self.assertEqual(len(self.deliveries), 2)

    def test_limit_reached_inside_worker_resumes_once_in_same_thread(self):
        self.spawn()
        self.percent = 70
        self.replace(worker, "guard", lambda diagnostic: "thr_3")
        with patch.dict(os.environ, BB_PROJECT_ID=PROJECT), patch.dict(watch.AUTOMATION, state_dir=str(self.path.parent)):
            with redirect_stdout(io.StringIO()), self.assertRaisesRegex(SystemExit, "Пауза"):
                worker.main([REPO, "eligible", "3"])
        self.assertEqual(self.state()["paused"], {"3": "thr_3"})
        self.tick()
        self.assertEqual(len(self.deliveries), 1)
        self.percent = 0
        self.tick()
        self.assertEqual(self.deliveries[-1][0][1:3], ("tell", "thr_3"))
        self.assertIn("resume", self.deliveries[-1][1])
        self.assertFalse(self.state()["paused"])
        self.assertFalse(self.tick())
        self.assertEqual(len(self.deliveries), 2)

    def test_pause_ignores_unrelated_threads_and_drops_ineligible_issues(self):
        self.spawn()
        with patch.dict(os.environ, BB_PROJECT_ID=PROJECT), patch.dict(watch.AUTOMATION, state_dir=str(self.path.parent)):
            worker.remember_pause("thr_other", REPO, "3")
            worker.remember_pause("thr_3", "org/other", "3")
            self.assertNotIn("paused", self.state())
            worker.remember_pause("thr_3", REPO, "3")
        del self.events["3"]
        self.tick()
        self.assertFalse(self.state()["paused"])
        self.assertEqual(len(self.deliveries), 1)

    def test_active_thread_queues_only_new_events(self):
        self.spawn()
        self.status = "active"
        self.events["3"].update({"comment 3 182": "detail", "pr 7": "ready"})
        self.assertTrue(self.tick())
        args, message = self.deliveries[-1]
        self.assertEqual(args[1:3], ("tell", "thr_3"))
        self.assertIn("comment 3 182", message)
        self.assertIn("pr 7 ready", message)
        self.assertFalse(self.tick())
        self.assertEqual(self.state()["checking"]["3"], "thr_3")
        self.events["3"]["inline 7 11"] = "second"
        self.assertTrue(self.tick())
        self.assertIn("inline 7 11", self.deliveries[-1][1])
        self.assertNotIn("comment 3 182", self.deliveries[-1][1])
        self.status = "idle"
        self.assertFalse(self.tick())
        self.assertEqual(len(self.deliveries), 3)
        self.assertNotIn("3", self.state()["checking"])

    def test_active_thread_over_limit_waits_for_idle_before_handoff(self):
        self.spawn()
        self.status = "active"
        self.tokens["thr_3"] = 500001
        self.events["3"]["pr 7"] = "ready"
        self.assertFalse(self.tick())
        self.finish.assert_not_called()
        self.assertNotIn("pr 7", self.state()["seen"]["3"])
        self.status = "idle"
        self.assertIn("draft", self.tick())
        self.assertEqual(len(self.deliveries), 1)

    def test_multiple_pr_changes_coalesce_per_issue(self):
        self.events["2"].update({"pr 5": "draft", "pr 6": "ready"})
        self.events["3"] = {"issue": "new", "pr 7": "draft"}
        self.tick()
        self.assertEqual(len(self.deliveries), 2)
        self.assertIn("pr 7 draft", self.deliveries[1][1])
        self.events["2"].update({"pr 5": "ready", "pr 6": "draft"})
        self.events["3"]["pr 7"] = "ready"
        self.tick()
        self.assertEqual([args[2] for args, _ in self.deliveries[2:]], ["thr_2", "thr_3"])
        self.assertIn("pr 5 ready", self.deliveries[2][1])
        self.assertIn("pr 6 draft", self.deliveries[2][1])
        self.assertIn("pr 7 ready", self.deliveries[3][1])
        self.assertFalse(self.tick())

    def test_retry_does_not_delay_other_tasks(self):
        self.spawn()
        self.status = "error"
        self.events["4"] = {"issue": "new"}
        with patch.object(watch, "retry_request", return_value="req_3"):
            self.tick()
        self.assertEqual([args[1] for args, _ in self.deliveries], ["spawn", "retry", "spawn"])

    def test_priority_and_batch_delivery(self):
        self.spawn()
        self.status = "error"
        self.events.update({"1": {"issue": "first"}, "4": {"issue": "fourth"}})
        self.events["3"]["check 7 124"] = "sha"
        self.tick()
        self.assertEqual(self.deliveries[1][0][2], "thr_3")
        self.assertEqual(set(self.state()["threads"]), {"1", "3", "4"})
        self.assertEqual(self.state()["seen"], self.events)
        self.assertEqual(len(self.deliveries), 4)

    def test_obsolete_and_reassigned(self):
        self.spawn()
        self.percent = 70
        self.events["3"]["comment 3 87"] = "question"
        self.assertFalse(self.tick())
        self.percent = 0
        del self.events["3"]
        self.assertFalse(self.tick())
        self.events["3"] = {"issue": "again"}
        self.tick()
        self.assertEqual(self.deliveries[-1][0][1:3], ("tell", "thr_3"))

    def test_failed_inventory_preserves_state(self):
        old = self.path.read_bytes()
        with patch.object(watch, "snapshot", side_effect=OSError()), self.assertRaises(OSError):
            self.tick()
        self.assertEqual(self.path.read_bytes(), old)
        self.assertFalse(self.deliveries)

    def test_lost_ack_does_not_repeat_or_block_other_issues(self):
        self.events["3"] = {"issue": "new"}
        with patch.object(watch, "bb", side_effect=TimeoutError()), self.assertRaises(TimeoutError):
            self.tick()
        self.assertEqual(self.state()["sending"]["3"], self.events["3"])
        with self.assertRaises(SystemExit):
            self.tick()
        self.assertFalse(self.deliveries)
        self.events["8"] = {"issue": "new"}
        self.tick()
        self.assertIn("8", self.state()["threads"])
        self.assertIn("3", self.state()["sending"])

    def test_missing_thread_isolated(self):
        self.spawn()
        self.status = "missing"
        self.events["3"]["issue"] = "changed"
        with self.assertRaises(SystemExit):
            self.tick()
        self.events["9"] = {"issue": "new"}
        self.tick()
        self.assertIn("9", self.state()["threads"])
        self.assertNotEqual(self.state()["seen"]["3"], self.events["3"])

    def test_project_verification(self):
        project = dict(id=PROJECT, sources=[{"hostId": worker.HOST}], gitRemoteUrl=f"https://github.com/{REPO}.git")
        self.replace(watch, "bb", lambda *args: project)
        watch.verify_project(PROJECT, REPO)
        with self.assertRaises(SystemExit):
            watch.verify_project(PROJECT, "org/other")
        project["sources"][0]["hostId"] = "other"
        with self.assertRaises(SystemExit):
            watch.verify_project(PROJECT, REPO)

    def test_preview_and_dispatch_guard(self):
        self.replace(watch, "verify_project", lambda *args: None)
        self.replace(worker, "guard", lambda *args: None)
        self.replace(watch, "tick", self.unexpected)
        self.replace(sys, "argv", ["watch.py", REPO])
        with patch.dict(os.environ, {"BB_PROJECT_ID": PROJECT}, clear=True), redirect_stdout(io.StringIO()):
            watch.main()
            sys.argv.append("--run")
            with self.assertRaises(SystemExit):
                watch.main()

    def test_setup_command_uses_config_and_never_prompts_an_agent(self):
        import shlex
        with patch.dict(watch.AUTOMATION, cron="*/9 * * * *", timezone="Etc/UTC", timeout="90s"):
            args = shlex.split(watch.automation_plan(PROJECT, REPO))
        self.assertEqual(args[:3], ["bb", "automation", "create"])
        self.assertEqual(args[args.index("--cron") + 1], "*/9 * * * *")
        self.assertEqual(args[args.index("--timezone") + 1], "Etc/UTC")
        self.assertEqual(args[args.index("--timeout") + 1], "90s")
        self.assertNotIn("--prompt", args)
        command = shlex.split(args[args.index("--script") + 1])
        self.assertEqual(command[-2:], ["--run", REPO])
        self.assertEqual(command[-3], str(worker.DATA_DIR / "skills/github-worker/scripts/watch.py"))
        self.assertFalse(self.deliveries)

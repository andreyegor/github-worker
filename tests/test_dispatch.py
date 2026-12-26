"""Check delivery, acknowledgements and recovery using an in-memory BB stand-in."""
import io
import json
import os
import sys
from contextlib import redirect_stdout
from unittest.mock import patch

from tests.support import REPO, OfflineCase, watch, worker

PROJECT = "proj_test"


class Dispatch(OfflineCase):
    def setUp(self):
        super().setUp()
        self.path = self.temporary_folder() / "state.json"
        self.events = {"2": {"issue": "initial"}}
        self.deliveries = []
        self.status = "idle"
        self.replace(watch, "snapshot", lambda repo: self.events)
        self.replace(watch, "bb", self.bb)
        self.assertFalse(self.tick())
        self.assertEqual(self.state()["seen"], self.events)

    def bb(self, *args, message=None):
        self.assertEqual(args[0], "thread")
        if args[1] in {"list", "spawn"}:
            self.assertEqual(args[args.index("--machine") + 1], worker.HOST)
            self.assertEqual(args[args.index("--project") + 1], PROJECT)
        if args[1] == "list":
            if self.status == "missing":
                return []
            return [dict(id=args[args.index("--thread") + 1], status=self.status, archivedAt=None)]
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

    def test_idle_and_unchanged(self):
        self.assertFalse(self.tick())
        self.assertFalse(self.deliveries)
        self.spawn()
        self.assertFalse(self.tick())
        self.assertEqual(len(self.deliveries), 1)

    def test_active_thread_defers_then_coalesces(self):
        self.spawn()
        self.status = "active"
        self.events["3"]["comment 3 182"] = "detail"
        self.assertFalse(self.tick())
        self.assertNotIn("comment 3 182", self.state()["seen"]["3"])
        self.events["3"]["inline 7 11"] = "second"
        self.status = "idle"
        self.tick()
        args, message = self.deliveries[-1]
        self.assertEqual(args[1:3], ("tell", "thr_3"))
        self.assertIn("comment 3 182", message)
        self.assertIn("inline 7 11", message)
        self.assertFalse(self.tick())
        self.assertEqual(len(self.deliveries), 2)

    def test_priority_and_backlog(self):
        self.spawn()
        self.status = "error"
        self.events.update({"1": {"issue": "first"}, "4": {"issue": "fourth"}})
        self.events["3"]["check 7 124"] = "sha"
        self.tick()
        self.assertEqual(self.deliveries[-1][0][2], "thr_3")
        self.tick()
        self.assertNotIn("4", self.state()["seen"])
        self.tick()
        self.assertEqual(self.state()["seen"], self.events)
        self.assertEqual(len(self.deliveries), 4)

    def test_obsolete_and_reassigned(self):
        self.spawn()
        self.status = "active"
        self.events["3"]["comment 3 87"] = "question"
        self.assertFalse(self.tick())
        self.status = "idle"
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

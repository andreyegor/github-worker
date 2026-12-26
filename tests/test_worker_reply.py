"""Simulate the GitHub comment API, including a lost response after a POST."""
import io
import json
import subprocess
import sys
from contextlib import redirect_stdout
from unittest.mock import patch

from tests.support import BOT, HUMAN, REPO, ROBOT, OfflineCase, comment, issue, pull, worker

BODY = 'Response with "quotes"\nand a second line.'


class Replies(OfflineCase):
    def setUp(self):
        super().setUp()
        folder = self.temporary_folder()
        lock = folder / "skills/github-worker/SKILL.md"
        lock.parent.mkdir(parents=True)
        lock.touch()
        self.replace(worker, "DATA_DIR", folder)
        self.issue = issue()
        self.pr = pull()
        self.sources = {
            "issues/12": self.issue, "pulls/53": self.pr,
            "issues/12/comments": [comment(21)],
            "issues/53/comments": [comment(32)],
            "pulls/53/comments": [comment(43), comment(44, in_reply_to_id=43)],
            "pulls/53/reviews": [comment(55, state="CHANGES_REQUESTED")],
        }
        self.posts = []
        self.replace(worker, "guard", self.assertFalse)
        self.replace(subprocess, "check_output", self.request)

    def request(self, cmd, **opts):
        self.assertEqual(cmd[:2], ("gh", "api"))
        self.assertFalse({"GH_TOKEN", "GITHUB_TOKEN"}.intersection(opts["env"]))
        root = f"repos/{REPO}/"
        if cmd[2] == "--paginate":
            path = cmd[3].removeprefix(root).removesuffix("?per_page=100")
            return "".join(json.dumps(item) + "\n" for item in self.sources[path])
        if cmd[2] != "--method":
            return json.dumps(self.sources[cmd[2].removeprefix(root)])
        self.assertEqual(cmd[3], "POST")
        self.assertIn("--input", cmd)
        self.assertNotIn(BODY, cmd)
        dest = cmd[4].removeprefix(root)
        post = comment(100 + len(self.posts), user=BOT, body=json.loads(opts["input"])["body"])
        self.posts.append((dest, post))
        collection = "pulls/53/comments" if dest.endswith("/replies") else dest
        self.sources[collection].append(post)
        if "timeout" in post["body"]:
            raise subprocess.TimeoutExpired(cmd, timeout=1)
        return post["html_url"]

    def reply(self, target=12, kind="comment", source=21, body=BODY):
        with patch.object(sys, "stdin", io.StringIO(body)), redirect_stdout(io.StringIO()) as out:
            worker.main([REPO, "reply", "12", str(target), kind, str(source)])
        return out.getvalue().strip()

    def rejected(self, *args, **kwargs):
        with self.assertRaises(SystemExit):
            self.reply(*args, **kwargs)
        self.assertFalse(self.posts)

    def test_disallowed_assignment_blocks_issue_and_pr_replies(self):
        self.sources["issues/12/events"] = []
        with patch.object(worker, "ASSIGNERS", {"alice"}):
            self.rejected()
            self.rejected(53, "inline", 43)

    def test_destinations_and_idempotency(self):
        for target, kind, source, dest in (
            (12, "comment", 21, "issues/12/comments"),
            (53, "comment", 32, "issues/53/comments"),
            (53, "inline", 43, "pulls/53/comments/43/replies"),
            (53, "inline", 44, "pulls/53/comments/43/replies"),
            (53, "review", 55, "issues/53/comments"),
        ):
            with self.subTest(kind=kind, source=source):
                count = len(self.posts)
                url = self.reply(target, kind, source)
                path, post = self.posts[-1]
                self.assertEqual(path, dest)
                self.assertEqual(url, post["html_url"])
                self.assertIn(BODY, post["body"])
                if kind != "inline":
                    self.assertIn(comment(source)["html_url"], post["body"])
                self.assertIn(url, self.reply(target, kind, source))
                self.assertEqual(len(self.posts), count + 1)

    def test_lost_response_and_edits(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            self.reply(body="timeout")
        source = self.sources["issues/12/comments"][0]
        source["updated_at"] = "changed"
        self.assertIn(self.posts[0][1]["html_url"], self.reply())
        source["body"] = "edited"
        self.reply()
        self.assertEqual(len(self.posts), 2)

    def test_bad_arguments(self):
        for args in ((12, "comment", 32), (53, "inline", 21), (12, "review", 55),
                     (12, "comment", "1/../12"), (12, "edit", 21)):
            self.rejected(*args)
        for body in ("  ", "<!-- github-worker:... -->", "a" * 65536):
            self.rejected(body=body)

    def test_task_state(self):
        for patch_data in (dict(assignees=[]), dict(state="closed"), dict(pull_request={}),
                           dict(labels=[{"name": "agent:skip"}]), dict(labels=[{"name": "agent:blocked"}])):
            with patch.dict(self.issue, patch_data):
                self.rejected(53, "comment", 32)
        with patch.dict(self.issue, locked=True):
            self.rejected()
            self.assertTrue(self.reply(53, "comment", 32))

    def test_pull_request_ownership(self):
        for patch_data in (dict(user=HUMAN), dict(state="closed"), dict(locked=True),
                           dict(head={**self.pr["head"], "repo": {"id": 9}}), dict(head={"ref": "other"})):
            with patch.dict(self.pr, patch_data):
                self.rejected(53, "comment", 32)

    def test_invalid_review_source(self):
        for patch_data in (dict(user=BOT), dict(user=ROBOT), dict(user=None), dict(body=None),
                           dict(state="DISMISSED"), dict(state="PENDING"), dict(performed_via_github_app={"id": 9})):
            with patch.dict(self.sources["pulls/53/reviews"][0], patch_data):
                self.rejected(53, "review", 55)

"""Publish to a temporary bare Git repo and emulate GitHub API calls offline."""
import json
import shutil
import subprocess
import unittest
from unittest.mock import patch

from tests.support import BOT, HUMAN, REPO, OfflineCase, comment, issue, worker

RUN = subprocess.run
GIT = shutil.which("git")
URL = f"https://github.com/{REPO}.git"
API = f"repos/{REPO}"


@unittest.skipUnless(GIT, "This test needs a local Git executable")
class Handoff(OfflineCase):
    def setUp(self):
        super().setUp()
        self.folder = self.temporary_folder()
        self.remote = str(self.temporary_folder())
        self.branch = worker.BRANCH_PREFIX + "12"
        self.git("init", "--quiet", "--bare", "-b", "main", self.remote)
        self.git("init", "--quiet", "-b", "main")
        self.git("remote", "add", "origin", URL)
        self.git("commit", "--allow-empty", "-m", "Base")
        self.git("push", self.remote, "main")
        self.git("switch", "-c", self.branch)
        self.ticket = issue()
        self.prs, self.comments, self.posts = [], [], []
        self.replace(worker, "read", self.request)

    def git(self, *args, payload=None):
        env = dict(worker.ENV, HOME=str(self.folder), GIT_ALLOW_PROTOCOL="file")
        return RUN([GIT, *args], cwd=self.folder, input=payload, env=env, text=True,
                   check=True, capture_output=True).stdout.strip()

    def request(self, *cmd, payload=None):
        if cmd[0] == "git":
            args = [self.remote if arg == URL and "--get-url" not in cmd else arg for arg in cmd[1:]]
            return self.git(*args, payload=payload)
        if cmd == ("gh", "api", f"{API}/issues/12"):
            return json.dumps(self.ticket)
        if cmd == ("gh", "api", API, "--jq", ".default_branch"):
            return "main"
        if cmd[:3] == ("gh", "pr", "list"):
            self.assertEqual(cmd[cmd.index("--head") + 1], self.branch)
            return json.dumps(self.prs)
        if cmd[:3] == ("gh", "api", "--paginate"):
            self.assertEqual(cmd[3].split("?")[0], f"{API}/issues/53/comments")
            return "\n".join(map(json.dumps, self.comments))
        self.assertEqual(cmd[:4], ("gh", "api", "--method", "POST"))
        data = json.loads(payload)
        self.posts.append(data)
        if cmd[4] == f"{API}/pulls":
            self.prs.append(dict(number=53, state="OPEN", author=BOT, isCrossRepository=False,
                                 headRefOid=self.git("--git-dir", self.remote, "rev-parse", self.branch),
                                 headRefName=data["head"], baseRefName=data["base"], body=data["body"],
                                 url=f"https://github.com/{REPO}/pull/53"))
            return self.prs[0]["url"]
        self.assertEqual(cmd[4], f"{API}/issues/53/comments")
        self.comments.append(comment(1, user=BOT, body=data["body"]))
        return self.comments[-1]["html_url"]

    def stage(self):
        (self.folder / "result.txt").write_text("reviewed\n")
        self.git("add", "result.txt")
        (self.folder / "result.txt").write_text("unreviewed\n")
        (self.folder / "private.txt").write_text("untracked\n")

    def finish(self, staged=False):
        return worker.finish(REPO, "12", self.folder, staged=staged)

    def test_draft_only_contains_index_and_retries_do_not_post_again(self):
        self.stage()
        self.finish(staged=True)
        self.finish()
        self.assertEqual(len(self.posts), 1)
        draft = self.posts[0]
        self.assertIs(draft["draft"], True)
        self.assertEqual((draft["head"], draft["base"]), (self.branch, "main"))
        self.assertIn("токен", draft["body"].lower())
        self.assertIn("#12", draft["body"])
        self.assertEqual(self.git("--git-dir", self.remote, "ls-tree", "--name-only", self.branch), "result.txt")
        self.assertEqual(self.git("--git-dir", self.remote, "show", f"{self.branch}:result.txt"), "reviewed")

    def test_existing_pr_gets_one_comment_and_keeps_its_description(self):
        self.stage()
        self.git("commit", "-m", "Partial work")
        self.finish()
        self.prs[0]["body"] = "Already open"
        self.posts.clear()
        self.finish()
        self.finish()
        self.assertEqual(len(self.posts), 1)
        self.assertIn("токен", self.comments[0]["body"].lower())
        self.assertEqual(self.prs[0]["body"], "Already open")

    def test_no_commits_does_not_publish_staged_or_untracked_files(self):
        self.stage()
        self.finish()
        self.assertFalse(self.posts)
        self.assertFalse(self.git("ls-remote", self.remote, f"refs/heads/{self.branch}"))

    def test_wrong_branch_assignment_or_author_cannot_publish(self):
        self.stage()
        self.git("commit", "-m", "Partial work")
        with patch.dict(self.ticket, assignees=[HUMAN]), self.assertRaises(SystemExit):
            self.finish()
        self.git("branch", "-m", "other")
        with self.assertRaises(SystemExit):
            self.finish()
        self.git("branch", "-m", self.branch)
        self.git("commit", "--amend", "--no-edit", "--author", "Someone <someone@example.org>")
        with self.assertRaises(SystemExit):
            self.finish()
        self.assertFalse(self.posts)
        self.assertFalse(self.git("ls-remote", self.remote, f"refs/heads/{self.branch}"))

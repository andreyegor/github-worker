"""Use an isolated Git repository. Intercept GitHub, BB and every network operation."""
import json
import shutil
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tests.support import BOT, EXAMPLE, HUMAN, REPO, OfflineCase, issue, pull, settings, worker

RUN = subprocess.run
GIT = shutil.which("git")


class Settings(OfflineCase):
    def test_requires_an_explicit_config(self):
        path = self.temporary_folder() / "config.json"
        with self.assertRaises(SystemExit):
            settings.load(path)
        path.write_text(EXAMPLE.read_text())
        self.assertEqual(settings.load(path), worker.CONFIG)

    def test_invalid_values_rejected(self):
        path = self.temporary_folder() / "config.json"
        for section, key, bad in (
            ("bb", "data_dir", "relative/path"), ("github", "user_id", True),
            ("github", "branch_prefix", "wrong//branch"), ("runtime", "request_timeout", 0),
            ("automation", "permission_mode", "full"), ("automation", "unexpected", "field"),
        ):
            with self.subTest(section=section, key=key):
                config = settings.load(EXAMPLE)
                config[section][key] = bad
                path.write_text(json.dumps(config))
                with self.assertRaises(SystemExit):
                    settings.load(path)


class Identity(OfflineCase):
    def setUp(self):
        super().setUp()
        folder = self.temporary_folder()
        (folder / "host-id").write_text(worker.HOST)
        user = SimpleNamespace(pw_name=worker.CONFIG["bb"]["system_user"])
        self.replace(worker.platform, "system", lambda: "Linux")
        self.replace(worker.pwd, "getpwuid", lambda uid: user)
        self.replace(worker, "DATA_DIR", folder)
        self.data = str(folder)
        self.config = patch.dict(worker.CONFIG["bb"], data_dir=self.data)
        self.config.start()
        self.addCleanup(self.config.stop)
        self.env = {"hostId": worker.HOST}
        self.status = {"serverId": worker.SERVER, "dataDir": self.data, "thread": {"environment": self.env}}
        self.login = BOT.copy()
        self.replace(subprocess, "check_output", self.request)

    def request(self, args, **opts):
        if args[0] == "bb":
            return json.dumps(self.status).encode()
        self.assertEqual(args[0], "gh")
        self.assertEqual(args[-1], "user")
        self.assertFalse({"GH_TOKEN", "GITHUB_TOKEN", "GIT_CONFIG_COUNT"}.intersection(opts["env"]))
        return json.dumps(self.login)

    def test_only_configured_server_host_and_account(self):
        worker.guard(False)
        for obj, change in ((self.status, {"serverId": "other"}), (self.env, {"hostId": "other"}),
                            (self.login, {"id": 99}), (self.login, {"login": "someone-else"})):
            with self.subTest(change=change), patch.dict(obj, change), self.assertRaises(SystemExit):
                worker.guard(False)


@unittest.skipUnless(GIT, "This test needs a local Git executable")
class LocalGit(OfflineCase):
    def setUp(self):
        super().setUp()
        self.folder = self.temporary_folder()
        self.branch = pull()["head"]["ref"]
        self.issue = issue()
        self.prs = []
        self.remote = ""
        self.actions = []
        self.git("init", "--quiet", "-b", self.branch)
        self.git("remote", "add", "origin", f"git@github.com:{REPO}.git")
        (self.folder / "example.txt").write_text("one\n")
        self.git("add", "example.txt")
        self.replace(worker, "guard", self.assertFalse)
        self.replace(worker, "execute", self.dispatch)
        self.replace(subprocess, "check_output", self.request)

    def git(self, *args, body=None):
        env = dict(worker.ENV, HOME=str(self.folder), GIT_ALLOW_PROTOCOL="file")
        return RUN([GIT, *args], cwd=self.folder, input=body, check=True, env=env,
                   stdout=subprocess.PIPE, text=True).stdout.strip()

    def request(self, cmd, **opts):
        self.assertEqual(opts["env"], worker.ENV)
        if cmd[0] == "gh":
            if cmd[-1] == f"repos/{REPO}/issues/12":
                return json.dumps(self.issue)
            self.assertEqual(cmd[1:3], ("pr", "list"))
            return json.dumps(self.prs)
        self.assertEqual(cmd[0], "git")
        if "--heads" in cmd:
            return f"{self.remote}\trefs/heads/{self.branch}" if self.remote else ""
        return self.git(*cmd[1:])

    def dispatch(self, *cmd):
        self.actions.append(cmd)
        if cmd[0] == "git" and "commit" in cmd:
            self.git(*cmd[1:], body="Example\n")
        raise SystemExit(0)

    def invoke(self, *args, allowed=True):
        self.actions.clear()
        with self.assertRaises(SystemExit) as exit_info:
            worker.main([REPO, *args])
        self.assertEqual(exit_info.exception.code == 0, allowed)
        self.assertEqual(len(self.actions), int(allowed))
        if allowed:
            return self.actions[0]

    def commit(self):
        self.invoke("commit", "12")
        self.remote = self.git("rev-parse", "HEAD")

    def test_command_scope(self):
        cmd = self.invoke("issue", "list", "--assignee", worker.LOGIN)
        self.assertEqual(cmd[-2:], ("-R", REPO))
        self.invoke("issue", "view", "-R", "org/other", "1", allowed=False)
        self.invoke("commit", "11", allowed=False)
        self.invoke("pr", "merge", "12", allowed=False)

    def test_issue_eligibility(self):
        for change in (dict(state="closed"), dict(assignees=[HUMAN]), dict(labels=[{"name": "agent:skip"}]),
                       dict(labels=[{"name": "agent:blocked"}])):
            with self.subTest(change=change), patch.dict(self.issue, change):
                self.invoke("commit", "12", allowed=False)

    def test_commit_and_publish(self):
        self.commit()
        identity = worker.CONFIG["git"]
        self.assertEqual(self.git("log", "-1", "--format=%an %ae %cn %ce"),
                         " ".join([identity["name"], identity["email"]] * 2))
        cmd = self.invoke("push", "12")
        self.assertEqual(cmd[-2:], (f"https://github.com/{REPO}.git", "HEAD:refs/heads/" + self.branch))
        self.assertIn("--no-follow-tags", cmd)
        self.assertIn("--no-recurse-submodules", cmd)
        self.assertEqual(self.invoke("open", "12", "main", "Title")[1:3], ("pr", "create"))
        self.remote = "a" * 40
        self.invoke("open", "12", "main", "Title", allowed=False)

    def test_push_checks_both_identities(self):
        self.commit()
        for field in ("AUTHOR_NAME", "AUTHOR_EMAIL", "COMMITTER_NAME", "COMMITTER_EMAIL"):
            altered = "Someone Else" if field.endswith("NAME") else "someone@example.org"
            with self.subTest(field=field):
                with patch.dict(worker.ENV, {"GIT_" + field: altered}):
                    self.git("commit", "--allow-empty", "-m", "Unrelated change")
                self.invoke("push", "12", allowed=False)

    def test_local_git_overrides(self):
        self.commit()
        for key in ("url.https://else.invalid/.insteadOf", "url.https://else.invalid/.pushInsteadOf",
                    "http.https://github.com/.extraHeader"):
            with self.subTest(key=key):
                self.git("config", key, "https://github.com/")
                self.invoke("push", "12", allowed=False)
                self.git("config", "--unset", key)
        self.git("remote", "set-url", "origin", "git@github.com:org/other.git")
        self.invoke("push", "12", allowed=False)

    def test_existing_pr_and_races(self):
        self.commit()
        pr = dict(number=53, state="OPEN", author=BOT, isCrossRepository=False, headRefOid=self.remote)
        self.prs.append(pr)
        self.invoke("open", "12", "main", "Title", allowed=False)
        self.invoke("push", "12")
        for change in (dict(state="CLOSED"), dict(state="MERGED"), dict(author=HUMAN),
                       dict(isCrossRepository=True), dict(headRefOid="a" * 40)):
            with self.subTest(change=change), patch.dict(pr, change):
                self.invoke("push", "12", allowed=False)

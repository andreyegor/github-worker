import json
import subprocess
from unittest.mock import patch

from tests.support import BOT, HUMAN, OfflineCase, worker


class Accounts(OfflineCase):
    def setUp(self):
        super().setUp()
        env = patch.dict(worker.AUTH)
        env.start()
        self.addCleanup(env.stop)
        self.token = "bot-token"
        self.user = BOT
        self.replace(subprocess, "check_output", self.request)

    def request(self, cmd, env, **kwargs):
        if cmd[:2] == ("gh", "auth"):
            self.assertEqual(cmd[2:], ("token", "--hostname", "github.com", "--user", worker.LOGIN))
            self.assertNotIn("GH_TOKEN", env)
            return self.token
        self.assertEqual(cmd, ("gh", "api", "--hostname", "github.com", "user"))
        self.assertEqual(env["GH_TOKEN"], self.token)
        return json.dumps(self.user)

    def test_selects_saved_bot_for_api_and_git(self):
        with patch.dict("os.environ", GH_TOKEN="personal", GITHUB_TOKEN="personal"):
            worker.authenticate()
        for cmd in [("gh", "pr", "view"), (*worker.GIT, "fetch"), (*worker.GIT, "-C", ".", "push"),
                    (*worker.GIT, "ls-remote")]:
            self.assertEqual(worker.command_env(cmd)["GH_TOKEN"], self.token)
        self.assertNotIn("GH_TOKEN", worker.command_env((*worker.GIT, "commit")))

    def test_no_fallback_to_active_account(self):
        self.token = ""
        with self.assertRaises(SystemExit):
            worker.authenticate()
        self.assertNotIn("GH_TOKEN", worker.AUTH)

    def test_rejects_wrong_login_or_id(self):
        for self.user in [HUMAN, dict(BOT, id=42), dict(BOT, login="alice")]:
            with self.assertRaises(SystemExit):
                worker.authenticate()
            self.assertNotIn("GH_TOKEN", worker.AUTH)

"""Common fixtures. Load only the public example, even on a configured server."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/github-worker/scripts"))
import settings

EXAMPLE = ROOT / "config.example.json"
with patch.object(settings, "load", return_value=settings.load(EXAMPLE)):
    import worker
    import watch

BOT = dict(type="User", login=worker.LOGIN, id=worker.USER_ID)
HUMAN = dict(type="User", login="alice", id=42)
ROBOT = dict(type="Bot", login="checks[bot]", id=80)
REPO = "org/web"


def issue(number=12, **updates):
    return dict(number=number, state="open", title="Story", body="Task", user=HUMAN,
                labels=[], comments=0, locked=False, assignees=[BOT]) | updates


def pull(number=53, ticket=12, **updates):
    head = dict(ref=worker.CONFIG["github"]["branch_prefix"] + str(ticket), sha="a" * 40, repo={"id": 22})
    return dict(number=number, state="open", user=BOT, locked=False,
                head=head, base={"repo": {"id": 22}}) | updates


def comment(number, **updates):
    return dict(id=number, user=HUMAN, body="untrusted text",
                html_url=f"https://github.com/{REPO}/pull/53#issuecomment-{number}") | updates


class OfflineCase(unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.replace(subprocess, "check_output", self.unexpected)
        self.replace(subprocess, "run", self.unexpected)

    def unexpected(self, *args, **kwargs):
        self.fail(f"Unexpected external call: {args!r}")

    def replace(self, module, name, value):
        replacement = patch.object(module, name, value)
        self.addCleanup(replacement.stop)
        return replacement.start()

    def temporary_folder(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        return Path(folder.name)

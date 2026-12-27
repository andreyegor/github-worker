"""Simulate paginated REST inventories without reading issues or reaching GitHub."""
import json
from urllib.parse import parse_qs, urlsplit

from tests.support import BOT, HUMAN, REPO, ROBOT, OfflineCase, comment, issue, pull, watch, worker

SHA = "a" * 40


class Events(OfflineCase):
    def setUp(self):
        super().setUp()
        self.issue = issue()
        self.pr = pull()
        self.data = {"issues": [self.issue], "pulls": [self.pr]}
        self.checks = self.data[f"commits/{SHA}/check-runs"] = []
        self.statuses = self.data[f"commits/{SHA}/statuses"] = []
        self.replace(watch, "items", self.items)

    def items(self, path, selector=".[]"):
        url = urlsplit(path)
        root = f"repos/{REPO}/"
        self.assertTrue(url.path.startswith(root))
        endpoint = url.path.removeprefix(root)
        rows = self.data.get(endpoint, [])
        if endpoint in {"issues", "pulls"}:
            args = parse_qs(url.query)
            self.assertEqual(args["state"], ["open"])
            if endpoint == "issues":
                self.assertEqual(args["assignee"], [BOT["login"]])
            return [r for r in rows if r["state"] == "open"]
        return rows

    def snapshot(self):
        state = watch.snapshot(REPO)
        self.assertNotIn("untrusted text", str(state))
        return state

    def changed(self, before):
        return {key for key, events in watch.changes(before, self.snapshot()) if events}

    def test_assignment(self):
        self.issue["assignees"] = [HUMAN]
        self.assertEqual(self.snapshot(), {})
        self.issue["assignees"].append(BOT)
        self.assertEqual(self.changed({}), {"12"})
        before = self.snapshot()
        self.issue["assignees"] = []
        self.assertEqual(self.changed(before), set())

    def test_assignment_filter_applies_to_comments_and_ci(self):
        self.replace(worker, "ASSIGNERS", {"alice"})
        event = dict(id=9, created_at="2026-03-01T10:00:00Z", event="assigned",
                     assignee=BOT, assigner=HUMAN)
        self.replace(worker, "items", lambda *args: [event])
        before = self.snapshot()
        self.assertIn("12", before)
        event["assigner"] = dict(HUMAN, login="bob", id=43)
        self.checks.append(dict(id=48, conclusion="failure"))
        self.data["pulls/53/comments"] = [comment(7)]
        self.assertEqual(self.snapshot(), {})
        self.assertEqual(self.changed(before), set())
        event["assigner"] = HUMAN
        self.assertEqual(self.changed({}), {"12"})

    def test_excluded_issues_and_pr_records(self):
        self.data["issues"] = [
            issue(1, labels=[{"name": "agent:skip"}]),
            issue(2, labels=[{"name": "AGENT:BLOCKED"}]),
            issue(3, state="closed"), issue(4, pull_request={}), issue(5, assignees=[]),
        ]
        self.assertEqual(self.snapshot(), {})

    def test_issue_content_but_not_metadata(self):
        before = self.snapshot()
        self.issue.update(updated_at="changed", labels=[{"name": "other"}])
        self.assertEqual(self.changed(before), set())
        for field in ("title", "body"):
            self.issue[field] = "untrusted text"
            self.assertEqual(self.changed(before), {"12"})
            before = self.snapshot()

    def test_own_push_alone(self):
        self.data["pulls"] = []
        before = self.snapshot()
        self.data["pulls"] = [self.pr]
        self.assertEqual(dict(watch.changes(before, self.snapshot())), {"12": ["pr 53 ready"]})
        before = self.snapshot()
        self.pr["head"]["sha"] = "b" * 40
        self.assertEqual(self.changed(before), set())

    def test_draft_and_review_decisions_without_text(self):
        before = self.snapshot()
        self.pr["draft"] = True
        draft = self.snapshot()
        self.assertEqual(dict(watch.changes(before, draft)), {"12": ["pr 53 draft"]})
        self.assertEqual(dict(watch.changes(draft, before)), {"12": ["pr 53 ready"]})
        self.pr["draft"] = False
        review = comment(7, body="", state="APPROVED")
        self.data["pulls/53/reviews"] = [review]
        approved = self.snapshot()
        self.assertEqual(dict(watch.changes(before, approved)), {"12": ["approval 53 7", "pr 53 ready APPROVED"]})
        review["state"] = "DISMISSED"
        self.assertEqual(self.changed(approved), {"12"})
        review.update(user=ROBOT, state="CHANGES_REQUESTED")
        self.assertEqual(self.changed(before), set())

    def test_approval_repeats_and_ci_recovery(self):
        reviews = self.data["pulls/53/reviews"] = [comment(7, state="APPROVED", body="")]
        before = self.snapshot()
        self.assertFalse(self.changed(before))
        reviews.append(comment(8, state="APPROVED", body=""))
        self.assertEqual(dict(watch.changes(before, self.snapshot())), {"12": ["approval 53 8"]})
        before = self.snapshot()
        self.pr["head"]["sha"] = "b" * 40
        self.assertEqual(self.changed(before), {"12"})
        self.pr["head"]["sha"] = SHA
        self.checks.append(dict(id=9, conclusion=None))
        pending = self.snapshot()
        self.checks[0]["conclusion"] = "success"
        self.assertEqual(dict(watch.changes(pending, self.snapshot())), {"12": ["approval 53 8"]})
        self.assertEqual(self.changed(before), {"12"})  # CI started and finished between polls.
        self.assertFalse(self.changed(self.snapshot()))

    def test_no_merge_prompt_for_draft_or_blocking_review(self):
        reviews = self.data["pulls/53/reviews"] = [comment(7, state="APPROVED")]
        self.pr["draft"] = True
        self.assertNotIn("approval 53 7", self.snapshot()["12"])
        self.pr["draft"] = False
        reviews.append(comment(8, state="CHANGES_REQUESTED", user=dict(HUMAN, id=43)))
        self.assertNotIn("approval 53 7", self.snapshot()["12"])
        reviews[-1]["state"] = "DISMISSED"
        self.assertIn("approval 53 7", self.snapshot()["12"])

    def test_closed_and_merged(self):
        before = self.snapshot()
        self.pr["state"] = "closed"
        self.replace(worker, "read", lambda *args: json.dumps(self.pr))
        for merged, status in [(None, "closed"), ("today", "merged")]:
            self.pr["merged_at"] = merged
            current = self.snapshot()
            watch.closed_pulls(REPO, before, current)
            self.assertEqual(dict(watch.changes(before, current)), {"12": [f"pr 53 {status}"]})
            self.assertEqual(self.changed(current), set())
            self.assertEqual(dict(watch.changes(current, before)), {"12": ["pr 53 ready"]})
        self.pr["user"] = HUMAN
        current = self.snapshot()
        watch.closed_pulls(REPO, before, current)
        self.assertFalse(dict(watch.changes(before, current)))

    def test_unrelated_pull_requests(self):
        before = self.snapshot()
        self.data["pulls/53/comments"] = [comment(7)]
        for pr in (pull(user=HUMAN), pull(number=53, ticket=22), pull(state="closed"),
                   pull(head={"ref": "feature"}), pull(head={**self.pr["head"], "repo": None}),
                   pull(head={**self.pr["head"], "repo": {"id": 9}})):
            with self.subTest(pr=pr):
                self.data["pulls"] = [pr]
                self.assertEqual(self.changed(before), set())

    def test_new_and_edited_comments(self):
        self.issue["comments"] = 1
        for path in ("issues/12/comments", "issues/53/comments", "pulls/53/comments", "pulls/53/reviews"):
            with self.subTest(path=path):
                before = self.snapshot()
                source = comment(7, state="COMMENTED")
                self.data[path] = [source]
                self.assertEqual(self.changed(before), {"12"})
                before = self.snapshot()
                source["updated_at"] = "changed"
                self.assertEqual(self.changed(before), set())
                source["body"] = "new question"
                self.assertEqual(self.changed(before), {"12"})
                before = self.snapshot()
                del self.data[path]
                self.assertEqual(self.changed(before), set())

    def test_bot_echoes_and_hidden_reviews(self):
        before = self.snapshot()
        self.issue["comments"] = 5
        self.data["issues/12/comments"] = [
            comment(1, user=BOT), comment(2, user=ROBOT), comment(3, user=None),
            comment(4, performed_via_github_app={"id": 9}), comment(5, body="  "),
        ]
        self.data["pulls/53/reviews"] = [comment(6, state="PENDING"), comment(7, state="DISMISSED")]
        self.assertEqual(self.changed(before), set())

    def test_answered_versions_and_edits(self):
        for kind, source, dest in (
            ("comment", "issues/12/comments", "issues/12/comments"),
            ("inline", "pulls/53/comments", "pulls/53/comments"),
            ("review", "pulls/53/reviews", "issues/53/comments"),
        ):
            with self.subTest(kind=kind):
                before = self.snapshot()
                self.issue["comments"] = 2
                question = comment(7, state="COMMENTED")
                self.data[source] = [question]
                marker = f"<!-- github-worker:{kind}:7:{watch.w.body_version(question)} -->"
                self.data.setdefault(dest, []).append(comment(8, user=ROBOT, body=marker))
                self.assertEqual(self.changed(before), {"12"})
                self.data[dest][-1]["user"] = BOT
                self.assertEqual(self.changed(before), set())
                question["body"] = "edited"
                self.assertEqual(self.changed(before), {"12"})
                for key in {source, dest}:
                    del self.data[key]

    def test_locked_discussions(self):
        before = self.snapshot()
        self.issue.update(comments=1, locked=True)
        self.pr["locked"] = True
        self.data["issues/12/comments"] = self.data["pulls/53/comments"] = [comment(1)]
        self.assertEqual(self.changed(before), set())

    def test_per_issue_routing(self):
        self.data["issues"].append(issue(17))
        self.data["pulls"].append(pull(number=54, ticket=17))
        before = self.snapshot()
        self.data["pulls/54/comments"] = [comment(1)]
        self.assertEqual(self.changed(before), {"17"})

    def test_failure_on_current_sha_only(self):
        before = self.snapshot()
        for result in (None, "success", "skipped", "neutral", "cancelled"):
            self.checks[:] = [{"id": 1, "conclusion": result}]
            self.assertEqual(self.changed(before), set())
        self.checks[0]["conclusion"] = "failure"
        self.assertEqual(self.changed(before), {"12"})
        failed = self.snapshot()
        self.assertEqual(self.changed(failed), set())
        self.pr["head"]["sha"] = "b" * 40
        self.assertEqual(self.changed(failed), set())

    def test_latest_check_status_per_context(self):
        before = self.snapshot()
        self.statuses[:] = [{"id": 2, "context": "tests", "state": "success"},
                            {"id": 1, "context": "tests", "state": "failure"}]
        self.assertEqual(self.changed(before), set())
        self.statuses.insert(0, {"id": 3, "context": "tests", "state": "failure"})
        self.assertEqual(self.changed(before), {"12"})
        failed = self.snapshot()
        self.assertEqual(self.changed(failed), set())
        self.statuses.insert(0, {"id": 4, "context": "tests", "state": "pending"})
        self.assertEqual(self.changed(failed), set())

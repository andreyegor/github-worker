"""GitHub Projects draft conversion with no external writes."""
import json
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import Mock, patch

from tests.support import BOT, HUMAN, REPO, OfflineCase, issue, watch, worker


class Drafts(OfflineCase):
    def setUp(self):
        super().setUp()
        self.folder = self.temporary_folder()
        self.replace(worker, "ASSIGNERS", {"alice"})
        for obj, values in ((worker.GH, {"draft_project": {"repo": REPO, "id": "PVT_1"}}),
                            (watch.AUTOMATION, {"state_dir": str(self.folder)})):
            changes = patch.dict(obj, values)
            changes.start()
            self.addCleanup(changes.stop)
        self.log = worker.draft_log(REPO)
        self.subscription = self.replace(watch.budget, "subscription", Mock(return_value={"blocked": False}))
        self.graph = self.replace(watch, "graphql", Mock())
        self.ticket = issue(user=BOT, node_id="I_1", created_at="now")
        self.assignment = dict(id=1, created_at="now", event="assigned", assignee=BOT, assigner=BOT)
        self.history = [self.assignment]
        self.replace(worker, "items", lambda *args: self.history)

    def card(self, name, creator=HUMAN, assigned=True, archived=False):
        users = [{"databaseId": BOT["id"]}] if assigned else []
        return dict(id=name, isArchived=archived, content=dict(creator=creator, assignees=dict(nodes=users)))

    def page(self, *cards, more=False):
        return {"node": dict(closed=False, repositories=dict(nodes=[dict(id="R_1", nameWithOwner=REPO)]),
                             items=dict(nodes=list(cards), pageInfo=dict(hasNextPage=more, endCursor="next")))}

    def converted(self, number):
        return {"convertProjectV2DraftIssueItemToIssue": {"item": {
            "content": {"id": f"I_{number}", "number": number}}}}

    def allowed(self):
        return worker.eligible(f"repos/{REPO}", self.ticket)

    def test_self_assignment_requires_bot_author_and_latest_assignment(self):
        self.assertTrue(self.allowed())
        self.log.write_text(json.dumps({"I_other": {"creator": "other"}}))
        self.history.append(dict(self.assignment, id=2, created_at="tomorrow"))
        self.assertTrue(self.allowed())
        self.ticket["user"] = HUMAN
        self.assertFalse(self.allowed())
        self.ticket["user"] = BOT
        self.history.append(dict(self.assignment, id=3, created_at="tomorrow",
                                 assigner=dict(HUMAN, login="other")))
        self.assertFalse(self.allowed())

    def test_pages_filter_and_initial_assignment(self):
        self.graph.side_effect = [
            self.page(self.card("a"), self.card("b", assigned=False), self.card("c", archived=True),
                      self.card("d", creator={"login": "other"}), more=True),
            self.page(self.card("e", creator=BOT)), self.converted(1), self.converted(2)]
        with redirect_stdout(StringIO()):
            watch.convert_drafts(REPO, self.log)
        calls = self.graph.call_args_list
        self.assertEqual(calls[1].kwargs["cursor"], "next")
        self.assertEqual([c.kwargs for c in calls[2:]],
                         [dict(item="a", repository="R_1"), dict(item="e", repository="R_1")])
        self.assertEqual(set(json.loads(self.log.read_text())), {"I_1", "I_2"})
        self.assertTrue(self.allowed())
        with patch.object(worker, "ASSIGNERS", {"bob"}):
            self.assertFalse(self.allowed())
        self.history.append(dict(self.assignment, id=2))
        self.assertFalse(self.allowed())
        self.history.append(dict(self.assignment, id=3, assigner=HUMAN))
        self.assertTrue(self.allowed())

    def test_recover_lost_response_without_second_mutation(self):
        self.graph.side_effect = [self.page(self.card("a")), TimeoutError(),
                                  {"node": {"type": "ISSUE", "content": {"id": "I_1", "number": 12, "repository": {"id": "R_1"}}}},
                                  self.page()]
        with self.assertRaises(TimeoutError):
            watch.convert_drafts(REPO, self.log)
        self.assertFalse(self.allowed())
        self.assertEqual(watch.convert_drafts(REPO, self.log), {"12": "I_1"})
        self.assertTrue(self.allowed())
        self.assertEqual(sum("mutation" in c.args[0] for c in self.graph.call_args_list), 1)

    def test_tick_converts_before_dispatch_and_respects_budget(self):
        path = self.folder / "project.json"
        worker.save(path, {"repo": REPO, "seen": {}, "threads": {}, "checking": {}})
        self.graph.side_effect = [self.page(self.card("a")), self.page(self.card("a")), self.converted(12)]
        self.ticket["node_id"] = "I_12"
        self.replace(watch, "items", lambda url: [self.ticket] if "/issues?" in url and self.log.exists() else [])
        bb = self.replace(watch, "bb", Mock(return_value={"id": "thr_12"}))
        self.subscription.return_value = {"blocked": True}
        watch.tick(path, "proj_test", REPO)
        self.assertFalse(self.log.exists())
        bb.assert_not_called()
        self.subscription.return_value = {"blocked": False}
        with redirect_stdout(StringIO()):
            watch.tick(path, "proj_test", REPO)
        bb.assert_called_once()
        self.assertEqual(bb.call_args.args[:2], ("thread", "spawn"))
        self.assertIn("issue #12", bb.call_args.kwargs["message"])
        self.assertEqual(json.loads(path.read_text())["threads"], {"12": "thr_12"})

    def test_new_issues_missing_from_list_or_assignment_history(self):
        path = self.folder / "project.json"
        worker.save(path, {"repo": REPO, "seen": {}, "threads": {}, "checking": {}})
        self.graph.side_effect = [self.page(self.card("a"), self.card("b")), self.converted(12), self.converted(13)]
        tickets = {str(n): dict(self.ticket, number=n, node_id=f"I_{n}") for n in (12, 13)}
        self.replace(watch, "items", lambda url: [tickets["12"]] if "/issues?" in url else [])
        self.replace(worker, "items", Mock(side_effect=[[], self.history, self.history]))
        self.replace(worker, "read", lambda *args: json.dumps(tickets[args[-1].split("/")[-1]]))
        bb = self.replace(watch, "bb", Mock(side_effect=[{"id": "thr_12"}, {"id": "thr_13"}]))
        with redirect_stdout(StringIO()):
            watch.tick(path, "proj_test", REPO)
        self.assertEqual(json.loads(path.read_text())["threads"], {"12": "thr_12", "13": "thr_13"})
        self.assertEqual(bb.call_count, 2)

    def test_recheck_waits_for_assignment_and_rejects_mismatched_id(self):
        worker.save(self.log, {"I_1": {"creator": "alice"}})
        self.replace(worker, "read", Mock(return_value=json.dumps(self.ticket)))
        self.replace(worker, "items", Mock(side_effect=[[], self.history]))
        current = {}
        with patch.object(watch.time, "sleep") as sleep:
            watch.check_converted(REPO, current, {"12": "I_1"})
            sleep.assert_called_once_with(2)
        self.assertIn("12", current)
        current.clear()
        with patch.object(watch.time, "sleep"), redirect_stdout(StringIO()):
            watch.check_converted(REPO, current, {"12": "I_other"})
        self.assertFalse(current)

    def test_unlinked_repository_and_first_poll_do_not_convert(self):
        self.assertIsNone(worker.draft_log("org/other"))
        with patch.object(watch, "snapshot", return_value={}):
            watch.tick(self.folder / "project.json", "proj_test", REPO)
        self.graph.assert_not_called()
        self.graph.return_value = self.page(self.card("a"))
        with self.assertRaises(SystemExit):
            watch.assigned_drafts("org/other")
        self.assertFalse(self.log.exists())

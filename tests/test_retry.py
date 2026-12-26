"""Verify subscription retry decisions without contacting BB."""
from time import time
from unittest.mock import Mock, patch

from tests.support import OfflineCase, watch


class Retry(OfflineCase):
    def setUp(self):
        super().setUp()
        now = int(time() * 1000)
        self.past, self.future = now - 86_400_000, now + 86_400_000
        self.failed = dict(turnRequestId="request", inputAccepted=True, retryQueued=False)
        self.thread = dict(id="thr_test", status="error", queuedMessageCount=0, failedTurn=self.failed)
        self.diagnostic = dict(requestId="request", observedAt=self.past - 86_400_000,
                               availability=dict(kind="not-routed"),
                               decision=dict(kind="decline", reason="beyond-maximum-wait"))
        self.replace(watch, "bb", self.bb)
        self.query = self.replace(watch.budget, "query", Mock(side_effect=self.unexpected))

    def bb(self, *args):
        if args == ("thread", "show", "thr_test"):
            return {"thread": self.thread}
        self.assertEqual(args, ("provider-retry", "explain", "thr_test"))
        return {"diagnostic": self.diagnostic}

    def test_existing_queue_takes_priority(self):
        for obj, change in ((self.thread, {"queuedMessageCount": 1}), (self.failed, {"retryQueued": True})):
            with patch.dict(obj, change):
                self.assertEqual(watch.retry_request("thr_test"), "")

    def test_other_failures_and_stale_decisions_are_not_retried(self):
        with patch.dict(self.diagnostic, requestId="previous"):
            self.assertIsNone(watch.retry_request("thr_test"))
        for reason in ("not-retryable", "attempts-exhausted", "not-resettable"):
            with patch.dict(self.diagnostic["decision"], reason=reason):
                self.assertIsNone(watch.retry_request("thr_test"))

    def test_pool_uses_its_own_reset_time(self):
        for reset, expected in ((self.future, ""), (self.past, "request")):
            self.diagnostic["availability"] = dict(kind="blocked", retryAt=reset)
            self.assertEqual(watch.retry_request("thr_test"), expected)

    def test_wait_for_last_blocked_window_of_latest_snapshot(self):
        def event(seq, *resets):
            windows = [dict(status="blocked", resetsAtMs=reset) for reset in resets]
            windows.append(dict(status="allowed", resetsAtMs=self.future))
            limits = dict(status="blocked", kind="subscription-window", windows=windows)
            return dict(seq=seq, type="provider/rateLimits/updated", data={"rateLimits": limits})

        self.query.side_effect = None
        self.query.return_value = [event(1, self.past), event(2, self.past, self.future)]
        self.assertEqual(watch.retry_request("thr_test"), "")
        self.query.assert_called_once_with(watch.w.CONFIG, "thread", "log", "thr_test", "--all")
        self.query.return_value.append(event(3, self.past))
        self.assertEqual(watch.retry_request("thr_test"), "request")

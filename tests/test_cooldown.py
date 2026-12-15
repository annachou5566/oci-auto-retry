import os
import unittest
from unittest.mock import patch
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import hunter_cooldown as c
import retry_oci as h


def state(**kw):
    return dict({"version": 1, "not_before": 0, "strikes": 0, "lease": ""}, **kw)


class Cooldown(unittest.TestCase):
    def test_retry_after_seconds_and_long_wait(self):
        self.assertEqual(c.rate_limit_deadline({"rEtRy-AfTeR": "900"}, 0, 1000), (1900, 1, "Retry-After"))
        self.assertEqual(c.rate_limit_deadline({"Retry-After": "172800"}, 2, 1000), (173800, 3, "Retry-After"))

    def test_retry_after_http_date(self):
        due = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(c.rate_limit_deadline({"Retry-After": "Tue, 15 Dec 2026 12:00:00 GMT"}, 1, due.timestamp()-600), (int(due.timestamp()), 2, "Retry-After"))

    def test_fallback_backoff_and_invalid_header(self):
        self.assertEqual(c.rate_limit_deadline({}, 0, 1000), (2800, 1, "fallback"))
        self.assertEqual(c.rate_limit_deadline({}, 1, 1000), (4600, 2, "fallback"))
        self.assertEqual(c.rate_limit_deadline({}, 6, 1000), (87400, 6, "fallback"))
        for value in ("", "-1", "soon"):
            with self.assertRaises(ValueError):
                c.rate_limit_deadline({"Retry-After": value}, 0, 1000)

    def test_gate_and_minimum_spacing(self):
        self.assertIsNone(c.claim(state(not_before=1300), "2:1", 1299))
        claimed = c.claim(state(), "2:1", 1000)
        self.assertEqual(claimed, state(not_before=1300, lease="2:1"))
        done = c.complete(claimed, "2:1", "NO_CAPACITY")
        self.assertIsNone(c.claim(done, "3:1", 1299))
        self.assertIsNotNone(c.claim(done, "3:1", 1300))

    def test_early_tick_waits_and_claims_fresh_state(self):
        old = state(not_before=1300)
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "2", "GITHUB_RUN_ATTEMPT": "1"}), \
             patch.object(c, "load", side_effect=[(old, "old", "state"), (old, "fresh", "state")]) as load, \
             patch.object(c.time, "time", side_effect=[1282, 1300]), \
             patch.object(c.time, "sleep") as sleep, patch.object(c, "save") as save, \
             patch.object(c, "output") as output:
            c.main("begin")
            sleep.assert_called_once_with(18)
            self.assertEqual(load.call_count, 2)
            save.assert_called_once_with(state(not_before=1600, lease="2:1"), "fresh", "state")
            output.assert_any_call("allowed", "true")

    def test_wait_does_not_override_refreshed_deadline(self):
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "2", "GITHUB_RUN_ATTEMPT": "1"}), \
             patch.object(c, "load", side_effect=[(state(not_before=1300), "old", "state"),
                                                 (state(not_before=1900, strikes=1), "fresh", "state")]), \
             patch.object(c.time, "time", side_effect=[1282, 1300]), \
             patch.object(c.time, "sleep") as sleep, patch.object(c, "save") as save, \
             patch.object(c, "output") as output:
            c.main("begin")
            sleep.assert_called_once_with(18)
            save.assert_not_called()
            output.assert_any_call("outcome", "COOLDOWN")

    def test_skip_large_gap_or_active_rate_limit(self):
        for deadline, strikes in ((1343, 0), (1300, 1)):
            with self.subTest(deadline=deadline, strikes=strikes), \
                 patch.dict(os.environ, {"GITHUB_RUN_ID": "2", "GITHUB_RUN_ATTEMPT": "1"}), \
                 patch.object(c, "load", return_value=(state(not_before=deadline, strikes=strikes), "old", "state")), \
                 patch.object(c.time, "time", return_value=1282), \
                 patch.object(c.time, "sleep") as sleep, patch.object(c, "save") as save, \
                 patch.object(c, "output") as output:
                c.main("begin")
                sleep.assert_not_called()
                save.assert_not_called()
                output.assert_any_call("outcome", "COOLDOWN")

    def test_persist_rate_limit_across_runs(self):
        claimed = c.claim(state(), "1:1", 1000)
        done = c.complete(claimed, "1:1", "RATE_LIMIT", "4600", "1")
        self.assertEqual(done, state(not_before=4600, strikes=1))
        self.assertIsNone(c.claim(done, "2:1", 4599))
        resumed = c.claim(done, "3:1", 4600)
        self.assertEqual(c.complete(resumed, "3:1", "NO_CAPACITY")["strikes"], 0)

    def test_cannot_shorten_deadline_or_clear_uncertain_lease(self):
        claimed = c.claim(state(), "1:1", 1000)
        self.assertEqual(c.complete(claimed, "1:1", "RATE_LIMIT", "1001", "1")["not_before"], 1300)
        for outcome in ("", "REVIEW_REQUIRED", "ERROR"):
            with self.assertRaises(ValueError):
                c.complete(claimed, "1:1", outcome)
        with self.assertRaises(ValueError):
            c.complete(claimed, "1:1", "RATE_LIMIT")
        with self.assertRaises(ValueError):
            c.claim(claimed, "2:1", 1000000)

    def test_main_catches_read_or_launch_429(self):
        error = h.oci.exceptions.ServiceError(429, "TooManyRequests", {"retry-after": "600"}, "throttled")
        env = {"OCI_HUNTER_MODE": "audit", "OCI_HUNTER_SSH_PUBLIC_KEY": "", "OCI_COOLDOWN_STRIKES": "0", "GITHUB_OUTPUT": ""}
        with patch.dict(os.environ, env), patch.object(h, "config", return_value={}), patch.object(h, "run", side_effect=error) as run:
            self.assertEqual(h.main(), "RATE_LIMIT")
            run.assert_called_once()

    def test_pagination_stops_at_first_throttle(self):
        calls = []
        def read(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return NS(data=[1], next_page="next")
            raise h.oci.exceptions.ServiceError(429, "TooManyRequests", {}, "throttled")
        with self.assertRaises(h.oci.exceptions.ServiceError):
            h.all_rows(read)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["page"], "next")
        self.assertIsInstance(calls[1]["retry_strategy"], h.oci.retry.NoneRetryStrategy)


if __name__ == "__main__":
    unittest.main()

"""No real accounts. A fresh loopback REST fixture per test."""
from copy import deepcopy
from datetime import timedelta
import json
import socket
import unittest
from unittest.mock import patch

from kiwoom_adapter import LoopbackAdapter, Unknown, notices
from kiwoom_fixture import Fixture
from kiwoom_orders import Trial, _proposal, _result, example, simulate


class OrderWireTests(unittest.TestCase):
    def trial(self, scenario="normal"):
        fixture = self.enterContext(Fixture(scenario).running())
        trial = Trial(fixture, _proposal(example()), _result(scenario))
        self.addCleanup(lambda: trial.ledger.close())
        return fixture, trial

    def test_accept_fill_amend_cancel_query_and_no_outside_connections(self):
        connections = []
        connect = socket.socket.connect

        def local_only(sock, address):
            self.assertEqual(address[0], "127.0.0.1")
            connections.append(address)
            return connect(sock, address)

        with patch.object(socket.socket, "connect", local_only):
            result = simulate(example())
        self.assertEqual(len(set(connections)), 1)
        self.assertEqual(len(connections), len(result["api_ids"]))
        self.assertEqual(result["api_ids"][1:4], ["kt10000", "kt10002", "kt10003"])
        self.assertEqual(result["api_ids"].count("kt00009"), 3)
        self.assertEqual(result["api_ids"][-3:], ["ka10075", "kt00018", "kt00001"])
        self.assertTrue(result["locked"] and result["reconciled"] and result["restarted"])
        self.assertEqual((result["local_requests"], result["external_requests"]), (3, 0))
        self.assertEqual((result["qty"], result["filled"], result["cancelled"]), (10, 2, 8))
        self.assertEqual((result["fees"], result["cash"], result["reserved"]), (182, 9816518, 0))
        self.assertEqual(result["fill_ids"], ["0000002", "0000004"])
        self.assertEqual((result["notifications"], result["duplicates"]), (6, 1))
        self.assertGreaterEqual(result["elapsed_ms"], 200 * (len(result["api_ids"]) - 1))
        self.assertEqual(result, simulate(example()))

    def test_rejected_only_releases_after_complete_negative_query(self):
        fixture, trial = self.trial("reject")
        trial.issue("submit")
        self.assertEqual(trial.ledger.snapshot()["reserved"], 917917)
        trial.restart()
        trial.reconcile()
        self.assertTrue(trial.out["reconciled"])
        self.assertEqual(trial.ledger.snapshot()["reserved"], 0)
        self.assertEqual(fixture.calls.count("kt10000"), 1)

    def test_dropped_response_recovery_with_no_resend(self):
        result = simulate(example(), "unknown")
        self.assertTrue(result["locked"] and result["restarted"] and result["reconciled"])
        self.assertEqual(result["api_ids"].count("kt10000"), 1)
        self.assertEqual((result["filled"], result["cash"], result["reserved"]), (1, 9908209, 826125))
        self.assertEqual([e["kind"] for e in result["events"]],
                         ["submitted", "unknown", "restarted", "accepted", "fill", "reconciled"])

    def test_untrusted_inputs_do_not_open_a_socket(self):
        with patch.object(socket, "socket", side_effect=AssertionError):
            self.assertEqual(simulate(example(), "blocked")["local_requests"], 0)
            for key, value in [("source", "stream"), ("run_id", 7), ("rehearsal", False),
                               ("local_permit", None), ("external_requests", 1), ("consumed", "done")]:
                result = simulate(dict(example(), **{key: value}))
                self.assertEqual(result["api_ids"], [])
            with self.assertRaises(ValueError):
                simulate(example(), "live")
            with self.assertRaises(ValueError):
                LoopbackAdapter(object())

    def test_decision_and_command_are_single_use(self):
        used = set()
        first = simulate(example(), used=used)
        self.assertTrue(first["reconciled"])
        self.assertFalse(simulate(example(), "reject", used=used)["api_ids"])
        fixture, trial = self.trial()
        trial.issue("submit")
        trial.receive()
        with self.assertRaises(ValueError):
            trial.issue("submit")
        trial.restart()
        with self.assertRaises(ValueError):
            trial.issue("amend")
        trial.reconcile()
        self.assertEqual(fixture.calls.count("kt10000"), 1)
        self.assertNotIn("kt10002", fixture.calls)

    def test_krx_limit_sell_checks_available_shares_and_tax(self):
        server, trial = self.trial()
        wire = trial.wire
        wire.send("submit", "buy", "005930", 3, 90000, allowed=lambda: True)
        server.fill(3)
        # Overselling is rejected by the separate exchange, not silently clipped.
        self.assertIsNone(wire.send("submit", "sell", "005930", 4, 90000, allowed=lambda: True))
        wire.send("submit", "sell", "005930", 2, 91000, allowed=lambda: True)
        before = wire.query()
        self.assertEqual(before["sellable"], {"005930": 1})
        server.fill(1)
        server.fill(1)
        event, remaining = notices(server.notices[-1])[0]
        self.assertEqual((event.side, remaining, event.units, event.fee, event.tax), ("sell", 0, 1, 91, 182))
        self.assertEqual(server.notices[-1]["data"][0]["values"]["911"], "2")
        after = wire.query()
        self.assertEqual(after["cash"], 10000000 - 270270 + 2 * (91000 - 91 - 182))
        self.assertEqual(after["positions"], {"005930": 1})
        self.assertEqual(after["pending"], {})
        self.assertIn("kt10001", server.calls)

    def test_token_renewal_and_read_only_retry_do_not_leak_auth(self):
        server, trial = self.trial()
        wire = trial.wire
        wire.connect()
        first = wire.token
        server.elapsed_ms += 3590 * 1000
        wire.connect()
        self.assertNotEqual(first, wire.token)
        server.token = None  # Invalidate the session between local expiry checks.
        wire.query()
        self.assertEqual(server.calls.count("au10001"), 3)
        self.assertEqual(server.calls.count("kt00009"), 2)
        self.assertFalse(any(t in json.dumps(trial.out) for t in (server.nonce, first, wire.token)))

    def test_expired_token_on_mutation_never_retries_or_releases(self):
        server, trial = self.trial()
        trial.wire.connect()
        server.token = None
        trial.issue("submit")
        self.assertTrue(trial.stopped)
        trial.restart()
        with self.assertRaises(ValueError):
            trial.reconcile()
        self.assertEqual(server.calls.count("kt10000"), 1)
        self.assertEqual(trial.ledger.snapshot()["reserved"], 917917)

    def test_recheck_deadline_after_auth_prevents_late_order(self):
        server, trial = self.trial()
        server.elapsed_ms = 4900
        with self.assertRaises(ValueError):
            trial.issue("submit")
        self.assertEqual(server.calls, ["au10001"])

    def test_raw_order_fields_constrained_before_auth(self):
        server, trial = self.trial()
        for args in [("invalid", "buy", "000660", 1, 80000), ("submit", "buy", "000660", True, 80000),
                     ("submit", "buy", "000660_NX", 1, 80000), ("submit", "buy", "000660", 11, 80000),
                     ("submit", "credit", "000660", 1, 80000), ("submit", "sell", "000660", 1, 0)]:
            with self.assertRaises(ValueError):
                trial.wire.send(*args, allowed=lambda: True)
        self.assertEqual(server.calls, [])

    def test_malformed_ack_is_unknown_and_not_repeated(self):
        server, trial = self.trial()
        server.order = lambda api, body: (dict(return_code=0, ord_no="N/A", dmst_stex_tp="KRX"), "")
        with self.assertRaises(Unknown):
            trial.wire.send("submit", "buy", "000660", 1, 91000, allowed=lambda: True)
        self.assertEqual(server.calls.count("kt10000"), 1)

    def test_notification_scope_and_missing_increments(self):
        server, trial = self.trial()
        trial.issue("submit")
        server.fill()
        for field, value in [("9201", "foreign"), ("2134", "2"), ("922", "03"), ("2136", "Y"),
                             ("911", "5"), ("915", "0"), ("909", "0000000"), ("938", "0")]:
            message = deepcopy(server.notices[-1])
            message["data"][0]["values"][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                notices(message)
        message = deepcopy(server.notices[-1])
        message["data"][0]["type"] = "0B"
        with self.assertRaises(ValueError):
            notices(message)

    def test_conflicting_duplicate_never_changes_the_ledger(self):
        server, trial = self.trial()
        trial.issue("submit")
        server.fill(duplicate=True)
        duplicate = server.notices.pop()
        trial.receive()
        before = trial.ledger.statement()
        duplicate["data"][0]["values"]["914"] = "91600"
        server.notices.append(duplicate)
        with self.assertRaises(ValueError):
            trial.receive()
        self.assertTrue(trial.stopped)
        self.assertEqual(trial.ledger.statement(), before)

    def test_missing_fill_rolls_back_recovery_until_complete_statement(self):
        server, trial = self.trial("unknown")
        trial.issue("submit")
        trial.restart()
        before = trial.ledger.statement()
        truncated = trial.wire.query()
        truncated["history"].pop()
        with patch.object(trial.wire, "query", return_value=truncated), self.assertRaises(ValueError):
            trial.reconcile()
        self.assertEqual(trial.ledger.statement(), before)
        self.assertIsNone(trial.out["order_id"])
        self.assertEqual(trial.out["filled"], 0)
        trial.reconcile()
        trial.reconcile()
        self.assertEqual(trial.out["filled"], 1)
        self.assertEqual(server.calls.count("kt10000"), 1)

    def test_account_or_identity_mismatch_leaves_original_reservation(self):
        server, trial = self.trial("unknown")
        trial.issue("submit")
        trial.restart()
        original = trial.ledger.statement()
        for field, wrong in [("cash", 100), ("pending", {}), ("positions", {}), ("sellable", {}),
                             ("available", 0)]:
            mismatch = dict(trial.wire.query(), **{field: wrong})
            with patch.object(trial.wire, "query", return_value=mismatch), self.assertRaises(ValueError):
                trial.reconcile()
            self.assertFalse(trial.out["reconciled"])
            self.assertEqual(trial.ledger.statement(), original)
        ambiguous = trial.wire.query()
        ambiguous["history"].append(ambiguous["history"][0])
        with patch.object(trial.wire, "query", return_value=ambiguous), self.assertRaises(ValueError):
            trial.reconcile()
        self.assertEqual(trial.ledger.snapshot()["reserved"], 917917)

    def test_pagination_cycle_must_not_be_treated_as_complete(self):
        server, trial = self.trial("unknown")
        trial.issue("submit")
        trial.restart()
        page = server.page
        server.page = lambda api, body, key: (page(api, body, "")[0], "1")
        with self.assertRaises(ValueError):
            trial.reconcile()
        self.assertEqual(server.calls.count("kt00009"), 2)
        self.assertEqual(trial.ledger.snapshot()["reserved"], 917917)

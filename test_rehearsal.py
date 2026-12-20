"""Standalone checks on fixed synthetic inputs and the actual 5.1 mock exchange."""
import json
import unittest
from unittest.mock import patch

if __package__:
    from .rehearsal import example, simulate, MockBroker
else:
    from rehearsal import example, simulate, MockBroker


class RehearsalTests(unittest.TestCase):
    def test_order_links_duplicate_amend_cancel_and_restart(self):
        result = simulate(example(), "normal")
        self.assertTrue(result["reconciled"] and result["restarted"] and result["locked"])
        self.assertEqual((result["local_requests"], result["external_requests"]), (3, 0))
        self.assertEqual((result["filled"], result["cancelled"], result["duplicates"]), (2, 8, 1))
        self.assertEqual(result["positions"], {"000660": 2})
        self.assertEqual((result["fees"], result["cash"], result["reserved"]), (182, 9_816_518, 0))
        self.assertEqual((result["elapsed_ms"], result["last_ok"]), (6000, 6))
        self.assertEqual(result["fill_ids"], ["F2", "F4"])
        submit, ack, first, duplicate, amend, second, cancel, restart, matched = result["events"]
        self.assertEqual(submit["request_id"], result["request_id"])
        self.assertEqual([r["decision_id"] for r in result["events"]], [result["decision_id"]] * 9)
        self.assertEqual([e["order_id"] for e in [ack, first, duplicate]], [result["order_id"]] * 3)
        self.assertEqual(first["fill_id"], duplicate["fill_id"])
        self.assertEqual((first["reserved"], duplicate["reserved"]), (826_125, 826_125))
        self.assertEqual(amend["original_order_id"], ack["order_id"])
        self.assertEqual(amend["command_id"], second["request_id"])
        self.assertEqual(second["order_id"], cancel["original_order_id"])
        self.assertEqual(cancel["cancelled_qty"], 8)
        self.assertEqual([e["reserved"] for e in [amend, second, cancel]], [825_224, 733_532, 0])
        self.assertEqual([restart["kind"], matched["kind"]], ["restarted", "reconciled"])

    def test_rejection_releases_reservation(self):
        result = simulate(example(), "reject")
        self.assertEqual([e["kind"] for e in result["events"]],
                         ["submitted", "rejected", "restarted", "reconciled"])
        self.assertEqual([e["reserved"] for e in result["events"]], [917_917, 0, 0, 0])
        self.assertEqual((result["filled"], result["fees"], result["cash"]), (0, 0, 10_000_000))
        self.assertEqual((result["local_requests"], result["external_requests"]), (1, 0))
        self.assertTrue(result["reconciled"])

    def test_uncertain_reply_no_resend_incomplete_then_complete_after_restart(self):
        result = simulate(example(), "unknown")
        self.assertTrue(result["reconciled"] and result["locked"])
        self.assertEqual((result["local_requests"], result["external_requests"]), (1, 0))
        self.assertEqual((result["filled"], result["fees"], result["cash"]), (1, 91, 9_908_209))
        self.assertEqual((result["reserved"], result["available"]), (826_125, 9_082_084))
        self.assertEqual([e["kind"] for e in result["events"]],
                         ["submitted", "unknown", "incomplete", "restarted", "accepted", "fill", "reconciled"])
        self.assertTrue(all(e["reserved"] == 917_917 for e in result["events"][:5]))
        self.assertEqual(result["events"][-2]["at"] - result["events"][-2]["event_at"], 2)

    def test_same_permit_cannot_replay_or_change_scenario(self):
        plan = example()
        used = set()
        first = simulate(plan, "normal", used=used)
        self.assertEqual(used, {first["decision_id"]})
        replay = simulate(json.loads(json.dumps(plan)), "reject", used=used)
        self.assertEqual((replay["local_requests"], replay["external_requests"]), (0, 0))
        self.assertIn("재제출", replay["reason"])
        solo = example()
        self.assertTrue(simulate(solo, "normal")["reconciled"])
        self.assertFalse(simulate(solo, "normal")["events"])

    def test_fixed_inputs_have_deterministic_results(self):
        first = simulate(example(), "normal")
        second = simulate(json.loads(json.dumps(example(), sort_keys=True)), "normal")
        self.assertEqual(first, second)

    def test_observation_stale_unapproved_or_externally_sourced_never_submits(self):
        with patch.object(MockBroker, "submit", side_effect=AssertionError("unexpected submit")):
            with self.assertRaises(ValueError):
                simulate(example(), "unsupported")
            self.assertFalse(simulate(example(), "blocked")["events"])
            for field, value in (("source", "stream"), ("source", "gap"), ("rehearsal", False),
                                 ("version", "future"), ("strategy", "model"), ("local_permit", None),
                                 ("external_requests", 1), ("run_id", "other")):
                output = simulate(dict(example(), **{field: value}), "normal")
                self.assertEqual((output["local_requests"], output["external_requests"]), (0, 0))
                self.assertFalse(output["reconciled"])
                self.assertTrue(output["locked"])
            for field, value in (("locked", True), ("cap", 9), ("day", "2026-12-19"),
                                 ("fee_bps", 0), ("open_orders", [1]), ("positions", {"000660": 1})):
                evaluation = example()
                evaluation["account"][field] = value
                self.assertFalse(simulate(evaluation, "normal")["events"])
            for field, value in (("approved", 8), ("price", 50), ("symbol", "005930"),
                                 ("valid", False), ("action", "sell"), ("completed_at", "late"),
                                 ("requested", 0), ("candidate", False), ("fee", 0)):
                evaluation = example()
                evaluation["rows"][0][field] = value
                self.assertFalse(simulate(evaluation, "normal")["events"])

    def test_bad_final_statement_stays_locked_and_preserves_ledger(self):
        original = MockBroker.advance

        def corrupt(server, seconds=1):
            events = original(server, seconds)
            for event in events:
                if event["kind"] == "account" and event["at"] == 6:
                    event["cash"] += 1
            return events

        with patch.object(MockBroker, "advance", corrupt):
            used = set()
            failed = simulate(example(), "normal", used=used)
            self.assertFalse(failed["reconciled"])
            self.assertTrue(failed["locked"])
            self.assertEqual(failed["cash"], 9_816_518)
            self.assertEqual(simulate(example(), "normal", used=used)["local_requests"], 0)

    def test_non_identical_duplicate_blocks_follow_up_commands(self):
        original = MockBroker.advance

        def corrupt(server, seconds=1):
            events = original(server, seconds)
            if len(events) == 3 and events[1]["kind"] == "fill":
                events[1]["qty"] += 1
            return events

        with patch.object(MockBroker, "advance", corrupt):
            failed = simulate(example(), "normal")
        self.assertFalse(failed["reconciled"])
        self.assertEqual((failed["filled"], failed["local_requests"], failed["external_requests"]), (1, 2, 0))
        self.assertEqual(failed["reserved"], 826_125)


if __name__ == "__main__":
    unittest.main()

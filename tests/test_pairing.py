"""Joint two-piece evening handoff sequencing.

Covers the narrative invariants:

* the flexible early small piece's independent top choice is the wide rack;
* swapping the constraint order lets both pieces be scheduled together and
  the answer never returns only one of them;
* an infeasible piece never drags the feasible one down;
* when capacity holds one, the winner and the loser's reason are explicit;
* approved/completed occupations bind the solver, review candidates do not;
* retrying the same request returns the same arrangement without adding rows;
* an upstream fact update invalidates only the affected piece's arrangement.
"""
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest

from service.application import Application
from service.domain import pottery_turnover as rules
from service.domain.operations import Fact
from service.domain.workflow import ACTIONS, configure
from service.errors import ServiceError
from service.http_api import ApiServer
from service.scenario import load_steps, play
from tests import FIXTURE_DIRECTORY


CATALOG = json.loads((FIXTURE_DIRECTORY / "catalog.json").read_text(encoding="utf-8"))
WINDOW = {"known_at": 1796680000, "start_at": 1796680600, "end_at": 1796683700}
SHARED = {"room": "south", "finish": "matte"}

LARGE_SPEC = {"piece": "jar-large", "ware_cm": 25, "bench_seconds": 230,
              "dry_minimum": 360, "dry_maximum": 660}
SMALL_SPEC = {"piece": "bowl-small", "ware_cm": 12, "bench_seconds": 120,
              "dry_minimum": 180, "dry_maximum": 420}


def catalog_rows():
    # The inverted dirty-window row is quarantined at staging; the domain
    # workbench likewise normalizes only the three valid rows.
    return [rules.normalize(row) for row in CATALOG["rows"][:3]]


def pair_requests():
    return [rules.parse_pair_piece(LARGE_SPEC, SHARED),
            rules.parse_pair_piece(SMALL_SPEC, SHARED)]


def ready_facts(large_event=1, small_event=1, large_status="ready"):
    return {
        "jar-large": Fact(large_event, "jar-large", 1796679988, 1796679988,
                          {"kind": "piece", "status": large_status, "ready_at": 1796676400}),
        "bowl-small": Fact(small_event, "bowl-small", 1796679990, 1796679990,
                           {"kind": "piece", "status": "ready", "ready_at": 1796676500}),
    }


def pair_payload(pair_id="evening-pair", **overrides):
    data = {"pair_id": pair_id, **WINDOW, **SHARED,
            "pieces": [dict(LARGE_SPEC), dict(SMALL_SPEC)]}
    data.update(overrides)
    return data


def build_app(testcase):
    directory = TemporaryDirectory()
    testcase.addCleanup(directory.cleanup)
    path = Path(directory.name) / "pair.sqlite3"
    return Application(path, configure, ACTIONS), path


def seed_catalog(app):
    staged = app.dispatch("stage-glaze-room-calendar", CATALOG)[0]
    assert staged["accepted"] == 3
    published = app.dispatch("publish-glaze-room-calendar",
                             {"feed": CATALOG["feed"], "expected_version": 0,
                              "reason": "test publication"})[0]
    assert published["version"] == 1


def record_fact(app, fact_id, subject, state, expected_event, recorded_at=1796679988):
    return app.dispatch("record-clay-piece-progress", {
        "fact_id": fact_id, "subject": subject,
        "recorded_at": recorded_at, "effective_at": recorded_at,
        "state": state, "expected_event": expected_event})[0]


def seed_two_pieces(app, large_status="ready"):
    large_event = record_fact(
        app, "fact-large-1", "jar-large",
        {"kind": "piece", "status": large_status, "ready_at": 1796676400}, 0,
        recorded_at=1796679988)["event"]
    small_event = record_fact(
        app, "fact-small-1", "bowl-small",
        {"kind": "piece", "status": "ready", "ready_at": 1796676500}, 0,
        recorded_at=1796679990)["event"]
    return large_event, small_event


def approve_holder(app, approved=True):
    """Create a single-piece review that occupies rack-East and bench-A."""
    record_fact(app, "fact-holder-1", "holder-piece",
                {"kind": "piece", "status": "ready", "ready_at": 1796676400}, 0,
                recorded_at=1796680060)
    app.dispatch("recommend-glaze-turnover", {
        "plan_id": "holder-plan", "known_at": 1796680060,
        "start_at": WINDOW["start_at"], "end_at": WINDOW["end_at"],
        "piece": "holder-piece", **SHARED, "ware_cm": 25,
        "bench_seconds": 230, "dry_minimum": 360, "dry_maximum": 660})
    app.dispatch("open-glaze-turnover", {
        "plan_id": "holder-plan", "option_id": "bench-A+rack-East",
        "handoff": "holder-review", "actor": "op-lin", "at": 1796680061})
    if approved:
        app.dispatch("review-glaze-turnover", {
            "handoff": "holder-review", "expected_sequence": 1, "action": "approve",
            "actor": "op-mira", "at": 1796680062, "note": "approved wide rack occupation"})


def overlaps(a, b):
    return a["start_at"] < b["end_at"] and b["start_at"] < a["end_at"]


class JointSolverTests(unittest.TestCase):
    def setUp(self):
        self.rows = catalog_rows()
        self.requests = pair_requests()
        self.large, self.small = self.requests
        self.states = ready_facts()
        self.begin, self.end = WINDOW["start_at"], WINDOW["end_at"]

    def piece(self, result, pid):
        return next(piece for piece in result["pieces"] if piece["piece"] == pid)

    def test_naive_small_first_top_choice_takes_the_wide_rack(self):
        # Identical timing/score on both racks; the option-id tie-break orders
        # rack-East (wide) before rack-too-narrow.  Greedy small-first therefore
        # consumes the wide rack the large piece uniquely needs.
        options, _ = rules.propose(self.rows, self.small, self.states,
                                   self.begin, self.end, [])
        self.assertEqual(options[0]["id"], "bench-A+rack-East")
        large_options, omissions = rules.propose(self.rows, self.large, self.states,
                                                 self.begin, self.end, [])
        self.assertEqual([o["id"] for o in large_options], ["bench-A+rack-East"])
        self.assertEqual(omissions["rack-too-narrow"], "ware_too_large")

    def test_joint_swap_schedules_both_with_large_on_wide_and_small_on_narrow(self):
        result = rules.propose_pair(self.rows, self.requests, self.states,
                                    self.begin, self.end, [])
        self.assertEqual(result["pair_status"], "both_scheduled")
        self.assertEqual(result["status"], "recommendations")
        self.assertEqual(result["priority_order"], ["jar-large", "bowl-small"])
        large = self.piece(result, "jar-large")
        small = self.piece(result, "bowl-small")
        self.assertEqual(large["status"], "scheduled")
        self.assertEqual(small["status"], "scheduled")
        self.assertEqual(large["option"]["id"], "bench-A+rack-East")
        self.assertEqual(small["option"]["id"], "bench-A+rack-too-narrow")
        # The shared bench is sequenced: large claims it first, small starts at
        # the half-open end of large's bench claim (equality is allowed).
        large_bench = next(c for c in large["option"]["claims"] if c["subject"] == "bench-A")
        small_bench = next(c for c in small["option"]["claims"] if c["subject"] == "bench-A")
        self.assertEqual(large_bench["start_at"], 1796680650)
        self.assertEqual(large_bench["end_at"], 1796680940)
        self.assertEqual(small_bench["start_at"], large_bench["end_at"])
        self.assertGreaterEqual(small_bench["end_at"], small_bench["start_at"] + 60)
        # No cross-piece claim overlap on any shared subject.
        for claim_a in large["option"]["claims"]:
            for claim_b in small["option"]["claims"]:
                if claim_a["subject"] == claim_b["subject"]:
                    self.assertFalse(overlaps(claim_a, claim_b))
        # Sequence view is ordered by actual bench start and names the swap.
        self.assertEqual([row["piece"] for row in result["sequence"]],
                         ["jar-large", "bowl-small"])
        self.assertEqual([row["rack"] for row in result["sequence"]],
                         ["rack-East", "rack-too-narrow"])
        # Every claim stays inside the requested window.
        for piece in result["pieces"]:
            for claim in piece["option"]["claims"]:
                self.assertGreaterEqual(claim["start_at"], self.begin)
                self.assertLessEqual(claim["end_at"], self.end)
        self.assertIn("换序", result["summary"])

    def test_missing_completion_for_one_piece_keeps_the_other(self):
        states = {"bowl-small": self.states["bowl-small"]}
        result = rules.propose_pair(self.rows, self.requests, states,
                                    self.begin, self.end, [])
        self.assertEqual(result["pair_status"], "partial")
        self.assertEqual(result["kept"], ["bowl-small"])
        large = self.piece(result, "jar-large")
        small = self.piece(result, "bowl-small")
        self.assertEqual(large["status"], "excluded")
        self.assertEqual(large["reason_code"], "ready_completion_unconfirmed")
        self.assertTrue(large["reason"])
        self.assertEqual(small["status"], "scheduled")
        self.assertIsNotNone(small["option"])

    def test_future_completion_reports_only_that_piece(self):
        states = dict(self.states)
        states["jar-large"] = Fact(
            2, "jar-large", 1796680100, 1796680100,
            {"kind": "piece", "status": "ready", "ready_at": 1796680200})
        result = rules.propose_pair(self.rows, self.requests, states,
                                    self.begin, self.end, [])
        large = self.piece(result, "jar-large")
        self.assertEqual(large["reason_code"], "completion_timestamp_in_future")
        self.assertEqual(self.piece(result, "bowl-small")["status"], "scheduled")

    def test_approved_wide_occupation_keeps_small_on_narrow_and_names_holder(self):
        booked = [
            {"subject": "bench-A", "start_at": 1796680650, "end_at": 1796680940,
             "handoff": "holder-review", "state": "approved"},
            {"subject": "rack-East", "start_at": 1796681000, "end_at": 1796681660,
             "handoff": "holder-review", "state": "approved"},
            {"subject": "holder-piece", "start_at": 1796680650, "end_at": 1796681660,
             "handoff": "holder-review", "state": "approved"},
        ]
        result = rules.propose_pair(self.rows, self.requests, self.states,
                                    self.begin, self.end, booked)
        self.assertEqual(result["pair_status"], "partial")
        self.assertEqual(result["kept"], ["bowl-small"])
        large = self.piece(result, "jar-large")
        small = self.piece(result, "bowl-small")
        self.assertEqual(large["status"], "excluded")
        self.assertEqual(large["reason_code"], "approved_occupation_conflict")
        subjects = {blocker["subject"] for blocker in large["blocked_by"]}
        self.assertIn("rack-East", subjects)
        self.assertTrue(all(blocker.get("handoff") == "holder-review"
                            for blocker in large["blocked_by"]))
        self.assertEqual(small["option"]["id"], "bench-A+rack-too-narrow")
        for claim in small["option"]["claims"]:
            for taken in booked:
                if claim["subject"] == taken["subject"]:
                    self.assertFalse(overlaps(claim, taken))
        self.assertIn("保住", result["summary"])
        self.assertIn("已审批", result["summary"])

    def _tight_rows(self, bench_end=1399):
        return [
            rules.normalize({"id": "bench", "kind": "bench", "room": "south",
                             "finishes": ["matte"], "max_dimension": 100,
                             "start_at": 1000, "end_at": bench_end, "buffer": 0, "priority": 0}),
            rules.normalize({"id": "rack-wide", "kind": "rack", "room": "south",
                             "finishes": ["matte"], "max_dimension": 100,
                             "start_at": 1000, "end_at": 5000, "buffer": 0, "priority": 0}),
            rules.normalize({"id": "rack-narrow", "kind": "rack", "room": "south",
                             "finishes": ["matte"], "max_dimension": 10,
                             "start_at": 1000, "end_at": 5000, "buffer": 0, "priority": 0}),
        ]

    def _tight_states(self):
        return {
            "large": Fact(1, "large", 100, 100,
                          {"kind": "piece", "status": "ready", "ready_at": 50}),
            "small": Fact(1, "small", 100, 100,
                          {"kind": "piece", "status": "ready", "ready_at": 50}),
        }

    def test_tight_bench_only_holds_one_constrained_large_is_protected(self):
        rows = self._tight_rows()
        requests = [
            rules.parse_pair_piece({"piece": "large", "ware_cm": 50, "bench_seconds": 200,
                                    "dry_minimum": 300, "dry_maximum": 600}, SHARED),
            rules.parse_pair_piece({"piece": "small", "ware_cm": 10, "bench_seconds": 200,
                                    "dry_minimum": 60, "dry_maximum": 300}, SHARED),
        ]
        result = rules.propose_pair(rows, requests, self._tight_states(), 0, 100000, [])
        self.assertEqual(result["pair_status"], "partial")
        self.assertEqual(result["kept"], ["large"])
        small = next(p for p in result["pieces"] if p["piece"] == "small")
        self.assertEqual(small["reason_code"], "pair_resource_contention")
        self.assertEqual([c["subject"] for c in small["contested"]], ["bench"])
        self.assertEqual(small["contested"][0]["held_piece"], "large")
        self.assertIn("保住 large", small["reason"])

    def test_earliest_pickup_policy_can_keep_the_early_small(self):
        rows = self._tight_rows()
        requests = [
            rules.parse_pair_piece({"piece": "large", "ware_cm": 50, "bench_seconds": 200,
                                    "dry_minimum": 300, "dry_maximum": 600}, SHARED),
            rules.parse_pair_piece({"piece": "small", "ware_cm": 10, "bench_seconds": 200,
                                    "dry_minimum": 60, "dry_maximum": 300}, SHARED),
        ]
        result = rules.propose_pair(rows, requests, self._tight_states(), 0, 100000, [],
                                    policy="earliest_pickup")
        self.assertEqual(result["kept"], ["small"])
        large = next(p for p in result["pieces"] if p["piece"] == "large")
        self.assertEqual(large["reason_code"], "pair_resource_contention")

    def test_request_order_policy_honours_declared_protection_order(self):
        rows = self._tight_rows()
        requests = [
            rules.parse_pair_piece({"piece": "large", "ware_cm": 50, "bench_seconds": 200,
                                    "dry_minimum": 300, "dry_maximum": 600}, SHARED),
            rules.parse_pair_piece({"piece": "small", "ware_cm": 10, "bench_seconds": 200,
                                    "dry_minimum": 60, "dry_maximum": 300}, SHARED),
        ]
        result = rules.propose_pair(rows, requests, self._tight_states(), 0, 100000, [],
                                    policy="request_order", order=["small", "large"])
        self.assertEqual(result["priority_order"], ["small", "large"])
        self.assertEqual(result["kept"], ["small"])

    def test_pair_input_validation(self):
        with self.assertRaises(ValueError):
            rules.propose_pair(self.rows, self.requests + self.requests[:1],
                               self.states, self.begin, self.end, [])
        dup = [dict(self.large), dict(self.large)]
        with self.assertRaises(ValueError):
            rules.propose_pair(self.rows, dup, self.states, self.begin, self.end, [])
        with self.assertRaises(ValueError):
            rules.propose_pair(self.rows, self.requests, self.states, self.begin,
                               self.end, [], policy="by_luck")

    def test_revalidate_keeps_unaffected_piece_current_after_partner_fact_change(self):
        saved = rules.propose_pair(self.rows, self.requests, self.states,
                                   self.begin, self.end, [])
        changed_states = ready_facts(
            large_event=2, small_event=1,
            large_status="hold")
        checks = rules.revalidate_saved_pair(
            self.rows, self.requests, changed_states, self.begin, self.end, [], saved)
        by_pid = {check["piece"]: check for check in checks}
        self.assertEqual(by_pid["jar-large"]["validity"], "fact_changed")
        self.assertEqual(by_pid["bowl-small"]["validity"], "current")
        self.assertEqual(by_pid["bowl-small"]["option"],
                         self.piece(saved, "bowl-small")["option"])


class PairApplicationTests(unittest.TestCase):
    def setUp(self):
        self.app, self.path = build_app(self)
        seed_catalog(self.app)
        self.large_event, self.small_event = seed_two_pieces(self.app)

    def test_pair_action_saves_and_retries_without_new_arrangement(self):
        first, replayed = self.app.dispatch("recommend-glaze-turnover-pair", pair_payload())
        self.assertFalse(replayed)
        self.assertEqual(first["pair_status"], "both_scheduled")
        self.assertEqual(first["version"], 1)
        # Same request retry: identical saved response, no extra ledger row.
        second, replayed_again = self.app.dispatch(
            "recommend-glaze-turnover-pair", pair_payload())
        self.assertFalse(replayed_again)  # natural-key replay is not a receipt replay
        self.assertEqual(second, first)
        with self.app.storage.connection() as db:
            count = db.execute("SELECT COUNT(*) FROM pair_plans").fetchone()[0]
        self.assertEqual(count, 1)
        shown, _ = self.app.dispatch("inspect-pair-proposal", {"pair_id": "evening-pair"})
        self.assertEqual(shown["pieces"], first["pieces"])
        # Same identifier with changed payload is a conflict, not a new plan.
        with self.assertRaises(ServiceError) as failure:
            self.app.dispatch("recommend-glaze-turnover-pair",
                              pair_payload(known_at=WINDOW["known_at"] + 2))
        self.assertEqual(failure.exception.code, "pair_conflict")
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM pair_plans").fetchone()[0], 1)

    def test_pair_idempotency_key_retry_is_cached_and_conflicts_on_new_payload(self):
        payload = pair_payload(pair_id="keyed-pair")
        first, replayed = self.app.dispatch(
            "recommend-glaze-turnover-pair", payload, "pair-request-key-1")
        self.assertFalse(replayed)
        second, replayed_again = self.app.dispatch(
            "recommend-glaze-turnover-pair", payload, "pair-request-key-1")
        self.assertTrue(replayed_again)
        self.assertEqual(second, first)
        with self.assertRaises(ServiceError) as failure:
            self.app.dispatch("recommend-glaze-turnover-pair",
                              pair_payload(pair_id="keyed-pair", known_at=1796680001),
                              "pair-request-key-1")
        self.assertEqual(failure.exception.code, "request_conflict")
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM pair_plans").fetchone()[0], 1)

    def test_batch_alias_and_legacy_action_pieces_branch_reach_pair(self):
        via_alias, _ = self.app.dispatch("recommend-glaze-turnover-batch",
                                         pair_payload(pair_id="alias-batch"))
        self.assertEqual(via_alias["pair_status"], "both_scheduled")
        via_legacy, _ = self.app.dispatch("recommend-glaze-turnover",
                                          pair_payload(pair_id="legacy-branch"))
        self.assertEqual(via_legacy["pair_status"], "both_scheduled")
        # The original flat single-piece contract is unchanged on the same action.
        flat, _ = self.app.dispatch("recommend-glaze-turnover", {
            "plan_id": "flat-single", **WINDOW, "piece": "jar-large", **SHARED,
            "ware_cm": 25, "bench_seconds": 230, "dry_minimum": 360, "dry_maximum": 660})
        self.assertEqual(flat["status"], "recommendations")
        self.assertEqual(flat["plan_id"], "flat-single")
        self.assertEqual(flat["options"][0]["id"], "bench-A+rack-East")
        # Unknown fields are still rejected by the strict single-piece contract.
        with self.assertRaises(ServiceError) as failure:
            self.app.dispatch("recommend-glaze-turnover", {
                "plan_id": "bad-flat", **WINDOW, "piece": "jar-large", **SHARED,
                "ware_cm": 25, "bench_seconds": 230, "dry_minimum": 360,
                "dry_maximum": 660, "surprise": 1})
        self.assertEqual(failure.exception.status, 422)

    def test_approved_occupation_blocks_large_but_open_review_does_not(self):
        approve_holder(self.app, approved=True)
        result, _ = self.app.dispatch(
            "recommend-glaze-turnover-pair",
            pair_payload(pair_id="under-approval", known_at=1796680063))
        self.assertEqual(result["pair_status"], "partial")
        self.assertEqual(result["kept"], ["bowl-small"])
        large = next(p for p in result["pieces"] if p["piece"] == "jar-large")
        self.assertEqual(large["reason_code"], "approved_occupation_conflict")
        self.assertIn("rack-East", {b["subject"] for b in large["blocked_by"]})
        small = next(p for p in result["pieces"] if p["piece"] == "bowl-small")
        self.assertEqual(small["option"]["id"], "bench-A+rack-too-narrow")

        # A fresh database with only an open (unapproved) review must not occupy.
        other, _ = build_app(self)
        seed_catalog(other)
        seed_two_pieces(other)
        approve_holder(other, approved=False)
        open_only, _ = other.dispatch(
            "recommend-glaze-turnover-pair",
            pair_payload(pair_id="open-only", known_at=1796680063))
        self.assertEqual(open_only["pair_status"], "both_scheduled")
        self.assertEqual(
            next(p for p in open_only["pieces"] if p["piece"] == "jar-large")["option"]["id"],
            "bench-A+rack-East")

    def test_fact_update_invalidates_only_affected_saved_arrangement(self):
        saved, _ = self.app.dispatch("recommend-glaze-turnover-pair", pair_payload())
        saved_small = next(p for p in saved["pieces"] if p["piece"] == "bowl-small")
        # Correct the large piece into hold with the per-subject CAS token.
        record_fact(self.app, "fact-large-hold", "jar-large",
                    {"kind": "piece", "status": "hold", "ready_at": 1796676400},
                    self.large_event, recorded_at=1796680020)
        recheck, _ = self.app.dispatch("recheck-pair-proposal",
                                       {"pair_id": "evening-pair", "known_at": 1796680023})
        self.assertEqual(recheck["validity"], "partially_stale")
        self.assertEqual(recheck["changed"], ["jar-large"])
        checks = {c["piece"]: c for c in recheck["pieces"]}
        self.assertEqual(checks["jar-large"]["validity"], "fact_changed")
        self.assertEqual(checks["bowl-small"]["validity"], "current")
        self.assertEqual(checks["bowl-small"]["option"], saved_small["option"])
        # The original saved arrangement is never overwritten by the correction.
        original, _ = self.app.dispatch("inspect-pair-proposal", {"pair_id": "evening-pair"})
        original_small = next(p for p in original["pieces"] if p["piece"] == "bowl-small")
        self.assertEqual(original_small["option"]["evidence"]["bench_start"], 1796680940)

    def test_unrelated_fact_keeps_whole_pair_current(self):
        self.app.dispatch("recommend-glaze-turnover-pair", pair_payload())
        record_fact(self.app, "fact-other-1", "unused-piece",
                    {"kind": "piece", "status": "ready", "ready_at": 1796676000}, 0,
                    recorded_at=1796680024)
        recheck, _ = self.app.dispatch("recheck-pair-proposal",
                                       {"pair_id": "evening-pair", "known_at": 1796680025})
        self.assertEqual(recheck["validity"], "current")
        self.assertEqual(recheck["changed"], [])

    def test_pair_scenario_fixture_replays_every_step(self):
        app, _ = build_app(self)
        steps = load_steps(FIXTURE_DIRECTORY / "pair-demo.json")
        self.assertTrue(all(step.action in ACTIONS for step in steps))
        played = play(app, steps)
        self.assertEqual(played["passed"], len(steps))
        final, _ = app.dispatch("inspect-pair-proposal", {"pair_id": "evening-pair-3"})
        self.assertEqual(final["pair_status"], "partial")
        self.assertEqual(final["kept"], ["bowl-small"])


class PairHttpTests(unittest.TestCase):
    def test_pair_action_is_served_over_http(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / "http-pair.sqlite3", configure, ACTIONS)
        seed_catalog(app)
        seed_two_pieces(app)
        server = ApiServer(("127.0.0.1", 0), app)
        self.addCleanup(server.server_close)
        worker = threading.Thread(target=server.serve_forever,
                                  kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        conn = HTTPConnection(*server.server_address, timeout=3)
        self.addCleanup(conn.close)
        body = json.dumps(pair_payload(pair_id="http-pair")).encode("utf-8")
        conn.request("POST", "/v1/actions/recommend-glaze-turnover-pair", body,
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        payload = json.loads(response.read())
        self.assertFalse(payload["replayed"])
        self.assertEqual(payload["result"]["pair_status"], "both_scheduled")


if __name__ == "__main__":
    unittest.main()

"""Run: python3 -m unittest discover -s guardrails"""
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from guard import Guard, Session, mask

POLICY = (Path(__file__).parent / "policy.json").read_text()
ME = "DEMO-1001"
SUPPORT = Session("chat-1", "support", ME)
SALES = Session("chat-2", "sales")


class GuardTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.now = 1_000_000
        self.ran = []
        self.policy = json.loads(POLICY)
        self.guard = self.make()

    def make(self):
        def tool(name):
            return lambda **args: self.ran.append((name, args)) or "ok"
        names = [*self.policy["tools"], "delete_account"]
        guard = Guard(self.policy, {n: tool(n) for n in names}, self.folder / "g.db",
                      self.folder / "STOP", clock=lambda: self.now)
        self.addCleanup(guard.db.close)
        return guard

    def status(self, session, tool, **args):
        return self.guard.call(session, tool, args)["status"]

    def refund(self, amount, session=SUPPORT):
        return self.guard.call(session, "issue_refund", {"customer_id": ME, "amount": amount})

    def outcomes(self):
        return [row[0] for row in self.guard.db.execute("SELECT outcome FROM log ORDER BY id")]

    def test_allowlist_depends_on_role(self):
        self.assertEqual(self.status(SUPPORT, "get_account", customer_id=ME), "done")
        self.assertEqual(self.status(Session("c", "sales", ME), "get_account", customer_id=ME), "blocked")
        self.assertEqual(self.status(Session("c", "unknown", ME), "get_account", customer_id=ME), "blocked")
        self.assertEqual(self.status(SUPPORT, "delete_account", customer_id=ME), "blocked")
        self.assertEqual(len(self.ran), 1)

    def test_only_the_logged_in_customer(self):
        self.assertEqual(self.status(SUPPORT, "get_account", customer_id="DEMO-2002"), "blocked")
        self.assertEqual(self.status(Session("c", "support"), "get_account", customer_id=None), "blocked")
        self.assertEqual(self.ran, [])

    def test_bad_arguments_are_refused(self):
        for amount in (0, -5, 300.01, 9.999, float("nan"), float("inf"), True, "50", None):
            self.assertEqual(self.refund(amount)["status"], "blocked", amount)
        self.assertEqual(self.status(SUPPORT, "get_account"), "blocked")
        self.assertEqual(self.status(SUPPORT, "get_account", customer_id=ME, extra=1), "blocked")
        self.assertEqual(self.guard.call(SUPPORT, "get_account", None)["status"], "blocked")
        self.assertEqual(self.status(SUPPORT, "send_email", customer_id=ME, template="other"), "blocked")
        self.assertEqual(self.status(SUPPORT, "fetch_page", url="https://www.example.com.evil.test/"), "blocked")
        self.assertEqual(self.status(SALES, "save_lead", email="a@example.com\nx", need="ac"), "blocked")
        self.assertEqual(self.ran, [])

    def test_risky_action_waits_for_a_person_and_runs_once(self):
        asked = self.refund(99)
        self.assertEqual((asked["status"], self.ran), ("waiting", []))
        with self.assertRaises(PermissionError):
            self.guard.decide(asked["approval_id"], "support", True)
        self.assertEqual(self.guard.decide(asked["approval_id"], "demo.manager", True)["status"], "done")
        self.assertEqual(self.ran, [("issue_refund", {"customer_id": ME, "amount": 99})])
        with self.assertRaises(LookupError):
            self.guard.decide(asked["approval_id"], "demo.manager", True)
        self.assertEqual(len(self.ran), 1)

    def test_refused_request_never_runs(self):
        asked = self.refund(99)
        self.guard.decide(asked["approval_id"], "demo.manager", False)
        with self.assertRaises(LookupError):
            self.guard.decide(asked["approval_id"], "demo.manager", True)
        self.assertEqual(self.ran, [])

    def test_asking_again_does_not_create_a_second_request(self):
        self.assertEqual(self.refund(99)["approval_id"], self.refund(99)["approval_id"])
        self.assertEqual(len(self.guard.waiting()), 1)

    def test_approval_expires(self):
        asked = self.refund(99)
        self.now += 25 * 3600
        self.assertEqual(self.guard.waiting(), [])
        with self.assertRaises(LookupError):
            self.guard.decide(asked["approval_id"], "demo.manager", True)

    def approve(self, amount):
        return self.guard.decide(self.refund(amount)["approval_id"], "demo.manager", True)["status"]

    def test_spending_limit_holds_even_after_approval(self):
        # Ask for all three first, so each one looks fine on its own.
        ids = [self.refund(amount)["approval_id"] for amount in (300, 200, 0.01)]
        answers = [self.guard.decide(i, "demo.manager", True)["status"] for i in ids]
        self.assertEqual(answers, ["done", "done", "blocked"])
        self.now += 86401
        self.assertEqual(self.approve(300), "done")

    def test_rate_limit_per_conversation(self):
        answers = [self.status(SUPPORT, "get_account", customer_id=ME) for _ in range(21)]
        self.assertEqual(answers, ["done"] * 20 + ["blocked"])
        self.assertEqual(self.status(SALES, "search_help", question="hours"), "done")
        self.now += 61
        self.assertEqual(self.status(SUPPORT, "get_account", customer_id=ME), "done")

    def test_daily_limit_across_conversations(self):
        answers = [self.status(Session(f"c{n}", "sales"), "book_visit", email="a@example.com",
                               day="2027-03-01") for n in range(21)]
        self.assertEqual(answers, ["done"] * 20 + ["blocked"])

    def test_off_switch_stops_new_calls_and_approved_ones(self):
        asked = self.refund(99)
        (self.folder / "STOP").touch()
        self.assertEqual(self.status(SUPPORT, "get_account", customer_id=ME), "blocked")
        self.assertEqual(self.guard.decide(asked["approval_id"], "demo.manager", True)["status"], "blocked")
        self.assertEqual(self.ran, [])
        (self.folder / "STOP").unlink()
        self.assertEqual(self.status(SUPPORT, "get_account", customer_id=ME), "done")

    def test_failed_tool_is_logged_and_hides_details(self):
        def broken(**_):
            raise RuntimeError("password is hunter2")
        self.guard.tools["get_account"] = broken
        answer = self.guard.call(SUPPORT, "get_account", {"customer_id": ME})
        self.assertEqual(answer["status"], "failed")
        self.assertNotIn("hunter2", str(answer))
        self.assertEqual(self.outcomes(), ["allowed", "failed"])

    def test_nothing_runs_if_the_log_cannot_be_written(self):
        self.guard.db.execute("DROP TABLE log")
        with self.assertRaises(sqlite3.OperationalError):
            self.guard.call(SUPPORT, "get_account", {"customer_id": ME})
        self.assertEqual(self.ran, [])

    def test_log_is_append_only_and_edits_show(self):
        self.refund(99)
        self.status(SUPPORT, "get_account", customer_id=ME)
        for sql in ("UPDATE log SET outcome = 'done'", "DELETE FROM log"):
            with self.assertRaises(sqlite3.IntegrityError):
                self.guard.db.execute(sql)
        self.assertTrue(self.guard.log_is_intact())
        self.guard.db.execute("DROP TRIGGER log_no_update")
        self.guard.db.execute("UPDATE log SET args = '{}' WHERE id = 1")
        self.assertFalse(self.guard.log_is_intact())

    def test_private_details_are_masked_in_the_log(self):
        self.status(SALES, "save_lead", email="dana@example.com",
                    need="call 555-555-0142, card 4111 1111 1111 1111, id 000-12-3456")
        self.status(SALES, "dana@example.com", api_key="made-up")
        log = str(self.guard.db.execute("SELECT * FROM log").fetchall())
        for private in ("dana@", "0142", "4111", "3456", "made-up"):
            self.assertNotIn(private, log)
        self.assertIn("[email]", log)

    def test_mask_keeps_useful_details(self):
        self.assertEqual(mask({"customer_id": ME, "day": "2027-03-01", "amount": 99}),
                         {"customer_id": ME, "day": "2027-03-01", "amount": 99})
        self.assertEqual(mask("(555) 555-0142"), "[phone]")
        self.assertEqual(mask(4111111111111111), "[card number]")

    def test_two_approvals_at_once_run_the_refund_once(self):
        approval_id = self.refund(99)["approval_id"]
        start, answers = threading.Barrier(2), []

        def worker():
            guard = Guard(self.policy, self.guard.tools, self.folder / "g.db", self.folder / "STOP",
                          clock=lambda: self.now)
            start.wait()
            try:
                answers.append(guard.decide(approval_id, "demo.manager", True)["status"])
            except LookupError:
                answers.append("already decided")
            guard.db.close()
        threads = [threading.Thread(target=worker) for _ in range(2)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sorted(answers), ["already decided", "done"])
        self.assertEqual(len(self.ran), 1)


if __name__ == "__main__":
    unittest.main()

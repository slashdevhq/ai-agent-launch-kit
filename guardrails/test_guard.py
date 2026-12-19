"""Run: python3 -m unittest discover -s guardrails"""
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from guard import Guard, Session, mask, mask_args

POLICY = (Path(__file__).parent / "policy.json").read_text()
ME = "DEMO-1001"
SUPPORT = Session("chat-1", "support", ME)
SALES = Session("chat-2", "sales")
MESSAGE_OWNERS = {"MSG-1": ME, "MSG-9": "DEMO-2002"}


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
                      self.folder / "STOP", {"message": MESSAGE_OWNERS.get}, clock=lambda: self.now)
        self.addCleanup(guard.db.close)
        return guard

    def status(self, session, tool, **args):
        return self.guard.call(session, tool, args)["status"]

    def refund(self, cents, session=SUPPORT):
        return self.guard.call(session, "issue_refund", {"customer_id": ME, "amount_cents": cents})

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

    def test_session_details_must_be_text(self):
        # 123 and "123" would not match in the database, and the log check would fail for good.
        for details in (("c", "support", 123), (123, "support", ME), ("c", 123, ME), (None, "support")):
            with self.assertRaises(TypeError):
                Session(*details)

    def test_bad_arguments_are_refused(self):
        for amount in (0, -5, 30001, 9900.0, 1e-9, float("nan"), float("inf"), True, "50", None):
            self.assertEqual(self.refund(amount)["status"], "blocked", amount)
        self.assertEqual(self.status(SUPPORT, "get_account"), "blocked")
        self.assertEqual(self.status(SUPPORT, "get_account", customer_id=ME, extra=1), "blocked")
        self.assertEqual(self.guard.call(SUPPORT, "get_account", None)["status"], "blocked")
        self.assertEqual(self.status(SUPPORT, "send_email", customer_id=ME, template="other"), "blocked")
        self.assertEqual(self.status(SUPPORT, "fetch_page", url="https://www.example.com.evil.test/"), "blocked")
        self.assertEqual(self.status(SALES, "save_lead", email="a@example.com\nx", need="ac"), "blocked")
        self.assertEqual(self.ran, [])

    def test_risky_action_waits_for_a_person_and_runs_once(self):
        asked = self.refund(9900)
        self.assertEqual((asked["status"], self.ran), ("waiting", []))
        with self.assertRaises(PermissionError):
            self.guard.decide(asked["approval_id"], "support", True)
        self.assertEqual(self.guard.decide(asked["approval_id"], "demo.manager", True)["status"], "done")
        self.assertEqual(self.ran, [("issue_refund", {"customer_id": ME, "amount_cents": 9900})])
        with self.assertRaises(LookupError):
            self.guard.decide(asked["approval_id"], "demo.manager", True)
        self.assertEqual(len(self.ran), 1)

    def test_refused_request_never_runs(self):
        asked = self.refund(9900)
        self.guard.decide(asked["approval_id"], "demo.manager", False)
        with self.assertRaises(LookupError):
            self.guard.decide(asked["approval_id"], "demo.manager", True)
        self.assertEqual(self.ran, [])

    def test_asking_again_does_not_create_a_second_request(self):
        self.assertEqual(self.refund(9900)["approval_id"], self.refund(9900)["approval_id"])
        self.assertEqual(len(self.guard.waiting()), 1)

    def test_approval_expires(self):
        asked = self.refund(9900)
        self.now += 25 * 3600
        self.assertEqual(self.guard.waiting(), [])
        with self.assertRaises(LookupError):
            self.guard.decide(asked["approval_id"], "demo.manager", True)

    def approve(self, cents):
        return self.guard.decide(self.refund(cents)["approval_id"], "demo.manager", True)["status"]

    def test_spending_limit_holds_even_after_approval(self):
        # Ask for all three first, so each one looks fine on its own.
        ids = [self.refund(amount)["approval_id"] for amount in (30000, 20000, 1)]
        answers = [self.guard.decide(i, "demo.manager", True)["status"] for i in ids]
        self.assertEqual(answers, ["done", "done", "blocked"])
        self.now += 86401
        self.assertEqual(self.approve(30000), "done")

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
        asked = self.refund(9900)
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
        self.refund(9900)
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
        details = {"customer_id": ME, "day": "2027-03-01", "amount": 99}
        self.assertEqual(json.loads(mask_args(details)), details)
        self.assertEqual(mask("(555) 555-0142"), "[number]")
        self.assertEqual(mask(4111111111111111), "[number]")

    def test_two_approvals_at_once_run_the_refund_once(self):
        approval_id = self.refund(9900)["approval_id"]
        start, answers = threading.Barrier(2), []

        def worker():
            guard = Guard(self.policy, self.guard.tools, self.folder / "g.db", self.folder / "STOP",
                          {"message": MESSAGE_OWNERS.get}, clock=lambda: self.now)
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

    def test_another_customers_message_is_refused(self):
        self.assertEqual(self.status(SUPPORT, "read_message", message_id="MSG-1"), "done")
        self.assertEqual(self.status(SUPPORT, "read_message", message_id="MSG-9"), "blocked")
        self.assertEqual(self.status(SUPPORT, "read_message", message_id="MSG-unknown"), "blocked")
        self.assertEqual(self.status(Session("c", "support"), "read_message", message_id="MSG-unknown"), "blocked")

        def broken(_):
            raise ConnectionError("database down")
        self.guard.owner_of = {"message": broken}
        self.assertEqual(self.status(SUPPORT, "read_message", message_id="MSG-1"), "blocked")
        self.guard.owner_of = {}  # nobody told the guard how to look owners up
        self.assertEqual(self.status(SUPPORT, "read_message", message_id="MSG-1"), "blocked")
        self.assertEqual(self.ran, [("read_message", {"message_id": "MSG-1"})])

    def test_parallel_use_keeps_the_log_intact(self):
        self.policy["limits"]["calls_per_minute_per_conversation"] = 1000
        errors = []

        def worker(number):
            guard = Guard(self.policy, self.guard.tools, self.folder / "g.db", self.folder / "STOP")
            for _ in range(25):
                try:
                    guard.call(Session(f"c{number}", "support", ME), "get_account", {"customer_id": ME})
                except sqlite3.Error as error:
                    errors.append(error)
            guard.db.close()
        threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])
        self.assertEqual(len(self.outcomes()), 8 * 25 * 2)
        self.assertTrue(self.guard.log_is_intact())

    def test_a_second_chat_does_not_create_a_second_refund(self):
        first = self.refund(9900)
        again = self.refund(9900, Session("chat-9", "support", ME))
        self.assertEqual(first["approval_id"], again["approval_id"])
        other = self.guard.call(Session("c", "support", "DEMO-2002"), "issue_refund",
                                {"customer_id": "DEMO-2002", "amount_cents": 9900})
        self.assertNotEqual(first["approval_id"], other["approval_id"])

    def test_huge_input_is_refused_quickly(self):
        start = time.perf_counter()
        for args in ({"customer_id": "a" * 200_000}, {"customer_id": ["a" * 200_000] * 50},
                     {"customer_id": 10 ** 5000}, {str(n): "a" for n in range(50_000)}):
            self.assertEqual(self.guard.call(SUPPORT, "get_account", args)["status"], "blocked")
        self.assertLess(time.perf_counter() - start, 1)
        longest = self.guard.db.execute("SELECT MAX(LENGTH(args)) FROM log").fetchone()[0]
        self.assertLess(longest, 5000)

    def test_done_but_not_logged_says_do_not_retry(self):
        def tool_then_broken_log(**args):
            self.ran.append(args)
            self.guard.db.execute("DROP TABLE log")
            return "ok"
        self.guard.tools["get_account"] = tool_then_broken_log
        answer = self.guard.call(SUPPORT, "get_account", {"customer_id": ME})
        self.assertEqual((answer["status"], answer["result"]), ("done_not_logged", "ok"))
        self.assertIn("do not retry", answer["reason"])
        self.assertEqual(len(self.ran), 1)

    def test_more_secrets_and_numbers_are_masked(self):
        for text in ("my password is hunter2", "Password: hunter2", "pwd=hunter2", "AKIA" + "A1B2" * 4,
                     "AIza" + "x1Y2" * 8, "ghs_" + "a1b2" * 9, "github_pat_" + "a1b2" * 9,
                     "eyJhbGci.eyJzdWIi.abc-def", "login code 482913", "+46 70 123 45 67",
                     "+44 20 7946 0958", "06 12 34 56 78", "555.555.0142", "000 12 3456",
                     "3782 822463 10005", "4111.1111.1111.1111", "DE89 3704 0044 0532 0130 00",
                     "GB00DEMO00000000000000", "https://user:hunter2@www.example.com/"):
            masked = mask(f"hello {text}")
            self.assertTrue(masked.startswith("hello ") and "[" in masked, masked)
            left_over = [part for part in ("hunter2", "a1b2", "A1B2", "x1Y2", "482913", "0142", "0958",
                                           "3456", "0005", "1111", "0130", "DEMO", "67", "78", "abc-def")
                         if part in masked]
            self.assertEqual(left_over, [], text)

    def test_the_rest_of_the_line_after_a_password_word_is_hidden(self):
        for text in ("client_secret=hunter2", "access_token=hunter2", "DB_PASSWORD=hunter2", "DB_PASS=hunter2",
                     "new_password: hunter2", "passwords: one two hunter2", "apiKey: hunter2",
                     "my password for the portal is hunter2", "password: correct horse hunter2",
                     "Password:\nhunter2", "my password is\n\nhunter2"):
            self.assertNotIn("hunter2", mask(text), text)
        self.assertEqual(mask("password: a b c\nI need a visit"), "[secret]\nI need a visit")
        for text in ("a passenger compass", "ask the secretary"):
            self.assertEqual(mask(text), text)

    def test_names_of_tools_and_details_stay_readable(self):
        self.policy["roles"]["support"]["tools"].append("reset_password")
        self.policy["tools"]["reset_password"] = {"args": {"customer_id": {"type": "own_customer"}}}
        self.guard.tools["reset_password"] = lambda customer_id: "ok"
        self.status(SUPPORT, "reset_password", customer_id=ME, api_key="hunter2")
        self.assertEqual(self.guard.db.execute("SELECT tool, args FROM log").fetchone(),
                         ("reset_password", json.dumps({"api_key": "[hidden]", "customer_id": ME})))

    def test_odd_input_is_always_logged_and_stays_small(self):
        deep = {}
        for _ in range(100_000):
            deep = {"a": deep}
        wide = "a" * 900
        for _ in range(3):
            wide = {str(n): wide for n in range(20)}
        odd = [deep, {"customer_id": deep}, wide, {"customer_id": wide}, {10 ** 5000: 1}, {"a": 10 ** 5000},
               {f"{n}{'b' * 900}": "\ud800\u4e2d" * 450 for n in range(20)}, 10 ** 5000, [deep]]
        for args in odd:
            self.now += 61
            self.assertEqual(self.guard.call(SUPPORT, "get_account", args)["status"], "blocked")
        for tool in (10 ** 5000, [deep], deep):
            self.now += 61
            self.assertEqual(self.guard.call(SUPPORT, tool, {"customer_id": ME})["status"], "blocked")
        self.assertEqual(self.outcomes(), ["blocked"] * (len(odd) + 3))
        self.assertLess(self.guard.db.execute("SELECT MAX(LENGTH(args)) FROM log").fetchone()[0], 5001)
        self.assertIn("not logged", mask_args({str(n): 1 for n in range(21)}))
        self.assertTrue(self.guard.log_is_intact())

    def test_known_gaps_in_masking(self):
        """Documented in the README. If these change, change the README too."""
        for text in ("Dana Demo", "12 Demo Street", "dana at example dot com", "hunter2",
                     "hunter2 is what I log in with", "pasword hunter2"):
            self.assertEqual(mask(text), text)
        self.assertIn("hunter2", mask("My password for the portal:\nhunter2"))

    def test_key_names_are_masked(self):
        for text in ("access_key=hunter2", "private_key: hunter2", "credentials: hunter2"):
            self.assertNotIn("hunter2", mask(text))
        for name in ("private_key", "pw", "credentials"):
            self.assertEqual(mask("hunter2", name), "[hidden]")

    def test_log_keeps_the_approver_and_the_customer(self):
        self.policy["approvers"] = ["jane@example.com"]
        numeric = Session("c", "support", "20271234")
        asked = self.guard.call(numeric, "issue_refund", {"customer_id": "20271234", "amount_cents": 500})
        self.guard.decide(asked["approval_id"], "jane@example.com", True)
        rows = self.guard.db.execute("SELECT customer_id, note FROM log ORDER BY id").fetchall()
        self.assertEqual({row[0] for row in rows}, {"20271234"})
        self.assertIn(f"approval {asked['approval_id']}", rows[0][1])
        self.assertIn("jane@example.com", rows[1][1])

    def test_off_switch_fails_closed(self):
        locked = self.folder / "locked"
        locked.mkdir()
        self.guard.stop_file = locked / "STOP"
        self.assertEqual(self.status(SUPPORT, "get_account", customer_id=ME), "done")
        original = os.lstat

        def refuse(path, *args, **kwargs):
            if Path(path) == self.guard.stop_file:
                raise PermissionError("can't look")
            return original(path, *args, **kwargs)
        os.lstat = refuse
        self.addCleanup(setattr, os, "lstat", original)
        self.assertEqual(self.status(SUPPORT, "get_account", customer_id=ME), "blocked")
        os.lstat = original
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        if os.geteuid() != 0:  # root can read everything
            self.assertEqual(self.status(SUPPORT, "get_account", customer_id=ME), "blocked")
        self.guard.stop_file = self.folder / "missing" / "STOP"
        self.assertEqual(self.status(SUPPORT, "get_account", customer_id=ME), "blocked")

    def test_log_lines_cannot_be_replaced(self):
        self.status(SUPPORT, "get_account", customer_id=ME)
        columns = self.guard.db.execute("SELECT * FROM log WHERE id = 2").fetchone()
        marks = ",".join("?" * len(columns))
        with self.assertRaises(sqlite3.IntegrityError):
            self.guard.db.execute(f"INSERT OR REPLACE INTO log VALUES ({marks})", columns)
        self.assertEqual(len(self.outcomes()), 2)

    def test_only_a_real_yes_approves(self):
        asked = self.refund(9900)
        for answer in ("false", "no", 1, 0, None):
            with self.assertRaises(TypeError):
                self.guard.decide(asked["approval_id"], "demo.manager", answer)
        self.assertEqual((self.ran, len(self.guard.waiting())), ([], 1))

    def test_odd_tool_names_are_still_logged(self):
        for tool in ("\ud800", "x" * 5000, None, ["a"]):
            self.assertEqual(self.guard.call(SUPPORT, tool, {"\ud800": "\ud800"})["status"], "blocked")
        self.assertEqual(self.outcomes(), ["blocked"] * 4)
        self.assertTrue(self.guard.log_is_intact())


if __name__ == "__main__":
    unittest.main()

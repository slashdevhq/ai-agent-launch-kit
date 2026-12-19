"""Rules for an AI agent's tools, kept in code and outside the prompt.

The agent asks for an action. This file decides whether it happens. Nothing a
customer, an email or a web page says to the agent can change these rules,
as long as the agent has no other way to reach your systems.

A teaching example using only the Python standard library. Read the limits in the
README before you use it for real work.
"""
import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Session:
    """Who the agent is talking to. Your app fills this in after login, never the agent."""
    conversation_id: str
    role: str
    customer_id: str | None = None

    def __post_init__(self):
        if not (isinstance(self.conversation_id, str) and isinstance(self.role, str)
                and isinstance(self.customer_id, (str, type(None)))):
            raise TypeError("session details must be text. customer_id can be None for a visitor")


class Blocked(Exception):
    """The rules said no. The message is safe to show to the agent."""


# ---------- Masking: what must not end up in a log ----------

LONGEST = 1000  # Longer text is left out of the log. The policy limits are lower anyway.
LONGEST_LINE = 5000  # The same for all the details of one request together.
SECRET_NAMES = re.compile(r"pass|pwd|^pw$|secret|token|(?:api|private|access)_?key|credential|authorization|ssn|card|cvv|iban", re.I)
PATTERNS = [
    (re.compile(r"://[^/\s:@]+:[^/\s@]+@"), "://[hidden]@"),
    # From a word like "password" to the end of the line, or the next line if the value is there.
    (re.compile(r"(?:pass(?:word|code|phrase|wd)|(?<![a-z])pass(?![a-z])|pwd|secret(?!ar)|token|(?:api|private|access)[ _-]?key|credential)"
                r"(?:s?(?:\s+(?:is|was)\b)?\s*[:=]?\s*\n\s*)?[^\n]*", re.I), "[secret]"),
    (re.compile(r"(?<![a-z])(?:code|pin)(?![a-z])\D{0,10}\d{3,8}\b", re.I), "[secret]"),
    (re.compile(r"\b(?:sk|pk|rk|xox[a-z])[-_][\w-]{12,}|\bgh[a-z]_\w{16,}|\bgithub_pat_\w{16,}"
                r"|\bA(?:KI|SI)A[A-Z0-9]{16}\b|\bAIza[\w-]{20,}"
                r"|\beyJ[\w-]+\.[\w-]+(?:\.[\w-]*)?"), "[secret]"),
    (re.compile(r"\bBearer\s+\S+", re.I), "[secret]"),
    (re.compile(r"[\w.+-]{1,64}@[\w-]+(?:\.[\w-]+)+"), "[email]"),
    (re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?\b"), "[bank account]"),
    # Seven digits or more: phone, card and ID numbers. Dates like 2027-03-01 are kept.
    (re.compile(r"(?<!\d)(?!\d{4}-\d\d-\d\d(?!\d))\+?\(?\d(?:[\s().\-/]{0,3}\d){6,}"), "[number]"),
]


def mask_args(args):
    """The details of a request as masked, short text for the log. Looks one level deep only."""
    if not isinstance(args, dict) or len(args) > 20:
        return json.dumps(f"[not logged: {type(args).__name__}]")
    masked = {}
    for name, value in args.items():
        name = name if isinstance(name, str) else f"[{type(name).__name__}]"
        shown = name if re.fullmatch(r"[A-Za-z_]{1,40}", name) else mask(name)
        masked[shown] = mask(value, name)
    text = json.dumps(masked, sort_keys=True)
    return text if len(text) <= LONGEST_LINE else json.dumps(f"[not logged: {len(text)} characters]")


def mask(value, name=""):
    """Hide common secrets and contact details. The README lists what still gets through."""
    if SECRET_NAMES.search(name[:LONGEST]):
        return "[hidden]"
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if abs(value) >= 1e20:
            return "[number]"
        return value if mask(str(value)) == str(value) else "[number]"
    if not isinstance(value, str):
        return f"[{type(value).__name__}]"
    if len(value) > LONGEST:
        return f"[{len(value)} characters]"
    value = value.encode("utf-8", "replace").decode()  # Broken characters can't be stored.
    for pattern, label in PATTERNS:
        value = pattern.sub(label, value)
    return value


# ---------- Argument checks ----------

def check_args(rules, args, session, owner_of):
    """Raise Blocked unless the arguments match the rules exactly."""
    if not isinstance(args, dict) or set(args) != set(rules):
        raise Blocked(f"expected these details: {', '.join(sorted(rules))}")
    for name, rule in rules.items():
        value, kind = args[name], rule["type"]
        if kind == "own_customer":
            ok = bool(session.customer_id) and value == session.customer_id
        elif kind == "choice":
            ok = isinstance(value, str) and value in rule["choices"]
        elif kind == "cents":  # Whole cents, so 99 dollars is 9900. Refuses true, 99.0 and "99".
            ok = type(value) is int and 0 < value <= rule["max"]
        elif kind == "text":
            ok = (isinstance(value, str) and 0 < len(value) <= rule.get("max", 200)
                  and ("pattern" not in rule or re.fullmatch(rule["pattern"], value) is not None))
        else:
            raise ValueError(f"unknown rule type in the policy: {kind}")
        if ok and "belongs_to_customer" in rule:
            # Your own code looks up the owner. No lookup or no owner means no.
            try:
                ok = bool(session.customer_id) and (
                    owner_of[rule["belongs_to_customer"]](value) == session.customer_id)
            except Exception:
                ok = False
        if not ok:
            raise Blocked(f"'{name}' is not allowed here")


# ---------- The guard ----------

SCHEMA = """
CREATE TABLE IF NOT EXISTS log (
  id INTEGER PRIMARY KEY, at REAL, conversation TEXT, role TEXT, customer_id TEXT, tool TEXT,
  args TEXT, outcome TEXT, note TEXT, cents INTEGER, previous TEXT, hash TEXT);
CREATE TRIGGER IF NOT EXISTS log_no_update BEFORE UPDATE ON log
  BEGIN SELECT RAISE(ABORT, 'the log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS log_no_delete BEFORE DELETE ON log
  BEGIN SELECT RAISE(ABORT, 'the log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS log_no_replace BEFORE INSERT ON log
  WHEN EXISTS (SELECT 1 FROM log WHERE id = NEW.id)
  BEGIN SELECT RAISE(ABORT, 'the log is append-only'); END;
CREATE TABLE IF NOT EXISTS approvals (
  id TEXT PRIMARY KEY, at REAL, conversation TEXT, role TEXT, customer_id TEXT,
  tool TEXT, args TEXT, status TEXT, decided_by TEXT);
"""
ASKED = "('allowed', 'blocked', 'waiting')"  # every request gets exactly one of these


class Guard:
    """Make one Guard per thread. They can share the same database file."""

    def __init__(self, policy, tools, db_path, stop_file, owner_of=None, clock=time.time):
        """`owner_of` finds who owns a record, for example {"message": find_message_owner}."""
        self.policy, self.tools, self.clock = policy, tools, clock
        self.owner_of, self.stop_file = owner_of or {}, Path(stop_file)
        self.db = sqlite3.connect(db_path, isolation_level=None)
        self.db.executescript(SCHEMA)

    def call(self, session, tool, args):
        """The only function the agent can reach. Returns a dict and never raises Blocked."""
        # Slow work comes first, so odd input can't hold up everyone else.
        line, problem = self._line(session, tool, args), self._problem(session, tool, args)
        with Transaction(self.db):
            try:
                self._check_limits(session, tool, args, problem)
            except Blocked as reason:
                self._log(line, "blocked", str(reason))
                return {"status": "blocked", "reason": str(reason)}
            if self.policy["tools"][tool].get("needs_approval"):
                return self._queue(session, tool, args, line)
            self._log(line, "allowed", cents=self._cents(tool, args))
        # Logged first, then run. If the log can't be written, nothing happens.
        return self._run(tool, args, line)

    def _problem(self, session, tool, args):
        """What is wrong with the request itself, or None."""
        allowed = self.policy["roles"].get(session.role, {}).get("tools", [])
        if tool not in allowed or tool not in self.policy["tools"] or tool not in self.tools:
            return "this tool is not on the list for this role"
        try:
            check_args(self.policy["tools"][tool]["args"], args, session, self.owner_of)
        except Blocked as reason:
            return str(reason)

    def _check_limits(self, session, tool, args, problem, approved=False):
        limits = self.policy["limits"]
        if self._switched_off():
            raise Blocked("the agent is switched off")
        if not approved:
            recent = self._one(f"SELECT COUNT(*) FROM log WHERE outcome IN {ASKED} AND "
                               "conversation = ? AND at > ?", session.conversation_id, self.clock() - 60)
            if recent >= limits["calls_per_minute_per_conversation"]:
                raise Blocked("too many requests, slow down")
        if problem:
            raise Blocked(problem)
        rule, day_ago = self.policy["tools"][tool], self.clock() - 86400
        if "max_per_day" in rule:
            used = self._one("SELECT COUNT(*) FROM log WHERE outcome = 'allowed' AND tool = ? "
                             "AND at > ?", tool, day_ago)
            if used >= rule["max_per_day"]:
                raise Blocked("daily limit reached for this tool")
        cents = self._cents(tool, args)
        if cents:
            spent = self._one("SELECT COALESCE(SUM(cents), 0) FROM log WHERE outcome = 'allowed' "
                              "AND at > ?", day_ago)
            if spent + cents > limits["spend_per_day_cents"]:
                raise Blocked("daily spending limit reached")

    def _switched_off(self):
        """Only a clear "there is no STOP file" counts as on. If we can't look, it's off."""
        try:
            os.listdir(self.stop_file.parent)
        except OSError:
            return True
        try:
            os.lstat(self.stop_file)
        except FileNotFoundError:
            return False
        except OSError:
            pass
        return True

    def _run(self, tool, args, line):
        try:
            answer = {"status": "done", "result": self.tools[tool](**args)}
            note = ""
        except Exception as error:
            # It may have half worked, so the money stays counted. A person should look.
            answer = {"status": "failed", "reason": "the tool had a problem, do not retry, hand over to a person"}
            note = type(error).__name__
        try:
            with Transaction(self.db):
                self._log(line, answer["status"], note)
        except sqlite3.Error:
            # The "allowed" line is there, so a person can still find it.
            if answer["status"] == "done":
                answer["status"] = "done_not_logged"
                answer["reason"] = "this happened but isn't fully logged, do not retry, tell a person"
        return answer

    # ----- Approvals. Call these from your staff screen, never give them to the agent -----

    def _queue(self, session, tool, args, line):
        packed = json.dumps(args, sort_keys=True)
        # Asking five times, or in another chat, must not create five refunds.
        same = self.db.execute("SELECT id FROM approvals WHERE status = 'waiting' AND customer_id IS ? "
                               "AND tool = ? AND args = ? AND at > ?",
                               (session.customer_id, tool, packed, self._oldest_valid())).fetchone()
        approval_id = same[0] if same else uuid.uuid4().hex[:8]
        if not same:
            self.db.execute("INSERT INTO approvals VALUES (?,?,?,?,?,?,?,'waiting',NULL)",
                            (approval_id, self.clock(), session.conversation_id, session.role,
                             session.customer_id, tool, packed))
        self._log(line, "waiting", f"approval {approval_id}")
        return {"status": "waiting", "approval_id": approval_id,
                "reason": "a person has to approve this. Do not say it is done"}

    def waiting(self):
        """Unmasked on purpose: the approver has to see exactly what will happen."""
        rows = self.db.execute("SELECT id, customer_id, tool, args FROM approvals WHERE "
                               "status = 'waiting' AND at > ?", (self._oldest_valid(),))
        return [{"id": i, "customer_id": c, "tool": t, "args": json.loads(a)} for i, c, t, a in rows]

    def decide(self, approval_id, person, approve):
        """`person` must come from your staff login. Runs the saved request, once."""
        if type(approve) is not bool:  # The text "false" would otherwise count as a yes.
            raise TypeError("approve must be True or False")
        if person not in self.policy["approvers"]:
            raise PermissionError("this person can't approve requests")
        session, tool, args = self._find_waiting(approval_id)
        line, problem = self._line(session, tool, args), self._problem(session, tool, args)
        with Transaction(self.db):
            self._find_waiting(approval_id)  # Again, in case someone else decided just now.
            if approve:
                try:  # The limits and the off switch still count, even after a yes.
                    self._check_limits(session, tool, args, problem, approved=True)
                except Blocked as reason:
                    self._log(line, "approval blocked", f"approval {approval_id}: {reason}")
                    return {"status": "blocked", "reason": str(reason)}
            status = "approved" if approve else "refused"
            self.db.execute("UPDATE approvals SET status = ?, decided_by = ? WHERE id = ?",
                            (status, person, approval_id))
            note = f"approval {approval_id}: {status} by {person}"
            if not approve:
                self._log(line, "refused", note)
                return {"status": "refused"}
            self._log(line, "allowed", note, self._cents(tool, args))
        return self._run(tool, args, line)

    def _find_waiting(self, approval_id):
        row = self.db.execute("SELECT conversation, role, customer_id, tool, args FROM approvals "
                              "WHERE id = ? AND status = 'waiting' AND at > ?",
                              (approval_id, self._oldest_valid())).fetchone()
        if row is None:
            raise LookupError("no such request, or it was already decided or has expired")
        return Session(*row[:3]), row[3], json.loads(row[4])

    def _oldest_valid(self):
        return self.clock() - self.policy["limits"]["approval_expires_hours"] * 3600

    # ----- Log -----

    def _line(self, session, tool, args):
        """What the agent sent is masked. Who it was for comes from your app and is kept."""
        known = isinstance(tool, str) and tool in self.policy["tools"]
        return [session.conversation_id, session.role, session.customer_id,
                tool if known else str(mask(tool))[:60], mask_args(args)]

    def _log(self, line, outcome, note="", cents=0):
        """Only call this inside a Transaction, or two writers can break the chain."""
        last = self.db.execute("SELECT hash FROM log ORDER BY id DESC LIMIT 1").fetchone()
        previous = last[0] if last else ""
        row = [float(self.clock()), *line, outcome, note, cents]
        self.db.execute("INSERT INTO log (at, conversation, role, customer_id, tool, args, outcome, note, "
                        "cents, previous, hash) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (*row, previous, _fingerprint(previous, row)))

    def log_is_intact(self):
        """Each line carries a fingerprint of the one before it, so an edited line shows up."""
        previous = ""
        for *row, saved_previous, saved in self.db.execute(
                "SELECT at, conversation, role, customer_id, tool, args, outcome, note, cents, "
                "previous, hash FROM log ORDER BY id"):
            if saved_previous != previous or saved != _fingerprint(previous, row):
                return False
            previous = saved
        return True

    def _cents(self, tool, args):
        spend = self.policy["tools"][tool].get("counts_as_spend")
        return args[spend] if spend else 0

    def _one(self, sql, *values):
        return self.db.execute(sql, values).fetchone()[0]


def _fingerprint(previous, row):
    return hashlib.sha256(json.dumps([previous, row]).encode()).hexdigest()


class Transaction:
    """Check and log as one step, so two requests can't both squeeze under a limit."""
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        self.db.execute("BEGIN IMMEDIATE")

    def __exit__(self, error_type, *_):
        try:
            self.db.execute("ROLLBACK" if error_type else "COMMIT")
        except sqlite3.Error:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

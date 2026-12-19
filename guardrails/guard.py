"""Rules for an AI agent's tools, kept in code and outside the prompt.

The agent asks for an action. This file decides whether it happens. Nothing a
customer, an email or a web page says to the agent can change these rules,
as long as the agent has no other way to reach your systems.

A teaching example using only the Python standard library. Read the limits in the
README before you use it for real work.
"""
import hashlib
import json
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


class Blocked(Exception):
    """The rules said no. The message is safe to show to the agent."""


# ---------- Masking: what must not end up in a log ----------

SECRET_NAMES = re.compile(r"password|passcode|secret|token|api_?key|authorization|ssn|card", re.I)
PATTERNS = [
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "[email]"),
    (re.compile(r"\b(?:sk|pk|rk|ghp|xox[bp])[-_][\w-]{12,}"), "[secret]"),
    (re.compile(r"\bBearer\s+\S+", re.I), "[secret]"),
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[id number]"),
    (re.compile(r"\b\d(?:[ -]?\d){12,18}\b"), "[card number]"),
    (re.compile(r"(?<![\w-])\+?(?:\(\d{3}\)|\d{1,3})?(?:[ .-]?\d{3,4}){2,3}(?!\w)"), "[phone]"),
]


def mask(value, name=""):
    """Hide common secrets and contact details. It can't spot names or street addresses."""
    if SECRET_NAMES.search(name):
        return "[hidden]"
    if isinstance(value, dict):
        return {mask(str(k)): mask(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [mask(v) for v in value]
    if type(value) is int and abs(value) >= 1_000_000:  # could be a phone or card number
        return mask(str(value))
    if isinstance(value, str):
        for pattern, label in PATTERNS:
            value = pattern.sub(label, value)
    return value


# ---------- Argument checks ----------

def check_args(rules, args, session):
    """Raise Blocked unless the arguments match the rules exactly."""
    if not isinstance(args, dict) or set(args) != set(rules):
        raise Blocked(f"expected these details: {', '.join(sorted(rules))}")
    for name, rule in rules.items():
        value, kind = args[name], rule["type"]
        if kind == "own_customer":
            ok = session.customer_id is not None and value == session.customer_id
        elif kind == "choice":
            ok = isinstance(value, str) and value in rule["choices"]
        elif kind == "money":
            # Whole cents only. This also refuses true, "50", NaN and infinity.
            ok = (type(value) in (int, float) and 0 < value <= rule["max"]
                  and abs(value * 100 - round(value * 100)) < 1e-6)
        elif kind == "text":
            ok = (isinstance(value, str) and 0 < len(value) <= rule.get("max", 200)
                  and ("pattern" not in rule or re.fullmatch(rule["pattern"], value) is not None))
        else:
            raise ValueError(f"unknown rule type in the policy: {kind}")
        if not ok:
            raise Blocked(f"'{name}' is not allowed here")


# ---------- The guard ----------

SCHEMA = """
CREATE TABLE IF NOT EXISTS log (
  id INTEGER PRIMARY KEY, at REAL, conversation TEXT, role TEXT, tool TEXT, outcome TEXT,
  args TEXT, note TEXT, cents INTEGER, previous TEXT, hash TEXT);
CREATE TRIGGER IF NOT EXISTS log_no_update BEFORE UPDATE ON log
  BEGIN SELECT RAISE(ABORT, 'the log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS log_no_delete BEFORE DELETE ON log
  BEGIN SELECT RAISE(ABORT, 'the log is append-only'); END;
CREATE TABLE IF NOT EXISTS approvals (
  id TEXT PRIMARY KEY, at REAL, conversation TEXT, role TEXT, customer_id TEXT,
  tool TEXT, args TEXT, status TEXT, decided_by TEXT);
"""
ASKED = "('allowed', 'blocked', 'waiting')"  # every request gets exactly one of these


class Guard:
    def __init__(self, policy, tools, db_path, stop_file, clock=time.time):
        self.policy, self.tools, self.clock = policy, tools, clock
        self.stop_file = Path(stop_file)
        self.db = sqlite3.connect(db_path, isolation_level=None)
        self.db.executescript(SCHEMA)

    def call(self, session, tool, args):
        """The only function the agent can reach. Returns a dict and never raises Blocked."""
        with Transaction(self.db):
            try:
                rule = self._check(session, tool, args)
            except Blocked as reason:
                self._log(session, tool, "blocked", args, str(reason))
                return {"status": "blocked", "reason": str(reason)}
            if rule.get("needs_approval"):
                return self._queue(session, tool, args)
            self._log(session, tool, "allowed", args, cents=self._cents(rule, args))
        # Logged first, then run. If the log can't be written, nothing happens.
        return self._run(session, tool, args)

    def _check(self, session, tool, args, approved=False):
        limits = self.policy["limits"]
        if self.stop_file.exists():
            raise Blocked("the agent is switched off")
        if not approved:
            recent = self._one(f"SELECT COUNT(*) FROM log WHERE outcome IN {ASKED} AND "
                               "conversation = ? AND at > ?", session.conversation_id, self.clock() - 60)
            if recent >= limits["calls_per_minute_per_conversation"]:
                raise Blocked("too many requests, slow down")
        allowed = self.policy["roles"].get(session.role, {}).get("tools", [])
        if tool not in allowed or tool not in self.policy["tools"] or tool not in self.tools:
            raise Blocked("this tool is not on the list for this role")
        rule = self.policy["tools"][tool]
        check_args(rule["args"], args, session)
        day_ago = self.clock() - 86400
        if "max_per_day" in rule:
            used = self._one("SELECT COUNT(*) FROM log WHERE outcome = 'allowed' AND tool = ? "
                             "AND at > ?", tool, day_ago)
            if used >= rule["max_per_day"]:
                raise Blocked("daily limit reached for this tool")
        cents = self._cents(rule, args)
        if cents:
            spent = self._one("SELECT COALESCE(SUM(cents), 0) FROM log WHERE outcome = 'allowed' "
                              "AND at > ?", day_ago)
            if spent + cents > limits["spend_per_day"] * 100:
                raise Blocked("daily spending limit reached")
        return rule

    def _run(self, session, tool, args):
        try:
            result = self.tools[tool](**args)
        except Exception as error:
            # It may have half worked, so the money stays counted. A person should look.
            self._log(session, tool, "failed", args, type(error).__name__)
            return {"status": "failed", "reason": "the tool had a problem, hand over to a person"}
        self._log(session, tool, "done", args)
        return {"status": "done", "result": result}

    # ----- Approvals. Call these from your staff screen, never give them to the agent -----

    def _queue(self, session, tool, args):
        packed = json.dumps(args, sort_keys=True)
        # Asking five times must not create five refunds.
        same = self.db.execute("SELECT id FROM approvals WHERE status = 'waiting' AND conversation = ? "
                               "AND tool = ? AND args = ? AND at > ?",
                               (session.conversation_id, tool, packed, self._oldest_valid())).fetchone()
        approval_id = same[0] if same else uuid.uuid4().hex[:8]
        if not same:
            self.db.execute("INSERT INTO approvals VALUES (?,?,?,?,?,?,?,'waiting',NULL)",
                            (approval_id, self.clock(), session.conversation_id, session.role,
                             session.customer_id, tool, packed))
        self._log(session, tool, "waiting", args, f"approval {approval_id}")
        return {"status": "waiting", "approval_id": approval_id,
                "reason": "a person has to approve this. Do not say it is done"}

    def waiting(self):
        """Unmasked on purpose: the approver has to see exactly what will happen."""
        rows = self.db.execute("SELECT id, customer_id, tool, args FROM approvals WHERE "
                               "status = 'waiting' AND at > ?", (self._oldest_valid(),))
        return [{"id": i, "customer_id": c, "tool": t, "args": json.loads(a)} for i, c, t, a in rows]

    def decide(self, approval_id, person, approve):
        """`person` must come from your staff login. Runs the saved request, once."""
        if person not in self.policy["approvers"]:
            raise PermissionError("this person can't approve requests")
        with Transaction(self.db):
            row = self.db.execute("SELECT conversation, role, customer_id, tool, args FROM approvals "
                                  "WHERE id = ? AND status = 'waiting' AND at > ?",
                                  (approval_id, self._oldest_valid())).fetchone()
            if row is None:
                raise LookupError("no such request, or it was already decided or has expired")
            session, tool, args = Session(*row[:3]), row[3], json.loads(row[4])
            if approve:
                try:  # The limits and the off switch still count, even after a yes.
                    rule = self._check(session, tool, args, approved=True)
                except Blocked as reason:
                    self._log(session, tool, "approval blocked", args, str(reason))
                    return {"status": "blocked", "reason": str(reason)}
            self.db.execute("UPDATE approvals SET status = ?, decided_by = ? WHERE id = ?",
                            ("approved" if approve else "refused", person, approval_id))
            if not approve:
                self._log(session, tool, "refused", args, f"by {person}")
                return {"status": "refused"}
            self._log(session, tool, "allowed", args, f"approved by {person}", self._cents(rule, args))
        return self._run(session, tool, args)

    def _oldest_valid(self):
        return self.clock() - self.policy["limits"]["approval_expires_hours"] * 3600

    # ----- Log -----

    def _log(self, session, tool, outcome, args, note="", cents=0):
        last = self.db.execute("SELECT hash FROM log ORDER BY id DESC LIMIT 1").fetchone()
        previous = last[0] if last else ""
        row = [float(self.clock()), session.conversation_id, session.role, mask(str(tool))[:60], outcome,
               json.dumps(mask(args), sort_keys=True, default=str), mask(note), cents]
        self.db.execute("INSERT INTO log (at, conversation, role, tool, outcome, args, note, cents, "
                        "previous, hash) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (*row, previous, _fingerprint(previous, row)))

    def log_is_intact(self):
        """Each line carries a fingerprint of the one before it, so an edited line shows up."""
        previous = ""
        for *row, saved_previous, saved in self.db.execute(
                "SELECT at, conversation, role, tool, outcome, args, note, cents, previous, hash "
                "FROM log ORDER BY id"):
            if saved_previous != previous or saved != _fingerprint(previous, row):
                return False
            previous = saved
        return True

    def _cents(self, rule, args):
        return round(args[rule["counts_as_spend"]] * 100) if "counts_as_spend" in rule else 0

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
        self.db.execute("ROLLBACK" if error_type else "COMMIT")

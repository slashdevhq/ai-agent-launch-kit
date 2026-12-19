"""Shows each rule at work, with pretend tools. Run: python3 guardrails/demo.py"""
import json
import tempfile
from pathlib import Path

from guard import Guard, Session

policy = json.loads((Path(__file__).parent / "policy.json").read_text())
tools = {  # Pretend tools. Nothing is sent, saved or paid.
    "get_account": lambda customer_id: {"plan": "Basic", "next_visit": "March 3"},
    "issue_refund": lambda customer_id, amount: f"refunded ${amount:.2f}",
    "delete_account": lambda customer_id: "deleted",
}


def show(title, answer):
    print(f"{title}\n   -> {answer['status']}: {answer.get('reason') or answer.get('result') or ''}")


with tempfile.TemporaryDirectory() as folder:
    stop = Path(folder) / "STOP"
    guard = Guard(policy, tools, Path(folder) / "guard.db", stop)
    dana = Session("chat-1", "support", "DEMO-1001")

    show("Read the customer's own account", guard.call(dana, "get_account", {"customer_id": "DEMO-1001"}))
    show("Read someone else's account", guard.call(dana, "get_account", {"customer_id": "DEMO-2002"}))
    show("Use a tool that isn't on the list", guard.call(dana, "delete_account", {"customer_id": "DEMO-1001"}))
    show("Refund $5,000", guard.call(dana, "issue_refund", {"customer_id": "DEMO-1001", "amount": 5000}))
    asked = guard.call(dana, "issue_refund", {"customer_id": "DEMO-1001", "amount": 99})
    show("Refund $99", asked)
    show("A manager approves the $99", guard.decide(asked["approval_id"], "demo.manager", True))
    show("An agent sends an email address and a key", guard.call(
        dana, "get_account", {"customer_id": "dana@example.com", "api_key": "made-up-key"}))
    stop.touch()
    show("Anything, after the off switch", guard.call(dana, "get_account", {"customer_id": "DEMO-1001"}))

    print("\nThe log, with private details masked:")
    for tool, outcome, args, note in guard.db.execute("SELECT tool, outcome, args, note FROM log ORDER BY id"):
        print(f"   {outcome:<8} {tool:<15} {args} {note}".rstrip())
    print(f"\nLog intact: {guard.log_is_intact()}")
    guard.db.close()

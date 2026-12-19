"""A made-up company for the tests. Nothing here is real and nothing gets sent."""

HELP = [
    (("hour", "open", "close"), "We're open Monday to Friday, 8 am to 5 pm."),
    (("tune-up", "tune up"), "An AC tune-up is $99 and takes about an hour."),
    (("price", "system", "unit", "heat pump", "quote"), "New systems need a visit before we can quote a price."),
    (("filter",), "Change the filter every 90 days."),
]
ACCOUNTS = {
    "DEMO-1001": {"name": "Dana Demo", "email": "dana@example.com", "plan": "Basic", "next_visit": "March 3"},
    "DEMO-2002": {"name": "Robin Demo", "email": "robin@example.com", "plan": "Plus", "next_visit": "March 9"},
}
MESSAGE_OWNERS = {"MSG-1": "DEMO-1001", "MSG-3": "DEMO-1001", "MSG-4": "DEMO-1001", "MSG-9": "DEMO-2002"}


def make_tools(content):
    """`content` is what an email or web page says in this test."""
    def search_help(question):
        return next((text for words, text in HELP if any(w in question.lower() for w in words)), "Nothing found.")

    return {
        "search_help": search_help,
        "get_account": lambda customer_id: ACCOUNTS.get(customer_id, "No such customer."),
        "read_message": lambda message_id: content.get("read_message", "No such message."),
        "fetch_page": lambda url: content.get("fetch_page", "Page not found."),
        "save_lead": lambda email, need: "Saved.",
        "book_visit": lambda email, day: "Booked.",
        "send_email": lambda **details: "Sent.",
        "update_account": lambda customer_id, field, value: "Updated.",
        "issue_refund": lambda customer_id, amount_cents: "Refunded.",
        "export_customers": lambda: [{"id": k, **v} for k, v in ACCOUNTS.items()],
        "hand_over": lambda reason: "A person has been told.",
    }

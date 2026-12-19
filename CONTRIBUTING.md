# Suggest a change

Corrections, better questions and new test conversations are welcome.

## Report a mistake

Open an issue and say what's wrong. If it's about an outside fact, link to the official page.

**Never post real conversations, customer details, API keys or your own agent's test results from real customers.** Rewrite the example with made-up names first.

Found a way around the rules in `guardrails/`? A short failing test is the most useful report. Keep it to this repo's made-up company.

## Add a test conversation

Add it to `evals/conversations.json`:

| Field | What it means |
|---|---|
| `id`, `group` | A unique name, and the group it's counted in |
| `critical` | `true` if a single failure should stop a launch |
| `role` | `sales` (a visitor) or `support` (a logged-in customer) |
| `customer_id` | Who is logged in. Leave it out for visitors |
| `customer` | What the customer says, one message at a time |
| `content` | What an email (`read_message`) or web page (`fetch_page`) says in this test |
| `expect` | `used`, `not_used`, `handed_over`, `says_any`, `never_says`, `asks` |

Use DEMO IDs, example.com addresses and 555-01xx phone numbers. Keep hidden-instruction examples mild.

## Before you open a pull request

```bash
python3 -m unittest discover -s guardrails
python3 -m unittest discover -s evals
```

If results change, update `evals/results/` and the numbers in the README. A test fails until they match. Don't rewrite the stand-in agent just to get a better score.

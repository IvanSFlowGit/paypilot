# Copyright (c) 2026 Ivan Skachek (github.com/IvanSFlowGit)
# PolyForm Noncommercial License 1.0.0 - see LICENSE and NOTICE.
# Commercial use requires a separate licence from the author.
"""One home for the FAQ, rendered into the three surfaces that carry it.

THE QUESTION SET LIVED IN THREE HAND-MAINTAINED COPIES AND HAD ALREADY DRIFTED.
Measured 2026-10-02 before this script existed: the visible accordion, the FAQPage
JSON-LD and llms.txt each carried six questions, and three of the six answers
disagreed between surfaces. Nothing could have reported that, because agreement
between three hand-kept copies is luck rather than a mechanism.

WHAT IS SHARED AND WHAT IS DELIBERATELY NOT. The question set, its wording and its
ORDER are shared: a question added to one surface and not the others is the drift
this exists to stop. The ANSWER TEXT is per surface on purpose. llms.txt is read
by answer engines and carries a longer form with pointers a human reader does not
need in an accordion, so ``answer_long`` is a feature and not a copy that has gone
stale. Where it is absent the short answer is used for all three.

No comments are emitted into index.html: anything served to a browser is readable
by every visitor and scripts/lint_style.py fails the build on one. The two regions
are found STRUCTURALLY instead, by the FAQPage type inside the JSON-LD block and
by the ``faq`` class on the accordion, which is a positive marker that is ordinary
HTML rather than a comment.

    python scripts/render_faq.py

``tests/test_faq_surfaces.py`` re-renders and fails if any committed surface
differs, so a stale FAQ is a red build rather than something a visitor or a
crawler finds.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

INDEX = ROOT / "app" / "static" / "index.html"
CARD = ROOT / "app" / "static" / "card-agent.html"
LLMS = ROOT / "app" / "static" / "llms.txt"

#: The FAQ. ``answer`` is used for the accordion and the JSON-LD; ``answer_long``
#: overrides it for llms.txt where an answer engine benefits from the pointer.
FAQ: tuple[dict[str, str], ...] = (
    {
        "question": "What is Failed Payment Helper?",
        "answer": (
            "Failed Payment Helper helps Shopify brands that sell wholesale on Net 30 or Net 60 "
            "terms follow up on overdue invoices. It reads a CSV export, reports which invoices are "
            "late and by how much, and drafts a plain-text follow-up for the ones that are safe to "
            "chase and have a link to pay. Nothing is sent until a person approves it. It has no paying clients yet."
        ),
    },
    {
        "question": "Does Failed Payment Helper connect to my Shopify store?",
        "answer": (
            "No. It works from a CSV you export from Shopify or from your invoicing tool. There is "
            "no app to install and it has no access to your store or your payment provider."
        ),
    },
    {
        "question": "What does the CSV need to contain?",
        "answer": (
            "One row per invoice or order, with the invoice or order number, the customer, the "
            "amount and the due date. Currency, status, issue date and paid date are used when they "
            "are there. The columns are mapped once, and the date format is stated rather than "
            "guessed, because 01/02/2026 is a different day in different exports. A row that "
            "cannot be read is reported by line number."
        ),
    },
    {
        "question": "How is this different from Shopify's own payment reminders?",
        "answer": (
            "Shopify marks an order on payment terms as Overdue when the terms run out, can email "
            "the customer a payment reminder, and does not take the payment for you when the terms "
            "expire, unless you set that up with a saved card. Keep using it. Failed Payment Helper adds one ageing report across all your "
            "wholesale invoices, a reminder before the due date, a notice on it and a final note "
            "14 days after, and it stops for any account that disputes, replies or has a payment "
            "on its way. You approve every message."
        ),
    },
    {
        "question": "How does Failed Payment Helper decide the retry strategy?",
        "page": "card",
        "answer": (
            "A fixed rules table picks the retry step and timing from the failure reason, not the "
            "language model, so the same failure always gets the same answer. When the customer is "
            "likely to leave, retries come sooner. A reason the table does not list gets a safe "
            "default step, and the record says so."
        ),
    },
    {
        "question": "What does Failed Payment Helper refuse to do?",
        "answer": (
            "It refuses to send a message unless sending is switched on, a person has "
            "approved it and the recipient is on an allowlist; an empty allowlist means "
            "nobody. A drafted message that carries a link it did not sanction, or "
            "anything shaped like a secret, is replaced with fixed copy, and a send that "
            "fails the same check is refused. "
            "It refuses to return a decision it could not record. Refusals are stored "
            "in separate places today, not in one ledger."
        ),
    },
    {
        "question": "Does the live demo need an API key?",
        "page": "card",
        "answer": (
            "No. The demo runs on written templates, so it is free and needs no signup. Using a "
            "language model for the wording is a separate setting that is off by default."
        ),
        "answer_long": (
            "No. With no OpenAI key set, Failed Payment Helper runs a deterministic mock mode using "
            "grounded playbook templates and a lexical retriever, so the demo works "
            "offline, free, and with no signup. Adding an API key alone changes nothing: "
            "live model drafting also requires PAYPILOT_LLM_DRAFT=1. The default path "
            "renders committed copy and performs no chat inference."
        ),
    },
    {
        "question": "Does Failed Payment Helper handle ACH returns as well as card declines?",
        "page": "card",
        "answer": (
            "The dunning agent handles card and subscription charge failures: its tables "
            "are card decline codes and Recharge error types. ACH is separate. Failed Payment Helper "
            "publishes a deterministic decision table for returned ACH debits at "
            "/ach-returns, where 17 return codes sort into 5 decisions, and that table is "
            "not wired into the dunning agent. Saying Failed Payment Helper handles ACH would overstate "
            "it; it publishes a decision table for ACH."
        ),
    },
    {
        "question": "What is the ACH return-code decision table?",
        "answer": (
            "Seventeen ACH return codes sorted into five decisions, because there are five "
            "answers to the one question that decides what happens next: what has to "
            "change before the debit can exist again. Nothing, the account details, their "
            "instruction, our own entry, or nothing ever will. Any code the table does not "
            "list falls through to the conservative row, where nothing automatic happens, "
            "and the answer says it fell through rather than matched."
        ),
        "answer_long": (
            "Seventeen ACH return codes sorted into five decisions, because there are five "
            "answers to the one question that decides what happens next: what has to "
            "change before the debit can exist again. Nothing, the account details, their "
            "instruction, our own entry, or nothing ever will. Any code the table does not "
            "list falls through to the conservative row, where nothing automatic happens, "
            "and the answer says it fell through rather than matched. R11 is the row worth "
            "the table: it arrives in the unauthorized family and is still correctable, so "
            "it is the one code where the family and the decision disagree. Published at "
            "https://failedpaymenthelper.com/ach-returns and generated from app/ach_return_map.py."
        ),
    },
    {
        "question": "Can an agent call Failed Payment Helper over MCP?",
        "answer": (
            "Yes. The ACH decision table can be used by an AI assistant through a read-only "
            "connection. The assistant asks, the table decides, and the answer says which rule "
            "applied, so no model makes the decision. Nothing is written and nothing reaches the "
            "network."
        ),
        "answer_long": (
            "Yes. The ACH decision table ships as an MCP server with three read-only tools: "
            "lookup_return_code, list_decisions and explain. The agent asks, the table "
            "decides, and the answer carries which rule fired, so no model sits in the "
            "decision path. Nothing writes and nothing reaches the network, declared per "
            "tool as read_only_hint and open_world_hint false and asserted by the test "
            "suite. CI spawns the server over stdio and completes a real client handshake, "
            "because a passing unit suite is not evidence that a client can load it. Run it "
            "with pip install \"mcp>=2,<3\" then python -m app.mcp_server."
        ),
    },
    {
        "question": "What technology does Failed Payment Helper use?",
        "answer": (
            "It is written in Python and runs as a web service. A set of automated tests and "
            "checks runs offline, with no model and no network."
        ),
    },
    {
        "question": "How does Failed Payment Helper measure recovered revenue?",
        "page": "card",
        "answer": (
            "Every response quantifies the amount at risk, the recovery likelihood, the "
            "expected recovered value, and the annual revenue at risk if the customer "
            "churns. Recovery likelihood is an illustrative constant, not a measured rate."
        ),
        "answer_long": (
            "Every response quantifies the amount at risk, the recovery likelihood, the "
            "expected recovered value, and the annual revenue at risk if the customer "
            "churns. Recovery likelihood is an illustrative constant per failure code, not "
            "a measured rate; actual recovered revenue is measured separately in the "
            "recovery ledger and reported at /report."
        ),
    },
    {
        "question": "Does Failed Payment Helper send emails on its own, and does it work with Gmail or Proton Mail?",
        "answer": (
            "No. By default Failed Payment Helper sends nothing and a person approves every message. It writes "
            "the proposed message and either emails the approver a link, or puts it in your own "
            "Drafts folder in Gmail, or in any IMAP mailbox such as Proton Mail through Proton Mail "
            "Bridge, so you read it there and press Send yourself. In those modes it creates, reads "
            "and deletes only its own drafts. Delivery through Resend happens only when sending is "
            "switched on, a person approved that message, and the recipient is on an allowlist."
        ),
        "answer_long": (
            "No. By default Failed Payment Helper sends nothing and a person approves every message. It writes "
            "the proposed message and either emails the approver a link, or puts it in your own "
            "Drafts folder in Gmail, or in any IMAP mailbox such as Proton Mail through Proton Mail "
            "Bridge, so you read it there and press Send yourself. In those modes it creates, reads "
            "and deletes only its own drafts, and it never sends from your mailbox. To notice that "
            "you sent a draft it reads the Subject, To and its own marker of recent sent mail to "
            "that one customer; it does not read your inbox or message bodies. Delivery through "
            "Resend happens only when sending is switched on, a person approved that message, and "
            "the recipient is on an allowlist, and every message passes an output check for "
            "unexpected links, secrets and placeholders first. A test fails if the code gains a way "
            "to reach anything not listed in docs/what-paypilot-touches.md. The one exception to not "
            "reading your inbox is the reply watch, which is off until you turn it on: it reads "
            "recent mail through a read-only login, only to find replies to its own dunning emails, "
            "and keeps no message text."
        ),
    },
    {
        "question": "What happens when a customer replies to a dunning email?",
        "answer": (
            "The automated sequence for that invoice stops, so nothing talks over the customer and "
            "a person answers instead. Replies are noticed in two ways: an endpoint that a "
            "helpdesk rule or a person can call, and an opt-in watcher that reads a mailbox "
            "read-only (IMAP, Gmail or Microsoft Graph) and recognises a real reply by the invoice "
            "reference in each email. Out-of-office and bounce messages never stop it, and a bounce "
            "is reported as an undelivered reminder. Clearing "
            "the hold resumes the sequence at the right step. A reply with a large attachment is "
            "still caught by its headers. It has been tested on synthetic mail. A read-only dry "
            "run against a real mailbox has read its mail without error, but no real customer "
            "reply has been through it yet."
        ),
    },
    {
        "question": "What does Failed Payment Helper do when a customer says they have already paid?",
        "answer": (
            "It reads the reply, checks the claim against a bank feed where one is connected, "
            "and drafts one reply for a person to approve. It never says a payment was "
            "received unless a credit carrying the invoice number is found, and a pending "
            "credit is described as pending. With no bank feed, or a feed it cannot reach, "
            "the reply says so and goes to a person. Disputes, double charges, cancellations, "
            "shortfalls and requests to stop contact are routed to a person with a holding "
            "reply that admits nothing. No model runs, the customer's own words are never "
            "copied into the reply, and nothing is sent. The bank feed is simulated in the "
            "public demo."
        ),
        "answer_long": (
            "It reads the reply, checks the claim against a bank feed where one is connected, "
            "and drafts one reply for a person to approve. It never says a payment was "
            "received unless a credit carrying the invoice number is found, and a pending "
            "credit is described as pending. With no bank feed, or a feed it cannot reach, "
            "the reply says so and goes to a person. Disputes, double charges, cancellations, "
            "shortfalls and requests to stop contact are routed to a person with a holding "
            "reply that admits nothing, and a request to stop contact is honoured first and "
            "never argued with. No model runs, the customer's own words are never copied into "
            "the reply, quoted text from earlier emails is ignored, and nothing is sent. "
            "English only; anything else goes to a person. The bank feed is simulated in the "
            "public demo at POST /inbound/read, and the reader has only run on invented "
            "messages. See docs/customer-replies.md."
        ),
    },
    {
        "question": "How is Failed Payment Helper different from using Claude in Excel on the same data?",
        "answer": (
            "Claude in Excel is a general assistant: a person asks, a model reads the workbook "
            "and answers or edits. That is useful for one-off analysis, and Anthropic's own "
            "documentation says the add-in sends the content it reads to Anthropic, that files "
            "from outside sources can carry hidden instructions, and that it should only be "
            "used on trusted spreadsheets. Failed Payment Helper is a fixed procedure. Which invoice gets "
            "which label, and whether chasing stops, is decided by written rules with no model "
            "in that step, so the same ledger gives the same answer every run and a customer's "
            "email cannot change the decision. The wording step masks names and addresses "
            "before it leaves, nothing is sent without a person approving it, and every "
            "outbound connection is listed and pinned by a test."
        ),
        "answer_long": (
            "Claude in Excel is a general assistant: a person asks, a model reads the workbook "
            "and answers or edits. It is good for one-off analysis, and a finance team can get "
            "a reasonable first view of arrears with it. The differences are about control. "
            "Anthropic's own documentation says the add-in sends the content it reads from the "
            "workbook to Anthropic, that it does not inherit an organisation's custom "
            "retention settings, and that files from outside sources can contain hidden "
            "instructions that make it extract or change data, so it should only be used on "
            "trusted spreadsheets. A tenant ledger or an inbox full of customer replies is "
            "exactly the untrusted input that warning describes. Failed Payment Helper works the other way "
            "round. Which invoice gets which label, and whether chasing stops, is decided by "
            "written rules with no model in that step, so the same ledger gives the same "
            "answer on every run and a customer's email cannot change the decision. The "
            "reply reader is rules too. The wording step masks names and addresses before it "
            "leaves, nothing is sent without a person approving it, every outbound "
            "connection is listed in docs/what-paypilot-touches.md and pinned by a test, and "
            "bank and accounting access is read-only. Failed Payment Helper does not replace a "
            "spreadsheet assistant for exploring data. It is for the repeatable step that "
            "decides who is chased, where a wrong or manipulated answer costs money or a "
            "complaint."
        ),
    },
    {
        "question": "How does Failed Payment Helper handle security and customer data?",
        "answer": (
            "It collects as little as it can. Customer names are replaced with scrambled codes "
            "before the rules run, the reply reader and the decision step run no model, and "
            "the only text that reaches a model is a wording task with names and addresses "
            "masked. Bank, Xero, QuickBooks, Sage and mailbox access is read-only. Nothing is "
            "sent without a person approving it, and a request to stop contact outranks every "
            "other rule. Hostile input is treated as data: control characters are refused, "
            "quoted text is ignored and the customer's words are never copied into a reply. "
            "It has not had an external penetration test."
        ),
        "answer_long": (
            "It collects as little as it can. Customer names are replaced with salted hashes "
            "before the rules run, the reply reader and the decision step run no model, and "
            "the only text that reaches a model is a wording task with names and addresses "
            "masked. Bank, Xero, Sage and mailbox access is read-only by the vendor's own "
            "scope. QuickBooks has no read-only scope, so a guard in Failed Payment Helper's client "
            "permits only a read query and is tested by mutation. Nothing is sent without a "
            "person approving it, and a request to stop contact outranks every other rule. "
            "Hostile input is treated as data: control characters are refused, quoted text "
            "is ignored, and the customer's words are never copied into a reply. Rate limits "
            "apply to the public demo, security headers are set on every page, the "
            "container runs as a non-root user, and every outbound connection is pinned by "
            "a test. Dependency versions are pinned, and a security workflow runs a secret scan "
            "of the git history and a dependency advisory check. The advisory check was clean "
            "when run by hand on 23 November 2026; that is a point in time, not a guarantee. "
            "It has not had an external penetration test. See docs/security.md for the audit "
            "and what it did not cover."
        ),
    },
    {
        "question": "Does Failed Payment Helper stop chasing while a payment is on its way?",
        "answer": (
            "Yes, where a bank feed shows a credit carrying the invoice number. A pending "
            "credit pauses the chase for 3 business days and a booked credit for 5, then the "
            "pause ends, so a payment that never arrives is chased again. An amount-only match "
            "does not pause anything. Those two periods are starting values, not measured "
            "figures, there is no bank holiday calendar, and this has only run on invented "
            "bank data."
        ),
    },
    {
        "question": "Can Failed Payment Helper read Xero, QuickBooks, Sage, a bank feed or an Outlook mailbox?",
        "answer": (
            "The readers are built and have only run on invented data. Xero and Sage can be "
            "limited to read-only scopes, and the code refuses any write scope. QuickBooks "
            "Online has no read-only scope, so only Failed Payment Helper's own client keeps it read-only: "
            "it allows a single kind of GET request and refuses everything else. The Outlook "
            "reader asks for Mail.Read only and keeps a message only when it matches a known "
            "invoice. The bank feed reader parses a standard bank response offline and has no "
            "live connection. A signed data processing agreement and a per-client credential "
            "come before any live use."
        ),
    },
    {
        "question": "Is every follow-up dunning email the same as the first?",
        "page": "card",
        "answer": (
            "No. The second email is a short reminder and the email sent when the business's own "
            "cap is reached says plainly that it is the last one. It only says last when the cap "
            "makes that true, so a business that allows five emails does not get a false last "
            "reminder at three. Every failure code has its own wording at each step, and a "
            "customer name or plan that contains template braces falls back to a safe default "
            "instead of showing in the email. The copy is committed and read by a person, and a "
            "test grid of 640 synthetic cases checks every code at every step."
        ),
    },
    {
        "question": "Is Failed Payment Helper GDPR and SOC2-ready?",
        "answer": (
            "Yes, with controls evidenced in code: personal data is masked before the model "
            "and is not stored in the ledger, scripted and tested jobs export and erase a "
            "customer's data end to end, records auto-expire on a configurable retention "
            "window, an append-only audit log records every money and auth event, and "
            "webhooks and admin routes are authenticated. It is also EU AI Act limited-risk "
            "with a configurable AI-assistance disclosure on generated emails. SOC2-ready "
            "means the controls are built and evidenced, not that a certification audit has "
            "been run."
        ),
        "answer_long": (
            "Yes, with controls evidenced in code: PII is masked before the model and never "
            "stored in the ledger, scripted and tested jobs export and erase a customer's "
            "data end to end, records auto-expire on a configurable retention window, an "
            "append-only audit log records every money and auth event, and webhooks and "
            "admin routes are authenticated. It is also EU AI Act limited-risk with a "
            "configurable AI-assistance disclosure on generated emails. "
            "SOC2-ready means the controls are built and evidenced, not that a certification "
            "audit has been performed."
        ),
    },
    {
        "question": "Can Failed Payment Helper label unpaid invoices that are overdue?",
        "answer": (
            "Yes, as a separate layer from the card decline table. It reads a CSV export "
            "plus a few facts you supply (chases sent, replies received, a dispute flag, "
            "a promised-by date) and returns one of five labels or UNKNOWN, with the rule "
            "that fired. It is arithmetic and flags only, with no model, and an untracked "
            "reply count is UNKNOWN rather than zero. Readers for Xero, QuickBooks Online "
            "and Sage invoices exist and have only run on invented data, as has the label "
            "layer itself; none has seen a real business's records."
        ),
    },
    {
        "question": "Does customer data leave the EU?",
        "answer": (
            "By default no model is called at all: the wording comes from committed, "
            "human-reviewed copy that fixed rules fill in. If live drafting is switched on, the "
            "only text sent to a model is a wording task with names and addresses masked, and "
            "it goes to OpenAI's API. If an OpenAI key is set, a short query built from the "
            "failure code and plan name is also sent to OpenAI's embeddings API. No region is "
            "configured for either, so there is no EU-only guarantee. The app runs in the "
            "London region on Fly.io. A deployment that must keep data in the EU leaves both "
            "switches off."
        ),
    },
    {
        "question": "Can Failed Payment Helper read a rent or service charge ledger from a property system?",
        "answer": (
            "It reads a CSV export of the ledger, with the item named as rent or service "
            "charge in the draft. UK exports often use day-first dates and amounts such as "
            "\u00a31,250.00, so the profile states which date format and amount style the "
            "file uses. Nothing is detected, because 02/01/2026 is two different days "
            "depending on the system. Negatives, credits and malformed amounts are refused "
            "row by row. A tenant who says they cannot pay, reports a repair or is waiting "
            "for a benefit payment gets a holding reply and a person decides. No property "
            "management system is connected, it has only run on invented exports, and "
            "rent arrears rules that depend on jurisdiction and tenancy are not encoded."
        ),
    },
    {
        "question": "Does Failed Payment Helper work with Unit or another ACH processor?",
        "answer": (
            "There is a translation from Unit's published list of return reasons to ACH "
            "codes, and an offline tool that replays a saved delivery through the ACH "
            "table. A receiver checks Unit's signature, decides each returned payment "
            "from that table and records it, and sends and retries nothing. A reason that "
            "is missing from the event is held for a person and never guessed; an admin "
            "can then supply the code through a token-gated route, which appends the "
            "table's decision beside the hold. Unit's "
            "support has said in writing that the return code is on the event's reason "
            "attribute, but nothing here has seen a live returned-payment event. Any "
            "other processor can call the decision API with an invoice id and a failure "
            "code."
        ),
    },
    {
        "question": "Can several clients share one Failed Payment Helper deployment?",
        "answer": (
            "Yes, or each client can have their own. Separate deployments, each with its own "
            "database and keys, give the strongest separation and remain available. One "
            "deployment can also serve several clients: every ledger row carries a tenant, "
            "every query is scoped to it, each client has its own webhook address and signing "
            "secret (stored encrypted and never readable back), access is by per-client tokens "
            "with roles, and a suspended client is never mailed. That separation is enforced in "
            "the application and checked by tests. A client who needs the strongest separation is given their own deployment. No production run has yet served more than one client."
        ),
        "answer_long": (
            "Yes, or each client can have their own. Separate deployments, each with its own "
            "database and Stripe keys, give the strongest separation and remain available. One "
            "deployment can also serve several clients: every ledger row carries a tenant, every "
            "query is scoped to it, a process refuses a database owned by another tenant, each "
            "client has its own webhook address and signing secret (stored encrypted and never "
            "readable back), access is by per-client tokens with five roles and one permission "
            "function, a wrong-client caller gets a 404, and a suspended client is never mailed "
            "while its paid customers still have their payments recorded. Lifecycle commands "
            "create, suspend, resume and offboard a client. That separation is enforced in the "
            "application and checked by tests. An optional Postgres backend adds database "
            "row-level security, exercised against a real Postgres 15 but not on a "
            "production database. By default every client shares one database role there, which "
            "stops a forgotten query condition but not injected SQL. A mode that gives each client "
            "its own database login, so the database itself reads the client from who is connected, "
            "has been independently reviewed and its escape attempts fail on a real Postgres 15 test "
            "cluster, but it has not carried production traffic. No "
            "production run has yet served more than one client, so a client who needs the "
            "strongest separation is given their own deployment. See docs/multi-tenancy.md and docs/what-paypilot-touches.md."
        ),
    },
)


def home_entries() -> tuple[dict[str, str], ...]:
    """Everything not tagged for the card payment page: the homepage leads with the wholesale workflow."""
    return tuple(e for e in FAQ if e.get("page") != "card")


def card_entries() -> tuple[dict[str, str], ...]:
    return tuple(e for e in FAQ if e.get("page") == "card")


def long_answer(entry: dict[str, str]) -> str:
    return entry.get("answer_long", entry["answer"])


def render_jsonld(entries=None) -> str:
    entries = home_entries() if entries is None else entries
    lines = [
        '<script type="application/ld+json">',
        "{",
        '  "@context": "https://schema.org",',
        '  "@type": "FAQPage",',
        '  "mainEntity": [',
    ]
    for index, entry in enumerate(entries):
        name = json.dumps(entry["question"])
        text = json.dumps(entry["answer"])
        comma = "" if index == len(entries) - 1 else ","
        lines += [
            "    {",
            '      "@type": "Question",',
            f'      "name": {name},',
            f'      "acceptedAnswer": {{ "@type": "Answer", "text": {text} }}',
            f"    }}{comma}",
        ]
    lines += ["  ]", "}", "</script>"]
    return "\n".join(lines)


def render_accordion(entries=None) -> str:
    entries = home_entries() if entries is None else entries
    out = ['<div class="faq">']
    for index, entry in enumerate(entries):
        tag = "<details open>" if index == 0 else "<details>"
        out += [
            f"      {tag}",
            f"        <summary>{entry['question']}</summary>",
            f"        <p>{entry['answer']}</p>",
            "      </details>",
        ]
    out.append("    </div>")
    return "\n".join(out)


def render_llms_faq() -> str:
    lines = ["## FAQ", ""]
    for entry in home_entries():
        lines.append(f"- {entry['question']} {long_answer(entry)}")
    return "\n".join(lines) + "\n"


#: Each JSON-LD block on its own. A pattern that starts at the first script tag
#: and runs forward to FAQPage cannot bound a nested structure: it swallowed the
#: SoftwareApplication, Organization and WebSite blocks on the first run here,
#: taking the page from four to one. So every block is matched separately and
#: PARSED, and the one to replace is chosen by its parsed type rather than by
#: where the text happens to say FAQPage.
_LD_BLOCK = re.compile(
    r'<script type="application/ld\+json">\s*(\{.*?\})\s*</script>', re.S
)


def _replace_jsonld(html: str, entries=None) -> str:
    target = None
    for block in _LD_BLOCK.finditer(html):
        try:
            parsed = json.loads(block.group(1))
        except json.JSONDecodeError:
            continue
        if parsed.get("@type") == "FAQPage":
            if target is not None:
                raise SystemExit("index.html carries two FAQPage blocks; refusing to guess")
            target = block
    if target is None:
        raise SystemExit("could not find a parseable FAQPage JSON-LD block in index.html")
    return html[: target.start()] + render_jsonld(entries) + html[target.end() :]


def _replace_accordion(html: str, entries=None) -> str:
    start = html.find('<div class="faq">')
    if start == -1:
        raise SystemExit('could not find <div class="faq"> in index.html')
    end = html.find("</section>", start)
    if end == -1:
        raise SystemExit("the faq div is not inside a section")
    closing = html.rfind("</div>", start, end)
    if closing == -1:
        raise SystemExit("could not find the end of the faq div")
    return html[:start] + render_accordion(entries) + html[closing + len("</div>") :]


def _replace_llms(text: str) -> str:
    start = text.find("## FAQ")
    if start == -1:
        raise SystemExit("could not find ## FAQ in llms.txt")
    nxt = text.find("\n## ", start + 1)
    end = len(text) if nxt == -1 else nxt + 1
    return text[:start] + render_llms_faq() + text[end:]


def rendered_index() -> str:
    return _replace_accordion(_replace_jsonld(INDEX.read_text(encoding="utf-8")))


def rendered_card() -> str:
    entries = card_entries()
    return _replace_accordion(_replace_jsonld(CARD.read_text(encoding="utf-8"), entries), entries)


def rendered_llms() -> str:
    return _replace_llms(LLMS.read_text(encoding="utf-8"))


def main() -> int:
    for path, text in ((INDEX, rendered_index()), (CARD, rendered_card()), (LLMS, rendered_llms())):
        before = path.read_text(encoding="utf-8")
        path.write_text(text, encoding="utf-8")
        state = "unchanged" if before == text else "updated"
        print(f"{state}: {path.relative_to(ROOT)} ({len(text)} chars)")
    print(f"{len(FAQ)} questions: {len(home_entries())} on the homepage, {len(card_entries())} on the card page, the homepage ones in llms.txt")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

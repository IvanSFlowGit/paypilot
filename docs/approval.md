# Human approval of outbound mail

Failed Payment Helper drafts the recovery email. A named person reads the exact text and says
send or skip. Nothing reaches the merchant's customer before that.

This is the default. `PAYPILOT_APPROVAL_MODE` unset, or set to anything it does
not recognise, means a person approves. Unattended sending is `off`, and `off`
has to be written out.

## Modes

| Mode | What the approver does | Needs |
|---|---|---|
| `email` (default) | Opens the email Failed Payment Helper sent them, taps the link, reads the page, presses **Send this email** or **Skip** | A Resend key, an approver address, a public https URL. Works in the Gmail app, Proton, anything |
| `gmail` | Opens the draft in their own Gmail Drafts folder and presses Send there | Everything above, plus Google OAuth credentials and, beyond a small test-user list, Google app verification |
| `imap` | Opens the draft in their mail app and presses Send there. Proton Mail via Bridge, or any IMAP mailbox | An IMAP host Failed Payment Helper can reach. See the IMAP section |
| `off` | Nothing. Mail sends unattended | Written agreement with the merchant. Preflight refuses to call it ready |

**Which mode for which merchant**

| Merchant | Use | Why |
|---|---|---|
| Gmail or Google Workspace, hosted Failed Payment Helper | `email` | Approver taps a link in the Gmail app. No Google verification, no tokens that expire |
| Proton Mail, hosted Failed Payment Helper | `email` | Proton has no public mail API, and Bridge cannot be reached from Fly |
| Proton Mail, Failed Payment Helper on the merchant's own machine | `imap` | Bridge is a local mail server on that machine |
| Wants the approval inside their own Drafts folder | `gmail` or `imap` | Only after the live checks below |

The approval email lands in Proton or Gmail like any other mail, and the page
opens in any browser, so `email` mode needs nothing from either provider.

## What `email` mode guarantees

* **Opening the link sends nothing.** Mail scanners and link previewers fetch
  every URL. The link shows the draft. Sending is a POST from the page.
* **What was read is what is sent.** The body is frozen and hashed when the
  request opens. A changed body is refused, not sent.
* **One decision, once.** The claim is one atomic database update. A double tap
  or a replayed request loses after the first.
* **Re-checked at the moment of sending.** If the customer paid in the hours
  between request and tap, the invoice is closed and nothing is sent. The touch
  cap and the cooldown are checked again too.
* **48 hours, then nothing.** `PAYPILOT_APPROVAL_TTL_HOURS`. An expired request
  sends nothing and is recorded as `approval_expired`.
* **Skip is remembered.** Stripe retries emit a new failure event each time. A
  skipped invoice is not asked about again.
* **The token is stored as a hash.** The raw token exists only in the email.
* **Fails closed.** No approver, no public URL, or an undeliverable request
  means the message is suppressed with a reason.

## Onboarding a merchant

1. Merchant connects Stripe (or Recharge). Set their webhook secret.
2. Set, on the deployment: `PAYPILOT_ALLOWED_RECIPIENTS`, `RESEND_API_KEY`,
   `PAYPILOT_APPROVER_EMAILS` (the person who will approve),
   `PAYPILOT_PUBLIC_BASE_URL` (https), `ADMIN_TOKEN`, `STRIPE_WEBHOOK_SECRET`.
3. Run `python3 scripts/approval_preflight.py --send-test`. Exit 0 and
   `READY`, and the approver should have received the test notice.
4. Switch on `PAYPILOT_SEND_EMAIL=1`.
5. Trigger one real failed payment on a test customer. Confirm the approval email
   arrives, the page shows the text, and Send delivers exactly one email.
6. Cron `POST /approvals/sweep` (admin token) every 15 minutes. It expires
   overdue requests. It is also what settles Gmail drafts.

A data processing agreement with the merchant is signed before step 1.
Customer names, addresses and the message text pass through this service.

## Admin

* `GET /approvals?status=pending`: requests, newest first. No bodies, no hashes.
* `POST /approvals/sweep`: expire overdue requests, reconcile Gmail drafts.

Both need `Authorization: Bearer $ADMIN_TOKEN`.

## Gmail mode: what is and is not verified

Read from Google's documentation on 2026-10-27:

* `gmail.compose`, `gmail.readonly` and `gmail.metadata` are **Restricted**
  scopes. Detecting a send needs a read scope as well as compose.
* On send, "the draft is automatically deleted and a new message with an updated
  ID is created". A draft cannot be followed to its sent message by id.
* An external OAuth app in **Testing** status is "limited to up to 100 test
  users", and "authorizations by a test user will expire seven days from the time
  of consent", refresh tokens included. A production gmail-mode merchant cannot
  run on Testing: Failed Payment Helper would stop being able to see sends every week.
* In production but unverified, the app shows an "Unverified apps warning" and
  is capped at "100 new users in total", for the life of the project.
* A refresh token is also invalidated when "the user changed passwords and the
  refresh token contains Gmail scopes", after six months unused, and beyond 100
  tokens per account per client the oldest is dropped "without warning".

So Gmail API mode needs Google's app verification before it is a product, and
until then it is for an internal pilot with accounts on the test-user list,
re-authorised weekly. Not read: the verification page's own criteria and any
security assessment requirement, which the page returned truncated.

Failed Payment Helper puts a custom header, `X-PayPilot-Approval`, on the draft and finds the
sent message by search. Tested here with a fake client and a mock transport.
**Not tested against a real mailbox**, and not yet known:

1. Whether Gmail keeps that header when a person sends the draft from the app.
   If not, matching falls back to recipient, subject and time, and the approval
   is recorded as `gmail:subject` instead of `gmail:header`.
2. How long after a send the message is searchable. A vanished draft is held as
   pending for `PAYPILOT_GMAIL_GRACE_MINUTES` (15) before it counts as skipped.
3. Whether a person editing the draft before sending changes the match.

To settle them, a human with a Google account runs, once:

```
python3 scripts/approval_preflight.py --gmail-live
```

(one token refresh, one throwaway draft created and deleted), then triggers one
real failure, sends the resulting draft from the Gmail app, and runs
`POST /approvals/sweep`. The approval's `resolved_by` says `gmail:header` or
`gmail:subject`. Record which.

## IMAP mode: Proton Mail (via Bridge) and any IMAP mailbox

Failed Payment Helper speaks plain IMAP: it appends the draft to a Drafts folder, and later
searches Drafts and Sent for the `X-PayPilot-Approval` header.

**Proton Mail.** Read from proton.me/mail/bridge on 2026-10-27: Bridge "is
available only with a paid plan", is "a desktop application that runs in the
background", sets up "a local email server on your computer", and uses "a
separate password from your login password". So:

* A free Proton account cannot use this mode.
* Failed Payment Helper has to run where Bridge runs. A Bridge on a merchant's laptop is not
  reachable from Fly. Hosted Proton merchants use `email` mode.
* The Bridge host, port and connection security are **not** in the pages read, so
  there are no defaults. Read them from the Bridge window. Preflight refuses to
  call the setup ready until host, port, user and password are all set.
* Bridge's certificate is self-signed. Failed Payment Helper skips certificate verification
  for loopback addresses only (`127.0.0.1`, `localhost`, `::1`), where nothing
  outside the machine can intercept the connection, and verifies everything else.

**Gmail over IMAP with an app password** avoids Google's restricted-scope
verification entirely. Google says app passwords "can only be used with accounts
that have 2-Step Verification turned on", may not be offered on "a work, school,
or another organization account", and "aren't recommended and are unnecessary in
most cases" (support.google.com/accounts/answer/185833). Use it for an individual
Gmail account Failed Payment Helper runs next to, not as a general product path. Set
`PAYPILOT_IMAP_DRAFTS_FOLDER=[Gmail]/Drafts` and
`PAYPILOT_IMAP_SENT_FOLDER=[Gmail]/Sent Mail`.

Settings (all read by `app/imap_drafts.py`): `PAYPILOT_IMAP_HOST`,
`PAYPILOT_IMAP_PORT`, `PAYPILOT_IMAP_USER`, `PAYPILOT_IMAP_PASSWORD`,
`PAYPILOT_IMAP_SECURITY` (`ssl` or `starttls`, anything else refuses to connect),
`PAYPILOT_IMAP_DRAFTS_FOLDER`, `PAYPILOT_IMAP_SENT_FOLDER`.

Tested against an in-memory IMAP server that answers the same command shapes
`imaplib` sends: search quoting and injection refusal, exact-marker matching on a
substring-matching search, exact-time filtering, CRLF on append, TLS rules,
connection closing. **Not tested against a real server**, so the human-run check
is:

```
python3 scripts/approval_preflight.py --imap-live
```

which connects, appends a throwaway draft, finds it, deletes it and confirms it
is gone. Then trigger one real failure, send the draft from the mail app, run
`POST /approvals/sweep`, and record whether `resolved_by` says `imap:header` or
`imap:subject`. The same two open questions as Gmail apply, plus whether the
server's `HEADER` search finds the marker at all (every hit is re-checked for an
exact match, but a server that never finds it would look like a refusal after the
grace period).

## Disclosure

With approval on, the AI disclosure line reads "drafted with AI assistance and
reviewed before it was sent", which is true. With `off`, it reads "drafted with
AI assistance", because nobody reviewed it.

## Reply hold

A customer who answers a dunning email has said something no rule table knows. While a reply is on
file for an invoice, no further automated email goes out for it (suppressed as `customer_replied`)
and any pending approval is refused at the re-check, so a person answers instead. A reply is not a
send: it does not spend the touch cap, and clearing the hold resumes the sequence at the right
stage rather than at touch 1.

Set or clear it with `POST /invoices/{invoice_id}/reply` and `{"replied": true}` or `{"replied": false}`
(admin token in single mode, a principal holding `approvals.decide` in multi mode, with `?tenant_id=`).
Failed Payment Helper does not read your inbox: wire this to whatever sees the reply, a helpdesk rule, a mailbox
filter, or a person.

### Automatic detection from a mailbox

Every dunning email ends with `Reference: <invoice id>`. `python scripts/watch_replies.py --provider
gmail --ours billing@yourco.test` reads the mailbox read-only (same credentials as
`mailbox_facts_export.py`), and any real reply quoting a reference sets the hold. Bounces and
out-of-office messages never do. A bounce that quotes a reference is still REPORTED, because the
reminder did not arrive: the scan counts it per invoice, `watch_replies.py` prints "undelivered
reminders" with the invoice ids, and the app logs a count (never an id) when it changes. Nothing is
resent or changed on a bounce. Mail older than the first send or the last clearing is ignored, so
clearing a hold is not undone by re-reading the old reply. An incomplete mailbox read exits 2 and
concludes nothing: a silent mailbox is never read as "no replies". A reply that does not quote the
reference (some clients strip quoted text) is not detected; `POST /invoices/{id}/reply` covers it.

#### Running it automatically

Set `PAYPILOT_REPLY_WATCH=gmail` (or `graph`, `imap`) and the in-app background sweep reads the
mailbox read-only every `PAYPILOT_REPLY_WATCH_MINUTES` (default 10), with no cron. It is off unless
you set it, because reading a mailbox is a data-processing decision. A mailbox that cannot be read in
full, or any error, is logged and concludes nothing: it never sets a hold and never stops the sweep.
Multi-tenant: set `PAYPILOT_REPLY_WATCH=tenant` and each tenant is read only through the mailbox
credentials it holds itself (IMAP settings, a read-only Gmail token, or Microsoft Graph secrets),
never through the platform environment.

Mail the watch could not read at all is counted, not hidden: the result carries a `skipped` count and
a `reply_watch_skipped` warning is logged. On Gmail, a message over the fetch cap (a reply carrying a
large attachment, such as a remittance PDF) is read by its headers only, so the sender-and-subject
match can still hold the invoice. Body text is not read for those, so a reply that lost the
reference and has no salt set cannot be matched.

#### Replies that lost the reference

Set `PAYPILOT_CUSTOMER_SALT` and each dunning send also records a salted hash of the recipient (the
address is never stored). A reply from that sender whose subject is one of our dunning subjects then
holds the invoice even when the client stripped the quoted `Reference:` line. Unrelated mail from the
same person, other senders, and a missing salt all do nothing. If the customer has several open
invoices, all of them are held: a person clears them.

#### Checking it against a real mailbox

`python scripts/watch_replies.py --provider imap --ours billing@yourco.test --dry-run` reads the
mailbox and prints what WOULD be held, writing nothing. Run it first: it proves the credentials, the
read and the matching on your real mail before anything is held. In multi-tenant mode set
`PAYPILOT_REPLY_WATCH=tenant`: each tenant is read ONLY through credentials it holds itself, never the
platform environment, so one tenant's mailbox is never read with another's credentials. A tenant gets
the first of: its IMAP settings, a read-only Gmail token (`gmail_client_id`, `gmail_client_secret`,
`gmail_read_refresh_token`), or Microsoft Graph secrets (`ms_tenant`, `ms_client_id`, `ms_client_secret`,
`ms_refresh_token`), written with the usual write-only secret rotation. The Gmail token is separate from
the draft-approval token on purpose: that one has a wider scope, which the read-only reader refuses.
A tenant with none of these is not watched.

## Approving on the hosted app

`scripts/hosted_chase.sh` opens one invoice-chase approval on the Fly machine, so the link in the approver's email points at the public base URL and works from any device. It takes the same flags as `scripts/invoice_chase.py`. The payer is mailed nothing from the script: the approver presses Send or Skip on the hosted page.

```
sh scripts/hosted_chase.sh --invoice-no INV-7 --amount 583.26 --currency usd --due 2026-12-12 \
  --today 2026-12-09 --greeting Sam --link https://buy.stripe.com/x --recipient payer@example.com
```

The machine needs these as Fly secrets, set by the operator with `flyctl secrets set`: `PAYPILOT_PUBLIC_BASE_URL`, `PAYPILOT_APPROVER_EMAILS`, `PAYPILOT_APPROVAL_MODE=email`, `PAYPILOT_SEND_EMAIL=1`, `PAYPILOT_ALLOWED_RECIPIENTS`, `PAYPILOT_ALLOWED_LINK_HOSTS`, `PAYPILOT_FROM_EMAIL`, `PAYPILOT_CUSTOMER_SALT` and `RESEND_API_KEY`. The script checks by name that the machine sees all of them and creates nothing if one is missing.

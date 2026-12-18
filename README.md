# Invoice Agent

An AI agent that collects invoices from Gmail, reads them with Claude, checks them for errors and fraud signals, waits for a human to approve them, and then posts them to QuickBooks as unpaid bills.

It is built around one idea: **AI does the reading, a person makes the decision, and money is never changed silently.** The agent flags problems instead of fixing them, never rounds an amount, and cannot post anything a person hasn't approved.

![Review screen: an image invoice next to the data Claude extracted](docs/screenshots/03-image-invoice-detail.png)

### What it's for

Every business that buys things receives invoices, usually as PDF attachments by email. Turning them into bills in the accounting system is still mostly manual work. Someone has to:

1. find each invoice email and download the attachment;
2. type the vendor, invoice number, dates, line items and amounts into the accounting software;
3. notice mistakes, such as totals that don't add up or the same invoice sent twice;
4. notice fraud, such as a fake vendor, or a familiar vendor suddenly asking to be paid into a new bank account.

This is slow and repetitive, and errors are expensive: one typo, one duplicate or one fraudulent invoice means real money paid out wrongly.

**Invoice Agent automates steps 1 to 4, and leaves the decision to a person:**

| Task | Before | With Invoice Agent |
|---|---|---|
| Collect invoices from email | Open each email, download each file | Picked up automatically from one Gmail label |
| Enter the data | Type every field by hand | Read by Claude, with the page each value came from |
| Spot errors and duplicates | Rely on someone noticing | Checked automatically and highlighted in red |
| Spot fraud signals | Rely on someone remembering past invoices | New vendors, unusual amounts and changed bank details are flagged |
| Decide | A person | **Still a person**: approve or reject on one screen |
| Enter the bill in QuickBooks | Type it again | Created automatically, only after approval |

The person's job changes from *typing* to *reviewing*: they see the original invoice next to the extracted data, with anything suspicious already pointed out, and click **Approve** or **Reject**.

### Who it's for

- **Small businesses and freelancers** with a steady flow of supplier invoices.
- **Bookkeepers and accountants** processing invoices for several clients.
- **Accounts payable teams** that want fewer typing errors and stronger fraud checks.

### Why a person still approves every invoice

Invoice fraud is common and costly. A typical scam is an email that looks like it comes from a known supplier and asks for payment to a "new" bank account. An AI that paid bills on its own would be an easy target. So the agent does the tedious reading and checking, but it **cannot approve anything itself**. Every decision is made by a named person and recorded in an audit log that can't be edited.

### What reaches the accounting books

A flag is a warning, not a block: many flags are normal, such as `unknown_vendor` on every first invoice from a new supplier. So a person can approve a flagged invoice after checking it. **Nothing touches the accounting until an invoice is approved *and* posted:**

| Invoice's situation | Amount added to the accounting? |
|---|---|
| Flagged or ready, waiting for review | **No** |
| Rejected by a person | **No, never** |
| Approved, but not posted yet | **No** |
| Approved, but posting was refused (totals don't add up, wrong currency, vendor missing) | **No** |
| **Approved and posted** | **Yes:** the full total, exactly as printed, as a bill the business owes |

Where each step sits in a normal accounts payable process:

| Step | Changes the accounting? | Done by |
|---|---|---|
| Invoice collected, read and checked | No: it only exists in the agent's database | The agent |
| Invoice approved or rejected | No: it's only marked "OK to post" or "never post" | **A person** |
| Bill created in QuickBooks | **Yes**: records what is owed | The agent, after approval |
| Bill paid | **Yes**: money leaves the bank | **A person**, in QuickBooks |
| Bank reconciliation | No new amounts: matches payments to the bank statement | **A person**, in QuickBooks |

**What a posted bill records**, for example the 360.18 USD invoice from Tidewell Plumbing:

| Account | Effect | Meaning |
|---|---|---|
| Expense (`Uncategorized Expense`) | **+360.18** | What the business spent |
| Accounts Payable | **+360.18** | What the business now owes the vendor |
| Bank | **no change** | Nothing is paid until a person pays the bill |

The agent follows the usual accounting flow rather than changing it: it automates receiving, checking and entering invoices, while approving and paying stay with people. If a wrong bill ever got through, a person can still correct or delete it in QuickBooks before paying; the agent itself never edits, pays or deletes anything there.

*Simplification:* every line, tax included, goes to one expense account. A bookkeeper would normally use separate expense categories and record VAT or sales tax with tax codes. See [Limitations and roadmap](#limitations-and-roadmap).

### Project status

This is a working portfolio project, and every stage has been run against the real services, using fake invoices:
- one was emailed to a real Gmail account, fetched by the agent and read by Claude;
- another was approved and posted as a bill in a QuickBooks **sandbox**, a practice company with fake data. Using it on a real company's books would require Intuit to approve the app for production QuickBooks access.

> All invoices, vendors and amounts shown in this repository are **fake** samples made for testing.
>
> **New here?** Read [How Invoice Agent works](docs/HOW-IT-WORKS.md): a plain-language guide to the whole system, with flowcharts, a step-by-step example and a glossary.

---

## Contents

- [What it's for](#what-its-for) · [Who it's for](#who-its-for) · [Why a person still approves](#why-a-person-still-approves-every-invoice) · [What reaches the books](#what-reaches-the-accounting-books) · [Project status](#project-status)
- [How it works](#how-it-works) (full guide: [docs/HOW-IT-WORKS.md](docs/HOW-IT-WORKS.md))
- [Features](#features)
- [Safety by design](#safety-by-design)
- [Screenshots](#screenshots)
- [Tech stack](#tech-stack)
- [Project structure](#project-structure)
- [Getting started](#getting-started)
- [Daily use](#daily-use) (including [when it runs](#when-does-it-run))
- [Testing](#testing)
- [Under the hood](#under-the-hood)
- [Limitations and roadmap](#limitations-and-roadmap)
- [License](#license)

---

## How it works

```mermaid
flowchart LR
    A["Gmail label<br/>'Invoices'"] -->|gmail-fetch| B["data/inbox<br/>PDFs and images"]
    B -->|run| C["Claude<br/>structured extraction"]
    C --> D["Checks<br/>math · duplicates · vendor · bank details"]
    D --> E[("SQLite database<br/>+ audit log")]
    E -->|review| F["Review screen<br/>a person approves or rejects"]
    F -->|post| G["QuickBooks sandbox<br/>unpaid bill"]
```

| Step | Command | What happens | Cost |
|---|---|---|---|
| 1. Collect | `gmail-fetch` | Downloads PDF and image attachments from emails under one Gmail label | Free |
| 2. Extract | `run` | Claude reads each new file and returns structured data | ~5–10 US cents per invoice |
| 3. Check | (part of `run`) | Rules flag anything that needs a human's attention | Free |
| 4. Review | `review` | A local web page to approve or reject each invoice | Free |
| 5. Post | `post` | Approved invoices become unpaid bills in QuickBooks | Free |

You can also skip Gmail and drop files into `data/inbox` by hand.

**The full system flowchart**, including what happens when something goes wrong, is in the [plain-language guide](docs/HOW-IT-WORKS.md#2-the-system-at-a-glance) ([image](docs/flowchart.png)).

---

## Features

**Extraction with Claude**
- Reads PDFs and images (PNG, JPEG, GIF, WebP) with Claude's vision and **structured outputs**, so every reply matches a fixed schema.
- Every field records **which page it came from**, and dates keep the text **exactly as printed** next to the parsed value.
- Money is handled as exact decimals end to end: Claude returns amounts as text, and they are parsed into `Decimal`, never `float`.
- Claude is told to return `null` instead of guessing, and to report any text in the document that tries to give it instructions (prompt injection), which becomes a `suspicious_content` flag.

**Checks** (an invoice is *flagged*, never silently fixed)

| Flag | Raised when |
|---|---|
| `math_mismatch`, `subtotal_mismatch` | Line items, tax, discount and shipping don't add up to the printed total |
| `duplicate_file`, `duplicate_invoice_number`, `possible_duplicate` | The same file, or the same vendor and invoice number, was seen before, in any earlier run |
| `unknown_vendor` | No invoice from this vendor has ever been **approved by a person** |
| `unusual_amount` | The total is more than 3× the vendor's average |
| `bank_details_changed` | Bank details differ from the vendor's last approved invoice, a common invoice-fraud pattern |
| `missing_field`, `missing_total`, `no_line_items`, ... | Something essential isn't on the document |
| `ambiguous_date`, `unreadable_amount`, ... | A value couldn't be read with certainty, e.g. `03/04/2026` |
| `past_due` | The due date has already passed |
| `suspicious_content` | The document contains text that tries to instruct the AI |

**Review screen**
- A local web page showing the original document next to the extracted data, its flags and its full history.
- Approving a flagged invoice requires ticking *"I have checked every flag against the original document"*. Rejecting requires a reason.

**Gmail collection**
- Read-only access to **one label** only. The agent cannot send, delete, archive or label email.
- Downloads only PDFs and images whose **content really matches their file type**, skips logos inside emails and files over 20 MB, and never downloads the same email or file twice.

**QuickBooks posting**
- Creates **unpaid bills** in a QuickBooks Online **sandbox** company.
- Refuses, with a clear reason, rather than adjusting anything: an unknown vendor, a currency mismatch, totals that don't add up, or more decimal places than the currency allows.
- Safe to retry: each invoice has a stable request ID, and existing bills are detected, so the same invoice is never posted twice.

---

## Safety by design

These rules are enforced in code and covered by tests, not just written down:

- **A person approves every invoice.** Only a named person can set an invoice to `approved` or `rejected`, and no code path skips that step.
- **Status only moves forward:** `new → extracted → flagged | ready → approved → posted`, or `→ rejected` (final). The database layer refuses any other transition.
- **Append-only audit log.** Every status change records who, what and when. Database triggers refuse any edit or delete of the log.
- **Bank details are never stored in full.** Only a masked form (`****6789`) and a SHA-256 fingerprint for comparison are kept.
- **Sandbox only.** The QuickBooks client has no production address at all, and refuses to run unless `ACCOUNTING_ENV=sandbox`.
- **Minimal power.** The QuickBooks client can only read and create bills; it has no way to pay, edit, void or delete. The Gmail client can only make read requests.
- **Secrets stay in `.env`.** Keys and tokens are never logged, printed or committed, and the agent can update only its own sign-in tokens in that file.
- **Invoice text is data, never instructions.** Anything an invoice says to the AI is treated as a red flag.
- **Review screen hardening.** It listens on `127.0.0.1` only and checks the `Host` header. It uses CSRF tokens, escapes all invoice text, and sends a strict Content-Security-Policy with no scripts.

---

## Screenshots

**All invoices, with their status and flags**

![List of invoices with status and flags](docs/screenshots/01-review-list.png)

**A flagged invoice: the totals don't add up**

Claude copied the printed total (£271.60) exactly, and the math check caught that the lines only add up to £261.60.

<img src="docs/screenshots/02-flagged-math-mismatch.png" alt="Invoice flagged for a math mismatch" width="600">

**After approval: posted to QuickBooks as an unpaid bill**

<img src="docs/screenshots/04-posted-to-quickbooks.png" alt="Invoice posted to the QuickBooks sandbox" width="600">

<!--
Optional screenshots you can add to docs/screenshots/ and show here:
  05-quickbooks-bill.png  - the bill in your QuickBooks sandbox (Expenses → Bills)
  06-gmail-label.png      - the Gmail "Invoices" label with a test email (hide your address)
Example:
![The bill in QuickBooks](docs/screenshots/05-quickbooks-bill.png)
-->

---

## Tech stack

| Area | Technology |
|---|---|
| Language | Python 3.12 |
| AI | Claude API (`claude-opus-5-5`) through the official `anthropic` SDK, with structured outputs and server-side refusal fallback |
| Data models | Pydantic v2, `Decimal` for all money |
| Storage | SQLite, with schema migrations and trigger-protected audit log |
| Review screen | Flask, Jinja2 templates, no JavaScript |
| Integrations | Gmail API and QuickBooks Online API over `httpx`, OAuth 2.0 (Gmail with PKCE) |
| Quality | pytest (234 offline tests + 4 live), Ruff for linting and formatting |

---

## Project structure

```
src/invoice_agent/
├── cli.py              Command line: run, list, review (+ Gmail and QuickBooks commands)
├── collect.py          Read the inbox folder; save attachments from Gmail
├── extract.py          Send a PDF/image to Claude and get structured data back
├── parsing.py          Exact parsing of amounts, currencies, dates and bank details
├── checks.py           Math, duplicate, vendor, amount, bank and data-gap checks
├── models.py           Pydantic models for invoices, flags and statuses
├── db.py               SQLite database, status rules and audit log
├── review.py           Flask review screen (+ templates/)
├── gmail.py            Gmail client: OAuth sign-in and read-only calls
├── gmail_commands.py   gmail-connect, gmail-fetch
├── quickbooks.py       QuickBooks client: OAuth sign-in, queries, create bill
├── post.py             Turn approved invoices into QuickBooks bills, or refuse
├── qbo_commands.py     qbo-connect, post
├── envfile.py          Safely update sign-in tokens in .env
└── config.py           Settings from environment variables
tests/
├── fixtures/invoices/  Fake sample invoices (PDF and PNG)
├── fixtures/expected/  The correct data for each sample
├── fixtures/recorded/  Recorded Claude replies, so tests run offline
└── test_*.py           Offline tests, plus test_live.py for the real API
docs/
├── HOW-IT-WORKS.md     Plain-language guide with flowcharts
├── flowchart.png       System flowchart as an image
└── screenshots/        Review screen screenshots
CLAUDE-invoice-agent.md Project rules the agent was built to follow
```

---

## Getting started

### Prerequisites

- Python 3.12 or newer
- A Claude API key from the [Claude Console](https://console.anthropic.com)
- Optional, for posting: a free [Intuit developer account](https://developer.intuit.com) (QuickBooks sandbox)
- Optional, for email collection: a Google account and a [Google Cloud](https://console.cloud.google.com) project

### 1. Install

```bash
git clone https://github.com/johndavecabutaje60-hue/Invoice-agent.git
cd Invoice-agent
python -m venv .venv
```

Activate the environment:

```bash
# Windows (PowerShell)
.\.venv\Scripts\Activate.ps1
# macOS / Linux
source .venv/bin/activate
```

On Windows, if PowerShell blocks the activation script, skip it and run every command with `.\.venv\Scripts\python.exe` instead of `python`.

Then install the package with its development tools:

```bash
pip install -e ".[dev]"
```

### 2. Configure

Copy the example settings file and fill it in. `.env` is in `.gitignore` and is never committed.

```bash
cp .env.example .env        # Windows: copy .env.example .env
```

| Setting | What it is |
|---|---|
| `ANTHROPIC_API_KEY` | Your Claude API key. Leave blank if it's already set as an environment variable, or if you signed in with `ant auth login` |
| `INVOICE_AGENT_MODEL` | Claude model for extraction (default `claude-opus-5-5`) |
| `INVOICE_AGENT_EFFORT` | Thinking effort: `low` to `max` (default `high`) |
| `ACCOUNTING_ENV` | Must be `sandbox` |
| `QBO_*` | QuickBooks app keys and expense account (see step 3) |
| `GMAIL_*` | Gmail app keys and label (see step 4) |

At this point you can already process invoices from a folder:

```bash
python -m invoice_agent run --input data/inbox --dry-run
```

### 3. Connect QuickBooks (optional)

1. At [developer.intuit.com](https://developer.intuit.com), sign in and finish the workspace setup. This also creates a **sandbox company** with practice data.
2. Go to **My Hub → App dashboard** and click the **+** card to create an app. Choose the **Accounting** permission.
3. Open the app's **Keys and credentials → Development** tab and copy the **Client ID** and **Client Secret** into `QBO_CLIENT_ID` and `QBO_CLIENT_SECRET`.
4. On the app's **Settings** page, under **Redirect URIs** (Development), make sure Intuit's playground address is listed:
   `https://developer.intuit.com/v2/OAuth2Playground/RedirectUrl`
5. Set `QBO_EXPENSE_ACCOUNT` to the exact name of an expense account in your sandbox company, e.g. `Uncategorized Expense`.
6. Sign in, in two steps:
   ```bash
   python -m invoice_agent qbo-connect --start
   # pick your SANDBOX company, click Connect, copy the whole address you land on
   python -m invoice_agent qbo-connect --finish "<the address you copied>"
   ```
   The company ID and refresh token are saved to `.env` automatically.

If Intuit accepts `http://localhost:8766/callback` as a redirect URI for your app, plain `qbo-connect` signs you in in one step.

The agent never creates vendors. Before posting, add each vendor in QuickBooks (**Expenses → Vendors → New vendor**) with the same name as on the invoice.

### 4. Connect Gmail (optional)

1. In [Google Cloud](https://console.cloud.google.com), create a project (e.g. *Invoice Agent*).
2. Enable the **Gmail API** (APIs & Services → Library → Gmail API → Enable).
3. Open **Google Auth Platform** (OAuth consent screen) → **Get started**:
   - App name *Invoice Agent*, audience **External**.
   - Under **Audience → Test users**, add the Gmail address you'll sign in with.
4. Under **Clients → Create client**, choose **Desktop app**. Copy the Client ID and secret into `GMAIL_CLIENT_ID` and `GMAIL_CLIENT_SECRET`.
5. In Gmail, create a label named **Invoices** (or set `GMAIL_LABEL` to the label you use), and put invoice emails under it. A Gmail filter can do this automatically.
6. Sign in:
   ```bash
   python -m invoice_agent gmail-connect
   ```
   Choose your account. On "Google hasn't verified this app", click **Continue** (it's your own app), then allow read access. The refresh token is saved to `.env`.

While the Google app is in *Testing* mode, Google may end the sign-in after 7 days. If so, run `gmail-connect` again.

---

## Daily use

```bash
python -m invoice_agent gmail-fetch                          # 1. collect new invoices (free)
python -m invoice_agent run --input data/inbox --dry-run     # 2. read and check them (paid API calls)
python -m invoice_agent review --docs data/inbox             # 3. approve or reject in the browser
python -m invoice_agent post                                 # 4. post approved invoices to QuickBooks
python -m invoice_agent list --status flagged                # see what's in the database
```

`run` always needs `--dry-run`, because posting only ever happens through `post`, after approval. Files that were already processed are skipped, so running it again costs nothing.

Example output, from real runs with the fake samples:

```text
$ python -m invoice_agent gmail-fetch
Checked Gmail label 'Invoices': 1 new email(s).
  Saved: gmail-1a28af724a0244b8-1-maplecrest_office_supply_mos-2291.pdf

Next: python -m invoice_agent run --input data/inbox --dry-run
```

```text
$ python -m invoice_agent run --input data/inbox --dry-run
INFO invoice_agent: brightpine_supply_inv-1042.pdf: already processed as invoice #1
INFO invoice_agent.extract: Extracted gmail-1a28af...mos-2291.pdf (sha256 5cc6f50a2976…) with claude-opus-5-5
INFO invoice_agent: gmail-1a28af...mos-2291.pdf: flagged ['unknown_vendor']
Processed 5 file(s): 0 ready, 1 flagged, 0 failed, 4 already processed. Results: data\output\results.csv
```

```text
$ python -m invoice_agent post
These approved invoices will be created as UNPAID bills in the QuickBooks sandbox:
  #4  Tidewell Plumbing Services  TPS-5531  360.18 USD
Type yes to continue: yes
  #4 posted as unpaid bill 145
Done: 1 posted, 0 not posted.
```

Results are also written to `data/output/results.csv`, with formula injection neutralised so the file is safe to open in Excel.

### When does it run?

**Only when you start it.** There is no background service and no schedule. Each command runs once when you type it, then stops:

| Command | Runs when | Then |
|---|---|---|
| `gmail-fetch` | You type it | Checks Gmail once, saves new invoices, stops |
| `run` | You type it | Reads and checks the new files, stops |
| `review` | You type it | Keeps the review page open until you press **Ctrl+C** |
| `post` | You type it | Lists what it will post, waits for `yes`, posts, stops |

If an invoice email arrives and nothing is run, it simply waits in Gmail: nothing is collected, read or charged. This is deliberate:
- **Cost control:** reading invoices with Claude costs money, so you decide when that happens.
- **Safety:** approving and posting always need a person, so they can't be automated anyway.

### Running it automatically (possible, not built yet)

Collecting and reading invoices could run by themselves, because they cost little and never change the accounting. The planned design is a **watcher**:

1. A small background program checks the Gmail **Invoices** label every few minutes.
2. When a new invoice email arrives, it saves the attachment and has Claude read and check it straight away.
3. When you open the review screen, the invoice is already waiting, with any flags.
4. **Approving and posting stay manual.** That part never becomes automatic.

What it would need:
- **A daily spending limit**, e.g. at most 20 invoices read per day, so a flood of emails can't cause a surprise bill. Once the limit is reached, new invoices wait for the next day.
- **The computer to be on.** It would start with Windows (via Task Scheduler) and run while you're logged in. Emails that arrive while it's off are picked up when it starts again. A cloud server could run it around the clock instead, at a small monthly cost.
- **Acceptance of a few minutes' delay.** Instant alerts are possible through Gmail push notifications (Google Cloud Pub/Sub), but they need much more setup for a gain of only a few minutes.

---

## Testing

```bash
pytest                    # 234 offline tests: no network, no cost
ruff check . && ruff format --check .
pytest -m live            # 4 tests against the real Claude API (costs a few cents)
```

- **Offline by default.** Claude replies are recorded in `tests/fixtures/recorded/`. QuickBooks and Gmail are simulated with `httpx.MockTransport`, so the suite runs in about 10 seconds with no keys.
- **Fake fixtures.** Four made-up invoices, generated by `tests/fixtures/make_fixtures.py`: a clean US invoice, a UK invoice whose total is £10 too high, a euro invoice as a PNG with a discount and shipping, and an invoice with bank details. Each has its correct data in `tests/fixtures/expected/`.
- **Live tests** send the four samples to the real API and compare every field with the expected data. All four pass.
- **Bugs become tests.** Every bug found gets a test that reproduces it before it is fixed.

---

## Under the hood

**Extraction.** `extract.py` sends the document as a base64 PDF or image block, with a system prompt and a Pydantic schema (`InvoiceExtraction`), using `client.beta.messages.parse`. Every value comes back as text plus its page number. `parsing.py` then turns it into exact types: `Decimal` amounts, ISO currency codes, and dates, where an ambiguous `03/04/2026` is flagged rather than guessed. A refusal or a reply cut off by the token limit is treated as a failure for that file, never as an empty invoice.

**Database.** `db.py` uses SQLite with versioned migrations (`PRAGMA user_version`). The audit log is protected by triggers, a whitelist limits which columns may be updated, and a unique accounting bill ID guarantees one bill per invoice.

**Duplicate and fraud history.** The checks compare each invoice with everything stored before, not just the current run. A vendor counts as "known", and its bank details as trusted, only once a person has approved one of its invoices. That way a fake vendor's second invoice can't vouch for its first.

**Posting.** `post.py` loads the expense account, home currency and vendor list from QuickBooks, then builds a bill whose lines must add up exactly to the printed total. It sends the bill with a stable `requestid`, so a retried request can't create a second bill. Amounts are serialised as exact JSON numbers straight from `Decimal`.

**Sign-in.**
- QuickBooks uses OAuth 2.0. Because Intuit refuses localhost redirects for some apps, there is a two-step flow: open the sign-in page, then paste the address you land on. It is protected by a one-time, 10-minute `state` value.
- Gmail uses OAuth 2.0 with PKCE and a temporary loopback listener on `127.0.0.1`. After sign-in, the agent checks that Google granted read-only access and nothing more.

---

## Limitations and roadmap

- **Sandbox only.** Connecting a real QuickBooks company needs Intuit's production approval, plus a deliberate switch by the user.
- **One expense account** for all bill lines, tax included; per-vendor expense accounts and proper tax codes are possible next steps.
- **No automatic running yet.** Everything runs when you start it. A background watcher that reads new invoices as they arrive, with a daily spending limit, is designed but not built: see [Running it automatically](#running-it-automatically-possible-not-built-yet).
- **Single user.** The review screen runs locally for one reviewer; there is no login system.
- Xero support and Gmail "processed" labels are possible extensions.

---

## How this was built

This project was built with [Claude Code](https://claude.com/claude-code), following the rules in [`CLAUDE-invoice-agent.md`](CLAUDE-invoice-agent.md): money rules, a test-first fix loop, and a "lessons learned" log that grew as the project did.

---

## License

Released under the [MIT License](LICENSE). You may use, copy, change and share this code, including commercially, as long as the copyright notice is kept.

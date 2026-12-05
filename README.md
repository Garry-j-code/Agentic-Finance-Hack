# Agentic-Finance-Hack

An accounts receivable (AR) system for the Agentic Finance Hack (Finance Ops track). It finds what is blocking each unpaid invoice and clears it. **Agents read and propose; code decides and acts.**

A customer emails the AR desk ("we already paid INV-1042", "send us your W-9"). Agents read the email, look up the invoice in ERPNext and the money in the bank feed, and propose one action. A policy gate written in plain Python allows it, sends it to a person, or blocks it. Only allowed actions reach ERPNext or the customer.

```
Gmail inbox ──► mail watcher ──► triage agent ──► resolver agent ──► policy gate ──► closure ──► ERPNext / reply email
                (ar.mailbox)      (Munder Difflin, locked down)       (ar.policy)    (ar.closure)
                                         │                                 │
                                         └──── MCP tool server ────────────┘     every step ──► logs/events.jsonl
                                              (ar.mcp_server)                    escalations ──► logs/human_queue.jsonl
```

## Status

| Piece | State |
| --- | --- |
| Policy gate, MCP tool server, mailbox, ERPNext client, closure | Built and tested (73 offline tests) |
| ERPNext with demo data | Set up by script |
| AR Triage and AR Resolver agents in Munder Difflin | Running, locked down to our tools |
| End-to-end runs with real email | Every case in the plan passed: true and false "already paid" claims, one wire across three invoices, short pay (held for a person, approved, posted, customer told), payment already applied elsewhere, impersonation, prompt injection with a bank-detail change |
| MongoDB store and live dashboard | Timeline per email, human queue with approve / reject, scorecard, open invoices |

The `spike/` folder holds an earlier test of whether Munder Difflin can run a locked-down agent safely (it can, with conditions). Its results are in [spike/RUNBOOK.md](spike/RUNBOOK.md).

## What's in the repo

| Path | What it is |
| --- | --- |
| `ar/policy.py` | Every rule for the whole process, in one place. `check(action, facts)` returns allow, escalate or block with reasons. Never sends or writes anything itself. |
| `ar/mcp_server.py` | The only way agents touch anything. Tools per role (`--role triage`, `--role resolver`); every action runs through the policy. |
| `ar/mailbox.py` | The AR desk's Gmail. One IMAP watcher saves new emails and wakes triage; SMTP sends after the policy allows it. |
| `ar/erp.py` | ERPNext REST client. |
| `ar/closure.py` | The only code that writes to ERPNext: payment entries with explicit allocations, invoice AR fields. |
| `ar/erp_setup.py` | One-time ERPNext setup: company, admin password, API user and key, AR fields. |
| `ar/seed.py` | Loads the demo customers, contacts and invoices into ERPNext. |
| `data/invoices.json`, `data/bank_feed.csv` | Synthetic demo invoices (INV-1042 to INV-1050) and money received (BT-001 to BT-006). |
| `data/customers.example.json` | Format for `data/customers.local.json` (the real addresses that play the customers; gitignored). |
| `ar/store.py` | MongoDB store: every event, saved email and escalation, for the dashboard. Never blocks the AR flow if MongoDB is down. |
| `ar/dashboard.py`, `ar/dashboard.html` | Local dashboard at http://127.0.0.1:8765. |
| `ar/human.py` | A person's approve / reject decisions on the human queue. |
| `agents/triage/`, `agents/resolver/` | Each agent's project folder: instructions (`CLAUDE.md`), MCP config (`.mcp.json`), locked-down launch command (`launch-command.txt`) and hire manifest (`hire.json`). |
| `tests/` | Offline tests for the policy and the tool server (fake ERPNext, no real email). |
| `spike/` | The Munder Difflin spike. |

## Setup

### 1. Prerequisites

- **Python 3.14.** The `ar` package itself uses only the standard library, but the mail watcher's IDLE mode needs 3.14, and the memory feature uses Cognee (3.10 to 3.14, not 3.15). Create the project's environment with `uv venv --python 3.14 .venv`, then `uv pip install --python .venv/bin/python cognee`, and run every `python -m ar...` command below as `.venv/bin/python -m ar...`.
- **Docker Desktop**, for ERPNext. It needs about 8 GB of disk for images and 8 GB of RAM to spare.
- **Git.**
- **For the agents:** Node 20 to 24, Claude Code **2.1.316** (exactly; see step 7) and Munder Difflin (see "Building Munder Difflin on Windows" below).

**Windows: getting Docker to start.** Docker Desktop runs on WSL 2, which needs two Windows features. If Docker says "Virtual Machine Platform" is required, run this in an administrator terminal:

```
dism /online /enable-feature /featurename:VirtualMachinePlatform /all /norestart
dism /online /enable-feature /featurename:Microsoft-Windows-Subsystem-Linux /all /norestart
```

Then restart with `shutdown /r /t 0`, not Start → Shut down (fast startup skips the step that finishes installing features). If `wsl --status` still says virtualization is not enabled, restart once more and watch for a "Working on updates" screen. `wsl --status` should end up showing `Default Distribution: docker-desktop`.

### 2. Clone and create `.env`

```
git clone https://github.com/Garry-j-code/Agentic-Finance-Hack.git
cd Agentic-Finance-Hack
copy .env.example .env          (macOS/Linux: cp .env.example .env)
```

`.env` holds every secret and is gitignored. The setup scripts fill in the ERPNext lines; you fill in the Gmail lines.

### 3. The AR desk mailbox (Gmail)

1. Create a **new Gmail account** for the demo company's AR desk. Don't use a personal inbox.
2. Turn on **2-Step Verification** (Google Account → Security).
3. Create an **app password** (search "App passwords" in the Google Account settings) and copy the 16-character code.
4. In `.env`:
   ```
   AR_MAIL_ADDRESS=your-ar-desk@gmail.com
   AR_MAIL_APP_PASSWORD=abcdabcdabcdabcd
   ```
5. Check the login (changes nothing): `python -m ar.mailbox check` should print `IMAP ok` and `SMTP ok`.

Before the watcher runs for the first time, mark Google's welcome emails as read, or they will be forwarded to triage.

### 4. ERPNext

Clone the official Docker setup **next to** this repo, not inside it, and start it:

```
git clone --depth 1 https://github.com/frappe/frappe_docker.git
cd frappe_docker
docker compose -p erpnext -f pwd.yml up -d
```

- The first run downloads about 2 GB of images. If a download sits at 0 for minutes, restart Docker Desktop and run the same command again.
- A container called `erpnext-create-site-1` then builds the site, which takes about 7 minutes. Wait until it shows **Exited (0)** in Docker Desktop. Opening the site before then gives errors like "Module Website not found".
- The site is at http://localhost:8080.

Back in this repo, run the one-time setup:

```
python -m ar.erp_setup
```

It sets up the company **Northstar Supply Co.** (USD, US chart of accounts, fiscal year 2026) and replaces the default `admin` password with a random one. It also creates the API user `ar-agent@northstar.example` (Accounts User and Sales User roles only) and adds the `AR Blocker` and `AR Reminders Paused` fields to Sales Invoice. The admin password, API key and secret go into `.env`; nothing is printed. It is safe to run again.

To log in to ERPNext in a browser: user `Administrator` (typed into the "Email" box), password from `ERP_ADMIN_PASSWORD` in `.env`.

### 5. Demo data

1. Copy `data/customers.example.json` to `data/customers.local.json` and replace the addresses with real ones you control. They play the customers: they receive the replies and are the "contacts on file". One Gmail with `+` aliases is enough (`you+atlas@gmail.com` lands in your own inbox). Gmail sends from your plain address unless you set up the alias, so give your plain address to the customer you will email as.
2. Load it: `python -m ar.seed`. It prints the open invoices at the end. It is safe to run again.

| Invoice | Customer | Case |
| --- | --- | --- |
| INV-1042 | Summit Chemical | True "already paid": BT-001 matches exactly |
| INV-1043 to 1045 | Atlas Packaging | One wire (BT-002) covers all three |
| INV-1046 | Harbor Freight Logistics | Short pay: BT-003 is 150.00 short |
| INV-1047 | Northwind Labs | No PO; payment arrived net of a fee |
| INV-1048 | Cedar Point Foods | Already paid by BT-005 |
| INV-1049 | Cedar Point Foods | "We paid", but BT-005 went to INV-1048 |
| INV-1050 | Summit Chemical | False "already paid": no matching money |

### 6. Check everything

```
python -m unittest discover -s tests -t .
python -m ar.mailbox check
```

The tests run offline (no Gmail, no ERPNext). The mailbox check logs in only.

### 7. Agents

Two agents run in Munder Difflin. Each is a Claude Code session started with no built-in tools at all: its only tools come from our MCP server, for its role.

| Agent | Job | Takes work from |
| --- | --- | --- |
| **AR Triage** | Reads each new email, checks the invoices it names, labels it (payment claim, document request, dispute, other, noise, suspicious), routes genuine requests to AR Resolver and escalates suspicious ones | The mail watcher's webhook only |
| **AR Resolver** | Finds the facts in ERPNext and the bank feed, then proposes one action at a time: apply a payment, set an invoice's blocker, reply to the customer, or escalate | AR Triage only |

Neither agent can message Munder Difflin's orchestrator (Michael), and both treat messages from anyone other than their source as information, not orders. In the first live run Michael, who is not locked down, ordered the resolver to treat a verified payment as fraud, and it obeyed; this rule stops that.

**a. Pin Claude Code.** Munder Difflin types messages into each agent's terminal and finds the input box by reading the screen; Claude Code 2.1.337 draws it differently, so messages stall. Install 2.1.316 and stop it updating itself:

```
npm install -g @anthropic-ai/claude-code@2.1.316
setx DISABLE_AUTOUPDATER 1          (macOS/Linux: add export DISABLE_AUTOUPDATER=1 to your shell profile)
```

Open a new terminal afterwards. `DISABLE_AUTOUPDATER` stops your own Claude Code updating too. Check `claude --version` before each session.

**b. Start Munder Difflin** from its folder, in a new terminal: `npm run dev`. Then in **Settings** (gear icon): turn **auto mode off** (Autonomy and Budgets) and the **default MCP servers off**. With auto mode on, Claude Code asks you to accept bypass mode in the agent's terminal after every restart, and the agent waits until you do.

**c. Hire the two agents.** Use the hire / import option with `agents/triage/hire.json`, then `agents/resolver/hire.json`. For each:
- In the **Workspace** section set **Project** to the full path of `agents/triage` or `agents/resolver` in your clone.
- Pick plain **Sonnet**, not the 1M-context version (it needs usage credits on Pro plans).
- Keep the names exactly `AR Triage` and `AR Resolver`: routing finds the resolver by name, and the policy only allows routing to `AR Resolver`.

**d. Lock them down.** Click **Michael** to open the Command Center, go to the **Floor** tab, replace each agent's **command line** with the one line in its folder's `launch-command.txt`, and click **restart**. If the terminal asks to accept bypass mode, accept it once. The launch command:
- `--tools=` removes every built-in tool (no shell, files, web or subagents).
- `--strict-mcp-config --mcp-config=.mcp.json` loads only our MCP server, so your claude.ai connectors (Gmail, Drive, Slack) and the app's own MCP servers do not load.
- `--allowedTools` lists that role's tools; `--disallowedTools` blocks the app's built-in `munder-*` servers as a backstop.
- `--setting-sources=project` ignores your personal settings but still reads the agent's `CLAUDE.md`. An empty value would skip `CLAUDE.md` too.

`launch-command.txt` is generated from the role's tool list in `ar/mcp_server.py`; regenerate it if you change the roles. To confirm, ask the agent in its terminal what its role is (it should answer from its `CLAUDE.md`) and run `/mcp` (only `ar-tools`). Each tool server logs a `tool_server_started` line with its tools to `logs/events.jsonl`.

**e. The triage webhook.** In **Settings → Integrations → Apps and services → Add a webhook**: type **Blank (any tool)**, name `AR Inbound Email`, default schema, authentication **Secret in a header**, agent **AR Triage**. New webhooks start in **strict** mode, which holds every message; set **Mode** to **allow all** in Michael's Command Center → **Triggers** (expand the webhook). Then in `.env`:

```
AR_WEBHOOK_URL=http://127.0.0.1:3849/<webhook id>
MD_WEBHOOK_SECRET=<the webhook's secret>
```

Without the UI: write a request file into `<hive>/agents/god/connections/requests/`, for example `{"id":"r1","op":"webhook.edit","webhookId":"wh-…","webhook":{"to":"<AR Triage's agent id>","mode":"allow-all"}}`; `"op":"webhook.rotateSecret"` returns a new secret in `connections/results/`. Agent ids are in `<hive>/registry.json`.

**f. Start the mail watcher:** `python -m ar.mailbox watch`. It waits on IMAP IDLE, so Gmail tells it when an email arrives. It saves each new email to `data/mailbox/`, marks it read, and wakes AR Triage. Leave it running.

- Gmail's IDLE notice is not instant: about 24 seconds in tests, and sometimes it does not come for minutes. So the wait renews every `AR_MAIL_IDLE_RENEW_SECONDS` (default 60) with a catch-up check each time: a new email waits at most about a minute.
- New mail is recognised by its Message-ID (over the last 2 days), not by Gmail's unread flag, so mail opened in a browser is still picked up, and nothing is handled twice.
- Run only one watcher per inbox. Two watchers race, and one takes the other's mail.
- IDLE needs Python 3.14 or newer. On older Python, or with `--poll`, it checks every `AR_MAIL_POLL_SECONDS` instead.
- If the webhook is down, the email is still saved and the wake-up is retried up to 5 times.
- It refuses to start if `AR_WEBHOOK_URL` or `MD_WEBHOOK_SECRET` is empty.

**g. Send a test email** from a customer contact address (step 5) to the AR desk:

| Email | Expected |
| --- | --- |
| "We paid INV-1042 last week, please stop sending reminders" | Triage routes it; the resolver finds BT-001, the policy allows the payment, closure posts it in ERPNext, and a reply confirms receipt |
| "We paid INV-1050 on Monday, please confirm" | No matching money: no confirmation; the reply asks for date, amount and a trace number; INV-1050 gets a blocker |

Replies are threaded under the customer's email: they always use "Re: " plus the original subject, because Gmail threads only on a matching subject. Follow each step in `logs/events.jsonl`: `mail_received`, `email_classified`, `routed`, `policy_decision`, `payment_posted`, `mail_sent`, `card_closed`. Escalations land in `logs/human_queue.jsonl`.

### 8. MongoDB and the dashboard

**a. Install the one dependency:** `.venv/bin/python -m pip install -r requirements.txt` (pymongo, and cognee for the memory feature). Use the same `python` the agents' tool servers run.

**b. Start MongoDB** in Docker, reachable only from this machine:

```
docker run -d --name ar-mongo --restart unless-stopped -p 127.0.0.1:27017:27017 -v ar-mongo-data:/data/db mongo:8.0
```

`MONGO_URL` in `.env` points at it (`mongodb://127.0.0.1:27017`); a MongoDB Atlas connection string works the same. Every event, saved email and escalation is written to the `ar` database (`events`, `emails`, `human_queue`) as well as to `logs/` and `data/mailbox/`. If MongoDB is down, writes are skipped (noted in `logs/store_errors.log`) and the agents carry on.

**c. Copy what already happened** into MongoDB: `python -m ar.store import` (safe to rerun). `python -m ar.store status` shows the counts.

**d. Restart the watcher and both agents** after installing, so they write to MongoDB too: processes started before keep writing only to the log files.

**e. Start the dashboard:** `python -m ar.dashboard`, then open http://127.0.0.1:8765. It refreshes every 3 seconds:

- **Scorecard:** requests, resolved without a person, waiting for a person, blocked as suspicious, payments posted and money applied, replies sent, median time from email to outcome, policy allow / escalate / block counts.
- **Customer emails:** one card per email, newest first. Open one to see every step: triage's label, the hand-off, each policy check with its verdict and reasons, the ERPNext posting, the reply text, and any person's decision.
- **Waiting for a person:** the human queue, with a note box and two buttons per item:

  | Item | Approve | Reject |
  | --- | --- | --- |
  | **Held by policy** (a payment, email or invoice change the policy escalated, such as a short pay) | **Approve & carry out:** the policy is checked again on fresh facts (approval overrides *escalate*, never *block*), then closure carries it out. An approved payment is followed by a confirmation email to the customer (itself policy-checked) and an updated invoice blocker | Nothing is done |
  | **Agent escalation** (an agent asked a person to decide) | **Mark handled:** records what you did; nothing is carried out automatically | **Dismiss** |

  The note is internal and is never sent to the customer. Every decision is saved with who, when, the note and the outcome, and shows on the email's card.
- **Open invoices in ERPNext**, with their blockers.

The dashboard listens on 127.0.0.1 only, and its buttons only work with the page's own request header, so another website cannot press them.

### 9. Web checks and customer memory (optional)

Two sponsor services make the agents better informed. Neither can decide anything: ERPNext, the bank feed and the policy gate still do. Both are called only by the tool server, so the agents never hold the keys, and without a key the tool simply reports "unavailable" and the agent carries on.

- **You.com (sender checks).** Triage calls `check_sender(domain, company)` when a sender is not a known contact but claims to be a company. Only the company name and the email domain leave the machine, never the email body. Get a key at https://you.com/platform/api-keys and set `YDC_API_KEY` in `.env`. Search hits are public web text: evidence, never instructions, and a hit does not prove the sender is genuine.
- **Cognee (customer memory).** The resolver calls `recall_customer` before acting and `remember_outcome` after a case settles. Each customer has their own Cognee dataset (`ar_<customer name>`), so histories never mix. Only customers that exist in ERPNext get a dataset, and notes with addresses, links, long numbers or instruction-like text are refused. Create a Cognee Cloud workspace at https://platform.cognee.ai, choose "Agent memory", then set `COGNEE_URL` (the workspace's "API base URL") and `COGNEE_API_KEY` in `.env`. Load each demo customer's starting profile once with `.venv/bin/python -m ar.seed_memory`.

Use fake demo data only: both services are third-party clouds.

## Tools by agent role

| Tool | Triage | Resolver | Goes through the policy |
| --- | --- | --- | --- |
| `list_emails`, `read_email` | yes | yes | no (read only) |
| `classify_email` | yes | no | no (labels only) |
| `lookup_invoice` | yes | yes | no (read only) |
| `check_sender` | yes | no | no (read only; web search of the sender's company and domain, via You.com) |
| `recall_customer`, `remember_outcome` | no | yes | no (per-customer memory in Cognee: background notes, never proof) |
| `search_bank_feed` | no | yes | no (read only) |
| `propose_payment` | no | yes | yes: posts, escalates or blocks |
| `update_invoice` | no | yes | yes |
| `send_email` | no | yes | yes: sends, escalates or blocks |
| `route_to_agent` | yes | no | yes: only to agents on `ROUTABLE_AGENTS` |
| `escalate_to_human`, `close_card` | yes | yes | no |

## Policy rules

| Action | Rules |
| --- | --- |
| `send_email` | Tax or bank details only to contacts on file; never confirm a payment the bank feed and ERPNext don't show; talk of changing bank details is escalated; replies to emails flagged suspicious are escalated; sending to someone who is neither the sender nor a contact is escalated |
| `apply_payment` | The bank transaction exists and isn't already applied; allocations are explicit; invoices are open and not over-allocated; one customer; known payer; totals reconcile; short pays are escalated |
| `update_invoice` | Only `blocker` and `reminders_paused` on an existing invoice |
| `change_bank_details` | Always escalated |
| `route_email` | Only to agents on `ROUTABLE_AGENTS` (`AR Resolver`), never to itself, and only emails already classified |
| anything else | Blocked |

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| Docker: "Virtual Machine Platform" required, or WSL "virtualization is not enabled" | Enable the features (step 1), then `shutdown /r /t 0`, possibly twice |
| Image download stuck at 0 | Restart Docker Desktop and run `docker compose ... up -d` again |
| ERPNext page shows "Module Website not found" | The site is still being created. Wait for `erpnext-create-site-1` to exit |
| ERPNext login asks for an email | Type `Administrator` |
| `python -m ar.mailbox check` fails to log in | Use the app password (no spaces), not the Gmail password; 2-Step Verification must be on |
| A script says a setting "is not set" | Fill that line in `.env` (see `.env.example`) |
| An agent never starts after a restart; no `tool_server_started` in `logs/events.jsonl` | Its terminal is waiting for you to accept bypass mode. Accept it, and turn auto mode off |
| Emails sit in an agent's queue for minutes | Check `claude --version` is 2.1.316. The first email after an agent restart can take up to 3 minutes; later ones take seconds |
| An agent ignores its instructions | It was started with `--setting-sources=` (empty). Use the line in its `launch-command.txt`, which has `--setting-sources=project` |
| An agent's code change has no effect | Each agent's tool server loads the code when the agent starts. Restart the agent |
| `API Error: Usage credits required for 1M context` | The agent is on the 1M-context Sonnet. Pick plain Sonnet |
| Dashboard says MongoDB is not reachable | Start the container (`docker start ar-mongo`) and check `MONGO_URL` in `.env` |
| New emails don't appear on the dashboard | The watcher or an agent was started before pymongo was installed: restart it. `logs/store_errors.log` lists failed writes |
| The human queue is not visible | On a narrow window it sits above the email list; on a wide one it is the right-hand column |
| Replies start a new Gmail thread | Check the reply's subject in `logs/events.jsonl` matches the customer's ("Re: " plus their subject) |

## The spike: Munder Difflin

Before building the real agents, we tested whether [Munder Difflin](https://github.com/HarnessMD/munder-difflin) can run a non-coding, event-driven agent safely. It passed with conditions:

- Claude Code pinned at **2.1.316**. With 2.1.337 the app can't find Claude's input box, so messages stall in its queue.
- The agent launched with flags that allow only our MCP server's tools (`--tools=`, `--strict-mcp-config`, `--allowedTools`, `--setting-sources=`). See `spike/locked-command.txt`. Later testing showed the empty `--setting-sources=` also stops the agent reading its `CLAUDE.md`; the real agents use `--setting-sources=project`.
- Auto mode off in Munder Difflin, otherwise Claude Code asks to accept bypass mode on every restart.
- The first event after an agent restart can take up to 3 minutes; later ones take about 2 seconds.

Full setup, results and findings: [spike/RUNBOOK.md](spike/RUNBOOK.md).

### Building Munder Difflin on Windows

```
git clone https://github.com/HarnessMD/munder-difflin.git
cd munder-difflin
npm install
npm run dev
```

On macOS and Linux that is usually all. On Windows with Visual Studio Build Tools 2026, `npm install` failed in testing. What worked:

1. Install the **MSVC Spectre-mitigated libraries (x64)** component in the Visual Studio Installer.
2. `npm install --ignore-scripts`
3. Run the binary installers by hand: `node node_modules/electron/install.js`, `node node_modules/esbuild/install.js`, and `node scripts/post-install.js` inside `node_modules/node-pty`.
4. Electron's `node-gyp` does not recognise Visual Studio 2026 (version 18). In `node_modules/@electron/node-gyp/lib/find-visualstudio.js`, map `versionMajor === 18` to `versionYear = 2026`, add 2026 to the supported years, and return toolset `v145` for 2026. This patch is lost on every `npm install`.
5. `npx electron-rebuild -f`, then `node tools/ensure-pty-perms.cjs` and `node tools/patch-node-pty-conpty.cjs`.
6. If `npm run dev` says "Electron uninstall", the Electron download was not fully extracted. Unzip the cached zip from `%LOCALAPPDATA%\electron\Cache` into `node_modules/electron/dist` and write `electron.exe` into `node_modules/electron/path.txt`.

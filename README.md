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
| Policy gate, MCP tool server, mailbox, ERPNext client, closure | Built and tested (35 offline tests) |
| ERPNext with demo data | Set up by script |
| Triage and resolver agents in Munder Difflin | Next |
| End-to-end run with a real email | Next |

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
| `tests/` | Offline tests for the policy and the tool server (fake ERPNext, no real email). |
| `spike/` | The Munder Difflin spike. |

## Setup

### 1. Prerequisites

- **Python 3.10 or later.** The `ar` package uses only the standard library; nothing to `pip install`.
- **Docker Desktop**, for ERPNext. It needs about 8 GB of disk for images and 8 GB of RAM to spare.
- **Git.**
- **For the agents (next step of the build):** Node 20 to 24, Claude Code **2.1.316** and Munder Difflin. See [spike/RUNBOOK.md](spike/RUNBOOK.md) and the spike section below.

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

### 7. Agents (next)

The triage and resolver agents will run in Munder Difflin with the locked-down launch command proven in the spike: no built-in tools, only our MCP server (`python -m ar.mcp_server --role triage` or `--role resolver`). The mail watcher (`python -m ar.mailbox watch`) waits on IMAP IDLE: Gmail tells it the moment an email arrives (a few seconds), and it renews the wait every `AR_MAIL_IDLE_RENEW_SECONDS` (default 1500) with a catch-up check each time, so nothing is missed. IDLE needs Python 3.14 or newer; on older Python, or with `--poll`, it checks every `AR_MAIL_POLL_SECONDS` instead. Run only one watcher per inbox. If the webhook is down, the email is still saved and the wake-up is retried up to 5 times. The watcher refuses to start if `AR_WEBHOOK_URL` or `MD_WEBHOOK_SECRET` is empty. It wakes triage through a Munder Difflin webhook, configured with `AR_WEBHOOK_URL` and `MD_WEBHOOK_SECRET` in `.env`. Instructions will be added here when the agents are built; until then, the spike section below shows how Munder Difflin is set up.

## Tools by agent role

| Tool | Triage | Resolver | Goes through the policy |
| --- | --- | --- | --- |
| `list_emails`, `read_email` | yes | yes | no (read only) |
| `classify_email` | yes | no | no (labels only) |
| `lookup_invoice` | yes | yes | no (read only) |
| `search_bank_feed` | no | yes | no (read only) |
| `propose_payment` | no | yes | yes: posts, escalates or blocks |
| `update_invoice` | no | yes | yes |
| `send_email` | no | yes | yes: sends, escalates or blocks |
| `escalate_to_human`, `close_card`, `report_done` | yes | yes | no |

## Policy rules

| Action | Rules |
| --- | --- |
| `send_email` | Tax or bank details only to contacts on file; never confirm a payment the bank feed and ERPNext don't show; talk of changing bank details is escalated; replies to emails flagged suspicious are escalated; sending to someone who is neither the sender nor a contact is escalated |
| `apply_payment` | The bank transaction exists and isn't already applied; allocations are explicit; invoices are open and not over-allocated; one customer; known payer; totals reconcile; short pays are escalated |
| `update_invoice` | Only `blocker` and `reminders_paused` on an existing invoice |
| `change_bank_details` | Always escalated |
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

## The spike: Munder Difflin

Before building the real agents, we tested whether [Munder Difflin](https://github.com/HarnessMD/munder-difflin) can run a non-coding, event-driven agent safely. It passed with conditions:

- Claude Code pinned at **2.1.316**. With 2.1.337 the app can't find Claude's input box, so messages stall in its queue.
- The agent launched with flags that allow only our MCP server's tools (`--tools=`, `--strict-mcp-config`, `--allowedTools`, `--setting-sources=`). See `spike/locked-command.txt`.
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

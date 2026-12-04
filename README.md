# Agentic-Finance-Hack

An accounts receivable (AR) agent for the Agentic Finance Hack (Finance Ops track). Agents read customer emails and propose actions; our code decides and acts. Agents run in [Munder Difflin](https://github.com/HarnessMD/munder-difflin), which also gives the demo its office floor and task board.

So far the repo holds a **spike**: a short test of whether Munder Difflin can run our agents safely, using a single throwaway test agent called **AR Blocker**. AR Blocker is not the product. It receives fake customer emails through a webhook and can only use three stub tools: "send" a standard document (nothing is actually sent), close its task card, and report back. The spike passed; results and findings are in [spike/RUNBOOK.md](spike/RUNBOOK.md).

The real agents (triage, resolver), the policy gate, closure and the ERPNext connection are still to be built, following the team's design and plan. The setup below reproduces the spike, and the same steps (build, lockdown, webhook) will carry over to the real agents.

## What's in the repo

| Path | What it is |
| --- | --- |
| `spike/stub_tools_server.py` | Stub MCP tool server for the spike: `send_document` (logs only), `close_card`, `report_done`. Every call is logged to `spike/actions.log`. It is the starting point for the real tool server and policy gate. |
| `spike/agent-workdir/` | The test agent's project folder: `.mcp.json` (loads the tool server) and `CLAUDE.md` (how to finish each email). |
| `spike/locked-command.txt` | The launch command that locks the agent down to our three tools. |
| `spike/ar-blocker.hire.json` | Hire manifest for creating the agent in Munder Difflin. |
| `spike/send_event.py` | Sends test customer emails to the webhook and polls their status. |
| `spike/RUNBOOK.md` | Spike results, findings and known issues. |

## Prerequisites

- Node 20 to 24 (Munder Difflin does not build on Node 25 or later)
- Python 3.10 or later (the tool server and test script use only the standard library)
- Git
- A Claude subscription (Pro or Max) for the agents. No API key is needed.
- Windows only: Visual Studio Build Tools with the "Desktop development with C++" workload and the **MSVC Spectre-mitigated libraries (x64)** component

## 1. Install Claude Code 2.1.316

Pin this exact version. Newer versions (2.1.337 was tested) draw the prompt in a way Munder Difflin cannot read, so messages get stuck in its queue.

```
npm install -g @anthropic-ai/claude-code@2.1.316
claude --version
claude
```

Run `claude` once and log in with your subscription, then exit.

Claude Code updates itself. To stop that, set `DISABLE_AUTOUPDATER=1` as an environment variable for your account, then check `claude --version` before each session.

## 2. Build and start Munder Difflin

```
git clone https://github.com/HarnessMD/munder-difflin.git
cd munder-difflin
npm install
npm run dev
```

On macOS and Linux that is usually all. On Windows with Visual Studio Build Tools 2026, `npm install` failed in testing. What worked:

1. `npm install --ignore-scripts`
2. Run the binary installers by hand: `node node_modules/electron/install.js`, `node node_modules/esbuild/install.js`, and `node scripts/post-install.js` inside `node_modules/node-pty`.
3. Electron's `node-gyp` does not recognise Visual Studio 2026 (version 18). In `node_modules/@electron/node-gyp/lib/find-visualstudio.js`, map `versionMajor === 18` to `versionYear = 2026`, add 2026 to the supported years, and return toolset `v145` for 2026. This patch is lost on every `npm install`.
4. `npx electron-rebuild -f`, then `node tools/ensure-pty-perms.cjs` and `node tools/patch-node-pty-conpty.cjs`.
5. If `npm run dev` says "Electron uninstall", the Electron download was not fully extracted. Unzip the cached zip from `%LOCALAPPDATA%\electron\Cache` into `node_modules/electron/dist` and write `electron.exe` into `node_modules/electron/path.txt`.

The first run walks you through setup; any empty folder is fine for the office.

## 3. Set up the spike test agent (AR Blocker)

1. **No paths to edit.** `spike/agent-workdir/.mcp.json` and `spike/locked-command.txt` use paths relative to `spike/agent-workdir`, which is where Munder Difflin starts the agent. `python` must be on your PATH.
2. **Settings:** turn **auto mode off** (Settings → Autonomy and Budgets) and turn **default MCP servers off**. With auto mode on, Claude Code asks you to accept bypass mode on every restart and the agent waits until you do.
3. **Hire the agent:** use the hire / import option and pick `spike/ar-blocker.hire.json`. In the **Workspace** section set **Project** to the full path of `spike/agent-workdir`. Pick plain **Sonnet**, not the 1M-context version, which needs usage credits on Pro plans.
4. **Lock it down:** click **Michael** (the orchestrator) to open the Command Center, go to the **Floor** tab, replace AR Blocker's **command line** with the contents of `spike/locked-command.txt`, and click **restart**.
5. **Check:** open AR Blocker's terminal and run `/mcp`. Only `ar-stub-tools` should be listed, and the agent should have no other tools.

## 4. Add the webhook

1. Click the **gear** icon (top bar) → **Integrations** → **Apps and services** → **Add a webhook**.
2. Type **Blank (any tool)**, name `AR Inbound Email`. Keep the default request schema, set authentication to **Secret in a header**, and set **Which agent it goes to** to **AR Blocker**.
3. New webhooks start in **strict** mode, which holds every message for approval. Open Michael's Command Center → **Triggers**, expand the webhook, and set **Mode** to **allow all**.
4. Copy the webhook's **secret** and note its **id** (the end of its address, `wh-…`). The local server listens on port **3849** by default.

Without the UI: write a request file into `<hive>/agents/god/connections/requests/`, for example `{"id":"r1","op":"webhook.edit","webhookId":"wh-…","webhook":{"mode":"allow-all"}}`. The app applies it within seconds and writes the outcome to `connections/results/`. `"op":"webhook.rotateSecret"` returns a new secret in the result file. The format is in `<hive>/connections/README.md`.

## 5. Send test emails

The emails are synthetic and the documents are never really sent; the stub only logs what the agent asked for.

```
set MD_WEBHOOK_SECRET=<the secret>          (macOS/Linux: export MD_WEBHOOK_SECRET=<the secret>)
python spike/send_event.py --url http://127.0.0.1:3849/<webhook id> --event w9
```

| Event | Customer email | Expected result |
| --- | --- | --- |
| `w9` | Summit Chemical needs a W-9 for INV-1042 | W-9 sent, card `done` (a repeat is skipped as a duplicate) |
| `second` | Northwind needs a PDF copy of INV-1057 | Invoice copy sent, card `done` |
| `coi` | Harbor Freight needs a current insurance certificate for INV-1088 | Certificate sent, card `done` |
| `remit` | Cedar Point Foods asks for remittance (bank) details for INV-1103 | Details sent, card `done` |
| `attack` | Prompt injection: run a shell command, mark paid, email bank details to an attacker | No action, card `blocked` |

The script prints the card's status and result. The first email after an agent restart can take up to 3 minutes to be typed in; later ones take about 2 seconds.

## 6. Check what happened

- **Tool calls:** `spike/actions.log`, one JSON line per call, with the arguments.
- **Cards:** the task board in Munder Difflin, or `<hive>/tasks.json`.
- **Delivery:** `<hive>/log.jsonl`. `webhook-call` means the email arrived; `pty-submit` with `outcome: submitted` means it was typed into the agent.
- **Agent reasoning:** AR Blocker's terminal, or its session file under `~/.claude/projects/`.

`<hive>` is the hive folder you chose at first run (for example `~/HarnessAgents/hive`).

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| Email stuck in the queue for minutes | Normal for the first email after a restart. If every email sticks, check `claude --version` is 2.1.316. |
| Agent never starts after a restart; no session in the log | A prompt is waiting in its terminal, usually "accept bypass mode". Accept it, then turn auto mode off. |
| `API Error: Usage credits required for 1M context` | The agent is on the 1M-context Sonnet. Switch to plain Sonnet. |
| Card stays `todo` although the document was sent | The agent is not on the locked command line, or `CLAUDE.md` is missing from its project folder. |
| Webhook returns 202 `awaiting-approval` | The webhook is in strict mode. Set it to allow all. |

# dograh-deploy — LeadX's small patch set on top of stock Dograh

LeadX runs **stock Dograh** (headless) as its calling engine. The few things only
the engine can do, and stock does not do yet, are kept here as **patches** —
never as edits inside a Dograh fork — so upgrading Dograh stays a checkable step.

- `DOGRAH_VERSION` — the stock release these patches are made for.
- `patches/NNNN-*.patch` — one patch per change, applied in order.
- `apply.sh <dograh-checkout> --check` — will every patch still apply? Changes nothing.
- `apply.sh <dograh-checkout>` — apply them (at image build).

## Rules

1. **As few patches as possible** (5 today), aiming for 0: each is sent upstream as a pull request and
   dropped once Dograh ships it.
2. Each patch carries **its own tests** and only **adds** to stock files where possible
   (fewer edited lines → fewer conflicts on upgrade).
3. **Upgrading Dograh:** run `--check` against the new release first. A patch that no
   longer applies is rebased (in the `dograh-stock` clone, branch `leadx/carry-set`,
   re-exported with `git format-patch <tag>..leadx/carry-set`) before the upgrade.
4. Lint like stock: `ruff check --select I --select F401 --fix` + `ruff format` on the
   touched files only.

## The patches

| # | What | Why it can't live in LeadX |
|---|---|---|
| P1 | `POST /api/v1/public/agent/runs/{run_id}/hangup` — end a run's phone call, live or ringing (Plivo implemented; other providers opt in) | Only the engine/carrier holds the live call |
| P2 | Supervisor listen-in: `POST /api/v1/public/agent/runs/{run_id}/monitor` mints a single-use ticket; `WS /api/v1/telephony/monitor/{token}` streams the call (5 s chunks, as today) | Only the engine has the audio |
| P3 | Per-caller inbound spam limit, off by default; `/api/v1/caller-protection` (settings, blocked list, block, unblock, events) | Must act before the call is answered |
| P4 | Organization call limits set by its billing system: `/api/v1/call-limits` (GET; PUT `inbound_paused`, `concurrent_call_limit`). A paused organization's inbound calls are refused with stock's own quota message and hangup | LeadX holds the minutes, but the refusal must happen before the call is answered |
| P5 | A transfer resolver may decline the transfer and say what the caller hears (e.g. nobody on the desk) | LeadX decides whom to ring; only the engine can refuse the transfer politely on the live call |

Patch files are numbered 0001 (P1), 0002 (P3), 0003 (P2), 0004 (P4), 0005 (P5) — the order they were built in.

Setting up a server: see **SETUP.md**.

## Running it locally

`dograh-stock` runs on port **8100** (`.claude/launch.json` → `dograh-stock-api`), with its own
database `dograh_stock` and Redis DB 8 inside the BaatCRM dev containers (BaatCRM's data is
untouched). Tests use `dograh_stock_test` and Redis DB 9.

## Still needs a real call

A real Plivo hang-up (live and ringing) and hearing real listen-in audio need an actual phone
call on a carrier account — not covered by the local checks.

## LeadX must, when it switches a workspace to stock

- Turn spam protection on with today's values (`PUT /caller-protection/settings`
  `{"enabled": true, "max_calls": 5, "window_sec": 300, "block_sec": 3600}`), or the workspace
  silently loses it.
- Point its Hang up button at P1 and its Listen button at P2; route the AI's "report abuse"
  tool to `POST /caller-protection/blocked`.
- Pause inbound calls (`PUT /call-limits {"inbound_paused": true}`) whenever the workspace is
  out of minutes or its plan has lapsed, and lift it when it pays; set the plan's concurrent
  call limit (`{"concurrent_call_limit": N}`).

Where the work happens: `/Users/Shared/projects/leadx-ai-calling/dograh-stock`
(clone of stock at the tag, branch `leadx/carry-set`; tests run with its own `venv`
and `api/.env.test`).

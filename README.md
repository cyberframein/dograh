# dograh-deploy — LeadX's small patch set on top of stock Dograh

LeadX runs **stock Dograh** (headless) as its calling engine. The few things only
the engine can do, and stock does not do yet, are kept here as **patches** —
never as edits inside a Dograh fork — so upgrading Dograh stays a checkable step.

- `DOGRAH_VERSION` — the stock release these patches are made for.
- `patches/NNNN-*.patch` — one patch per change, applied in order.
- `apply.sh <dograh-checkout> --check` — will every patch still apply? Changes nothing.
- `apply.sh <dograh-checkout>` — apply them (at image build).

## Rules

1. **At most 4 patches**, aiming for 0: each is sent upstream as a pull request and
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
| P2 | Live listen-in for a supervisor | Only the engine has the audio |
| P3 | Per-caller inbound spam limit | Must act before the call is answered |

Where the work happens: `/Users/Shared/projects/leadx-ai-calling/dograh-stock`
(clone of stock at the tag, branch `leadx/carry-set`; tests run with its own `venv`
and `api/.env.test`).

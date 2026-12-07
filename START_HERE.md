# START HERE — how to hand this pack to Claude Code

This folder becomes the root of your new code repository. Claude Code reads `CLAUDE.md`
automatically and follows `docs/SPEC.md`, `docs/BUILD_PLAN.md` and `docs/UX.md`.

## What is in the pack

| File | Purpose |
| --- | --- |
| `CLAUDE.md` | Rules Claude Code must follow (loaded automatically) |
| `docs/SPEC.md` | Architecture, data model, API, security, caching, offline |
| `docs/BUILD_PLAN.md` | Milestones M0 to M5 with tasks and acceptance checks |
| `docs/UX.md` | Screens, states, font, colours and exact wording |
| `START_HERE.md` | This guide |

## Step 1 — Prepare your computer (once)

1. Install **Git**, **Docker Desktop** (or Docker Engine + Compose on Linux) and **Node.js 20+**.
2. Install **Claude Code**: follow the current instructions at https://docs.claude.com
   (Claude Code section). Sign in when it asks.
3. Create a **GitHub account** if you do not have one.

## Step 2 — Create the private repository

1. On GitHub, create a new **private** repository, e.g. `citecheck`. No README.
2. On your computer:
   ```bash
   mkdir citecheck && cd citecheck
   # unzip the pack here so CLAUDE.md sits at the top level
   unzip ~/Downloads/claude-code-pack.zip
   mv claude-code-pack/* claude-code-pack/.[!.]* . 2>/dev/null; rmdir claude-code-pack
   git init
   git add .
   git commit -m "Add build pack: CLAUDE.md, SPEC, BUILD_PLAN, UX"
   git branch -M main
   git remote add origin https://github.com/<your-username>/citecheck.git
   git push -u origin main
   ```
3. Check the top level now shows `CLAUDE.md`, `START_HERE.md` and a `docs/` folder.

## Step 3 — Put the PDFs in place (never in Git)

```bash
mkdir -p data/sources
# copy the six PDFs into data/sources/
```
`data/` is excluded from Git by the plan's `.gitignore` (Claude Code creates it in M0;
until then, do not run `git add .` after copying the PDFs).

## Step 4 — Prepare what Claude Code will ask for

Have these ready; you do not need them all on day one.

| Item | Needed by |
| --- | --- |
| AWS account with MFA on root, an admin user, and a Budget with a spend-cap action | M0 |
| A Bedrock model enabled in your region (London `eu-west-2` by default) | M0 check, M2 |
| A domain name you will keep (passkeys are tied to it) | M0 check, M3 |
| 3 test phone numbers on MTN, Telecel and AT for the SMS test | M0 |
| 50 real officer questions with the correct section, and 20 out-of-scope questions | M2 |
| Each PDF's title, edition and date | M1 |

Never paste AWS keys or passwords into the chat. Claude Code will create `.env.example`;
you fill in a local `.env` yourself (it is ignored by Git).

## Step 5 — Start Claude Code

```bash
cd citecheck
claude
```
Then paste this as your first message:

> Read `CLAUDE.md`, `docs/SPEC.md`, `docs/BUILD_PLAN.md` and `docs/UX.md` in full.
> Summarise the architecture and the M0 tasks back to me in 15 lines, list anything that
> is unclear or contradictory, then start M0. Do not move to M1 until I approve the M0
> acceptance results.

## Step 6 — Work milestone by milestone

1. Answer its questions about anything unclear before it codes.
2. Let it work through the milestone. It commits one task at a time.
3. At the end of each milestone it stops and shows the acceptance results.
4. Check them yourself (run `make dev`, try the app, read the eval report).
5. Reply "approved, start M<n+1>" only when every check passes.
6. Push to GitHub after each milestone: `git push`.

Good habits
- Start a **fresh Claude Code session for each milestone** (`/clear` or a new `claude`)
  and open with: "Continue the build. Read CLAUDE.md and the docs, check
  docs/DECISIONS.md and git log, then start M<n>."
- Use **plan mode** (Shift+Tab) before big tasks so you approve the approach first.
- If it proposes changing the spec, a dependency or a security rule, it must ask; say no
  unless you understand why.
- Watch AWS costs in the Billing dashboard weekly.

## Step 7 — Keep the design and build in step

When you change a decision (in the Design Pack or here), update `docs/SPEC.md` or
`docs/UX.md` first, commit it, then tell Claude Code: "The spec changed in <section>;
re-read it and adjust."

## If something goes wrong

| Problem | What to do |
| --- | --- |
| Claude Code drifts from the spec | "Stop. Re-read CLAUDE.md rule 1 and SPEC §<n>, then redo this task to match." |
| A check keeps failing | Ask for the exact failure and options; do not let it weaken the test |
| A secret was committed | Rotate the key in AWS at once, then remove it from Git history |
| Costs jump | Check the AWS Budget alert; pause Bedrock access until you know why |

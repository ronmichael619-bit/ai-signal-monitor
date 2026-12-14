# ai-signal-monitor — rules for every Claude session and any other coding agent

Ron's AI-infrastructure daily signal monitor: is GPU demand really inflecting, or is it a
supply shock? It runs on GitHub Actions four times a day (`.github/workflows/daily.yml`),
keeps its database as the `monitor-db` release asset, and publishes results to the `reports`
branch. Ron's daily neocloud brief reads `latest/facts.json` from that branch.
Ron is not a developer: explain what you change in plain words.

Read first: `README.md`, `docs/LIMITATIONS.md`, `docs/FEASIBILITY.md`.

## This repository is PUBLIC

Anyone can read everything here: the code, every past commit, the `reports` branch, the
database in the release, the Actions logs and the run-log artifacts. So:

- **Never commit** API keys, tokens, passwords, `.env`, email addresses, phone numbers, or
  anything about Ron's portfolio, positions or accounts. Code and public market data only.
- **Commit identity:** never Ron's real email address — it would become public. Use your own
  noreply identity, or Ron's GitHub noreply address.
- **Secrets** live only in GitHub → Settings → Secrets and variables → Actions, are used as
  `${{ secrets.NAME }}`, and are never printed. Locally the SMTP password lives in the Windows
  Credential Manager (`scripts/set_password.py`), never in `.env` or in git.
- The workflow today uses **no secrets** and runs with `--no-email`. Keep it that way unless
  Ron asks. If email from the cloud is ever added, use a dedicated sender account, never an
  App Password of Ron's main Gmail (it opens his whole mailbox).
- **Workflow hardening:** triggers stay `schedule` and `workflow_dispatch` only. Never add
  `pull_request_target`, and no `pull_request` trigger with write permissions or secrets.
  Only GitHub's own actions (`actions/*`); any other action needs Ron's OK and a pinned
  commit SHA. Keep `permissions` to `contents: write` (needed for the release and `reports`).
- **Nothing personal in logs:** don't print environment variables, request headers, or paths
  from Ron's computer.
- `data/pages` (full copies of providers' pricing pages) stays in the Actions cache only,
  never in git or the public release: those pages belong to the providers.
- Secret scanning and push protection are on. If a push is blocked for a secret, remove the
  secret; never bypass the block.
- If a secret ever gets committed, it is leaked even after deleting the commit: revoke or
  rotate it first, then remove it from history, and tell Ron.
- Before every commit, scan what you're adding:
  `git diff --cached | grep -nE 'sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}|-----BEGIN [A-Z ]*PRIVATE KEY|[A-Za-z0-9._%+-]+@gmail\.com|(api[_-]?key|secret|token|password)["'"'"']?\s*[:=]\s*["'"'"'][^"'"'"']{12,}'`
  Anything found: stop and tell Ron. (The one expected match is this rule itself, when CLAUDE.md changes.)

## How to work here

- The README's principles are rules: never fabricate a data point (a failed reading is a NULL
  with an error), never invent an API, every value carries its tag (`fact`, `proxy`,
  `estimate`, `manual`), respect each source's terms, alert on state changes, not levels.
- `make test` (offline) must pass before every commit. The scheduled run starts with the
  tests, so a failing test means no data collected that day.
- After a parser fix: `python scripts/reread_archive.py --apply`, then
  `python run.py --rebuild --no-collect --no-email` (see README).
- `master` holds code only. `data/` and `output/` are git-ignored; the database lives in the
  release, never in git.
- The bot pushes to `reports` four times a day. Never push to `reports` by hand.
- A push to `master` does not start a run. To run now: Actions → daily-signal-run → Run workflow.
- The scheduled run lives in GitHub Actions. Don't re-register the Windows task
  (`scheduling/register_task.ps1`) unless Ron asks, or both will run.
- Parallel work: one task per session; a larger change goes on its own branch and is merged
  after `make test` passes and Ron has seen it.

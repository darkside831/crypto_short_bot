# GitHub Actions public research worker

This is an optional, independent collector for the frozen market-pressure
hypothesis. It does not start the Windows paper engine, import strategy code,
or submit orders. It uses public BingX market data and keeps its database on a
private repository branch between scheduled runs.

## What persists

The workflow stores only these files on the `research-state` branch:

- `market_pressure.db` — research observations, outcomes, and recovery causes
- `snapshot_manifest.json` — collection timestamp, status, and database checksum
- `frozen_config.json` — the original frozen RVOL definition, hash, and timestamp

Every successful or partially successful run appends a commit to that branch.
The SQLite database itself retains its full research history; Git also retains
earlier snapshots. Strategy databases, account databases, local `config.json`,
credentials, and live-trading code are not copied to the state branch.

The GitHub repository must be **private** and dedicated to this one
Linux-slim workflow. Keep access limited to trusted users:
each person with write access can change workflows and consume the repository
owner's Actions allowance. The state branch is separate from application source
and is written only by this scheduled workflow. Do not configure branch rules
that require a human review for its automated commits.

## Create and publish the private repository

1. On GitHub, create a **private** empty repository. Do not add a README,
   license, or `.gitignore` on GitHub.
2. Install Git for Windows and GitHub CLI if they are not already installed.
   Authenticate the CLI using the browser flow:

   ```powershell
   gh auth login --hostname github.com --web
   gh auth setup-git
   ```

3. From PowerShell, initialize and review the local project before the first
   push. Replace `OWNER/REPOSITORY` with the private repository name:

   ```powershell
   cd "C:\New folder\crypto_short_bot"
   git init -b main
   git add .
   git status --short
   ```

   Confirm that the status does **not** contain `config.json`, `.env` files,
   `.streamlit/secrets.toml`, `*.db`, `*.db-wal`, `*.db-shm`, backups, or logs.
   The project's `.gitignore` excludes these local files. If one is already
   staged, unstage it before proceeding; do not upload local trading history.

   ```powershell
   git remote add origin https://github.com/OWNER/REPOSITORY.git
   git commit -m "Prepare private research worker"
   git push -u origin main
   ```

4. In the repository, open **Settings → Actions → General**. Allow GitHub
   Actions and let the workflow's declared permissions apply. The workflow
   requests only `contents: write` (to persist its research state) and
   `actions: write` (to read this repository's run history and disable itself
   at its budget threshold).
5. In **Settings → Secrets and variables → Actions → Variables**, optionally
   set `ACTIONS_RESEARCH_MONTHLY_BUDGET_USD` to a lower positive amount. Its
   default is **$9.00**. Do not set it above the amount of the account's
   remaining included usage. This monitor covers runs in this repository; it
   cannot see Actions use in other repositories or non-Actions products.
6. Open **Actions → GitHub research collection → Run workflow** once to verify
   setup. A later cron run is scheduled at minute 7 and 37 of each hour. The
   first successful or partial run creates `research-state`; subsequent runs
   restore its database and append new state commits.
7. Verify an actual run is successful (or a reported partial-data run), then
   open `research-state` and check `snapshot_manifest.json` and
   `market_pressure.db`. Until this has happened, remote collection and
   persistence are not operationally verified.

Do not add BingX API keys, exchange secrets, Mainnet credentials, or GitHub
personal access tokens to repository variables or secrets. The workflow uses
the automatically scoped `GITHUB_TOKEN` only for this repository's Actions
usage check and research-state push. Exchange credentials are explicitly
removed from the worker process environment.

## Schedule, retries, and allowance protection

- The cron starts one collection every 30 minutes. GitHub may delay scheduled
  jobs during high load.
- `concurrency` prevents overlapping collection runs. The job has an 8-minute
  timeout and uses `ubuntu-slim`.
- CCXT's public client enables rate limiting; the worker uses bounded retry
  settings. The existing outcome-recovery code requests genuine BingX 1-minute
  candles and preserves unresolved horizons as missing rather than inventing
  prices.
- A usage guard estimates this repository's runner minutes over a conservative
  rolling 31-day window from GitHub Actions run records. At the configured budget, it disables the
  workflow before starting another market-data request. If usage cannot be
  read, collection fails closed. Check **Billing and licensing → Usage** too;
  that account-level view is authoritative for usage shared with other
  repositories.
- GitHub's published GitHub Free allowance is **$12/month in included compute**.
  At the documented Linux-slim rate of $0.002/minute, the default $9 guard
  corresponds to about 4,500 runner-minutes in this repository. Approximate
  monthly usage for 30-minute scheduling is:

  | Average billed job duration | Jobs per 30-day month | Approximate compute |
  | --- | ---: | ---: |
  | 1 minute | 1,440 | $2.88 |
  | 2 minutes | 1,440 | $5.76 |
  | 3 minutes | 1,440 | $8.64 |

  These are estimates, not a promise: setup time, retries, runner billing
  changes, and other account usage matter. See GitHub's [Actions billing
  rules](https://docs.github.com/en/billing/concepts/product-billing/github-actions)
  for current included usage and runner rates. A GitHub account without a payment
  method is blocked after included usage is consumed; still set the GitHub
  Actions spending limit to **$0** if that option is available and monitor the
  account-level usage page. The repository guard is not an account-wide billing
  API and cannot reserve allowance for other private repositories.
- The workflow is automatically disabled at its repository budget. Review
  current account usage and the last workflow summary before manually
  re-enabling it.

## Import a snapshot into the Windows dashboard

Install GitHub CLI and sign in to the same GitHub account that can read the
private repository. Then start the existing dashboard:

```powershell
gh auth login --hostname github.com --web
gh auth setup-git
$env:CRYPTO_SHORT_BOT_GITHUB_REPO = "OWNER/REPOSITORY"
cd "C:\New folder\crypto_short_bot"
python -m streamlit run app.py --server.address 127.0.0.1
```

In **Market Research**, submit the **Import latest snapshot** form with
`OWNER/REPOSITORY`. The dashboard downloads the `research-state` branch with
GitHub CLI, verifies the manifest checksum and SQLite integrity, and keeps the
snapshot in the user's local
`%USERPROFILE%\.crypto-short-bot\github-research` cache. Select the imported
snapshot as a read-only research source. It is visibly labeled as a snapshot,
not a live connection.

Importing does not overwrite or merge `market_pressure.db`, trading history,
paper accounts, or strategies. Local collection remains independent. Reconcile
and merge records only through a separately reviewed process; do not copy the
GitHub database over a local database.

## Tests and operational limitations

Run the local regression suite with:

```powershell
python -m pytest
```

This prepares workflow and import code only. It does not create a repository,
start Actions, or confirm public BingX access from a GitHub runner. Verify
scheduled execution, persisted state-branch commits, and imported dashboard
values after publishing.

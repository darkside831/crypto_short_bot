# GitHub Actions public research worker

This is an optional, independent collector for the frozen market-pressure
hypothesis. It does not start the Windows paper engine, import strategy code,
or submit orders. It uses public BingX market data and keeps its database on a
private repository branch between scheduled runs.

## What persists

The workflow stores only these files on the `research-state` branch:

- `market_pressure.db` — research observations, outcomes, and recovery causes
- `strategy_plus5_cloud.db` — isolated, paper-only Plus5 forward simulation
- `snapshot_manifest.json` — collection timestamp, status, and database checksum
- `frozen_config.json` — the original RVOL freeze plus the independent Plus5
  strategy freeze and hashes

Every successful or partially successful run appends a commit to that branch.
The SQLite databases retain their research and simulation history; Git also
retains earlier snapshots. The Plus5 worker runs once per Actions job (not as a
daemon), uses only public BingX data, and evaluates every newly completed
15-minute candle's High/Low for stop/target exits. If both levels were touched
in one candle, the stop is recorded first. Its paper entry uses the completed
signal candle close and the frozen fee/slippage assumptions. Funding is not
available in this bounded worker and is excluded from its reported net P&L.
Strategy/account databases other than this isolated cloud simulation, local
`config.json`, credentials, and live-trading code are never copied to the state
branch.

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
   setup. A later cron run is scheduled every 15 minutes (at :07, :22, :37,
   and :52 UTC). The first successful or partial run creates `research-state`;
   subsequent runs restore both research databases and append new state
   commits.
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

- The cron starts one bounded collection and Plus5 scan every 15 minutes.
  GitHub may delay scheduled jobs during high load.
- `concurrency` prevents overlapping collection runs. The job has an 8-minute
  timeout and uses `ubuntu-slim`.
- CCXT's public client enables rate limiting; both workers use bounded retry
  settings. The market-pressure worker requests genuine BingX 1-minute candles
  for outcome recovery and preserves unresolved horizons as missing rather
  than inventing prices. The Plus5 worker requests public 15-minute candles and
  records missing exit bars as errors rather than guessing an exit.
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

  | Average billed job duration | Scheduled jobs per 30-day month | Approximate compute |
  | --- | ---: | ---: |
  | 1 minute | 2,880 | $5.76 |
  | 2 minutes | 2,880 | $11.52 |
  | 3 minutes | 2,880 | $17.28 |

  These are estimates, not a promise: setup time, retries, runner billing
  changes, and other account usage matter. The repository's $9 guard reserves
  capacity for the configured 8-minute timeout and will disable the workflow
  before the rolling estimate reaches its threshold; it cannot guarantee that
  a 15-minute schedule runs all month. At the current Linux-slim estimate, the
  guard represents about 4,500 total minutes, so the run count depends on
  actual job duration. See GitHub's [Actions billing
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
private repository. After at least one successful workflow run, import the
latest verified Plus5 snapshot. This stores it in a separate cache; it does not
overwrite the local paper portfolio or trading databases:

```powershell
gh auth login --hostname github.com --web
gh auth setup-git
cd "C:\New folder\crypto_short_bot"
python -m crypto_short_bot.sync_cloud_data --from-github --repository OWNER/REPOSITORY
python -m streamlit run app.py --server.address 127.0.0.1
```

The command downloads the private `research-state` branch with GitHub CLI,
verifies both database checksums, strategy freezes, and SQLite integrity, then
keeps the snapshot in
`%USERPROFILE%\.crypto-short-bot\github-research`. The Strategies page displays
the imported cloud Plus5 results separately from the local Plus5 portfolio and
labels them as a read-only snapshot, not a live connection. Repeat the command
after later workflow runs to import newer results.

Importing does not overwrite or merge `market_pressure.db`,
`strategy_plus5_forward.db`, trading history, paper accounts, or strategies.
Local collection remains independent. Reconcile and merge records only
through a separately reviewed process; do not copy the GitHub database over a
local database.

## Tests and operational limitations

Run the local regression suite with:

```powershell
python -m pytest
```

This prepares workflow and import code only. It does not create a repository,
start Actions, or confirm public BingX access from a GitHub runner. Verify
scheduled execution, persisted state-branch commits, and imported dashboard
values after publishing.

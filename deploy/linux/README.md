# Linux 24/7 research worker

This deployment runs the existing A-D and E-G forward-paper portfolios, the
main paper engine, and the market-pressure collector independently of Streamlit.
It uses public BingX market data only. It does not configure or submit Mainnet
orders. The systemd unit removes exchange credentials and live-activation
tokens from the worker environment, and always launches `main --paper`.

This prepares deployment files; it does **not** create an Oracle Cloud
tenancy, VM, block volume, firewall rule, or cloud account. Always Free
availability, quotas, eligibility, and capacity vary by OCI region and account.
Confirm current OCI terms and estimated charges before creating resources.

## 1. Create and secure the VM

In OCI, create a small Ubuntu LTS VM in a region/shape currently eligible for
Always Free use. Attach a durable boot volume for `/var/lib/crypto-short-bot`.
For independent backups, attach a second block volume and mount it at
`/mnt/crypto-short-bot-backups` using its UUID in `/etc/fstab`. Do not format a
volume containing data.

Use an OCI network security group with inbound TCP 22 restricted to your
administrative public IP. Do not expose Streamlit port 8501. Keep outbound
HTTPS available for BingX public endpoints and SSH available for administration.
Use SSH public-key authentication and verify the host key on first connection;
do not disable host-key checking.

Create a dedicated `cryptobot` system user with no interactive login. Install
the application source under `/opt/crypto-short-bot`; do not copy `.env`,
Mainnet keys, API secrets, authorization tokens, or a populated developer
environment. Install dependencies into a dedicated virtual environment:

```sh
sudo install -d -o root -g root -m 0755 /opt/crypto-short-bot
sudo python3 -m venv /opt/crypto-short-bot/.venv
sudo /opt/crypto-short-bot/.venv/bin/python -m pip install \
  /opt/crypto-short-bot
sudo install -d -o cryptobot -g cryptobot -m 0700 \
  /var/lib/crypto-short-bot/data \
  /var/lib/crypto-short-bot/exports/dashboard
sudo install -d -o cryptobot -g cryptobot -m 0700 \
  /mnt/crypto-short-bot-backups
```

The SQLite data directory must reside on a local durable filesystem such as
the VM boot/block volume, not NFS, SMB, OneDrive, Dropbox, or another
network-synchronized folder.

## 2. Preserve and seed existing history

Before the first cloud start, make a consistent online-backup snapshot from the
Windows project folder. This includes the main database, market-pressure
research, all A-D databases, and all E-G databases. It does not copy source
`.env` files or API credentials.

```powershell
python -m crypto_short_bot.backup_databases `
  --output-dir "C:\cloud-seed" `
  --snapshot-id initial
ssh cryptobot@YOUR_VM "sudo install -d -o cryptobot -g cryptobot -m 0700 /var/lib/crypto-short-bot/seed"
scp -r "C:\cloud-seed\initial" cryptobot@YOUR_VM:/var/lib/crypto-short-bot/seed/initial
```

Verify the SSH host key and replace `YOUR_VM`. On the VM, with the service not
yet enabled:

```sh
sudo install -d -o cryptobot -g cryptobot -m 0700 \
  /var/lib/crypto-short-bot/seed/initial
sudo chown -R cryptobot:cryptobot /var/lib/crypto-short-bot/seed
sudo -u cryptobot env \
  CRYPTO_SHORT_BOT_DATA_DIR=/var/lib/crypto-short-bot/data \
  /opt/crypto-short-bot/.venv/bin/python -m \
  crypto_short_bot.restore_databases \
  --snapshot-dir /var/lib/crypto-short-bot/seed/initial
```

The restore command verifies all SQLite integrity checks and checksums, refuses
to replace existing databases, and installs the complete set into an empty
data directory. It preserves frozen configuration hashes and history present
in the original database files. Do not start the service until this succeeds.

## 3. Enable restart and recovery

Install the provided units:

```sh
sudo install -m 0644 /opt/crypto-short-bot/deploy/linux/crypto-short-bot.service \
  /etc/systemd/system/crypto-short-bot.service
sudo install -m 0644 /opt/crypto-short-bot/deploy/linux/crypto-short-bot-backup.service \
  /etc/systemd/system/crypto-short-bot-backup.service
sudo install -m 0644 /opt/crypto-short-bot/deploy/linux/crypto-short-bot-backup.timer \
  /etc/systemd/system/crypto-short-bot-backup.timer
sudo systemctl daemon-reload
sudo systemctl enable --now crypto-short-bot.service
sudo systemctl enable --now crypto-short-bot-backup.timer
```

The worker owns a singleton lock, starts the existing paper engine as a child,
and runs the public-data Market Pressure collector as a separate worker thread.
The paper engine in turn starts the four A-D and three E-G paper portfolios.
Systemd restarts the worker after a crash and starts it after VM reboot. All
positions, scans, signals, and research outcomes use the configured local
durable data directory. On restart, SQLite-backed paper positions and strategy
state are reopened; research configuration hashes are checked by the existing
strategy portfolio code.

The included backup timer runs daily at approximately 03:15 UTC. It uses
SQLite's online backup API (not a raw copy of live WAL databases), validates
each output, and writes versioned snapshots to the separately mounted block
volume. It retains the latest 14 generated dated backups in that directory;
named manual snapshots such as `initial` are not pruned. The backup service deliberately skips if the configured backup path is
not a mounted volume. Verify that volume and test restoring a backup before
relying on it; backups are not a substitute for monitoring storage capacity.

Verify operation:

```sh
systemctl status crypto-short-bot.service
journalctl -u crypto-short-bot.service -n 100 --no-pager
systemctl list-timers crypto-short-bot-backup.timer
```

The database and collector status may be inspected locally on the VM. Never
open SQLite files directly over a network mount.

## 4. Retrieve cloud research in the local dashboard

Create an SSH config alias (recommended) or use `user@host`. Keep normal
OpenSSH host-key checking enabled. The sync command asks the VM to create a
consistent SQLite snapshot, downloads it over SSH/SFTP using `scp`, verifies
the manifest SHA-256 for all nine database files, and then exposes only a
complete snapshot to the local dashboard. It removes that temporary export
from the VM after the local copy has passed checksum verification:

```powershell
python -m crypto_short_bot.sync_cloud_data `
  --target cryptobot@YOUR_VM `
  --cache-dir "$env:LOCALAPPDATA\CryptoShortBot\cloud-cache"
```

If needed, supply `--identity-file C:\path\to\ssh_key`. Use a key with no
passphrase only if it is protected by the operating system's key agent; do not
put private keys or passwords in project files. The dashboard snapshot is
downloaded as a local copy. It is not a shared writable database and changes
made by local schema readers never travel back to the VM.

Start a new PowerShell session with remote dashboard mode enabled:

```powershell
$env:CRYPTO_SHORT_BOT_REMOTE_DASHBOARD = "1"
$env:CRYPTO_SHORT_BOT_REMOTE_CACHE_DIR = "$env:LOCALAPPDATA\CryptoShortBot\cloud-cache"
python -m streamlit run app.py --server.address 127.0.0.1
```

In this mode, the dashboard displays the newest fully verified snapshot,
does not start a local market collector, and disables local Start/Pause/Stop
controls and Mainnet credential entry. It reports the snapshot time rather
than claiming live VM process status. Sync again and restart Streamlit to see
new data. If no complete snapshot exists, the dashboard indicates that state
and does not fall back to the local trading databases.

## Operational limits

- No OCI resource has been provisioned from this workspace.
- The cloud worker is paper-only and removes Mainnet/demo API keys,
  passphrases, and live authorization tokens from its child environment.
- Do not add a credential environment file to either systemd unit.
- Streamlit is intended to remain local; remote research retrieval is by
  authenticated SSH snapshots, not a public HTTP API.
- SQLite on one VM's local block volume is suitable for this single-worker
  layout. Do not run multiple cloud workers against the same SQLite files.
- The existing collector uses public BingX endpoints and remains subject to
  their rate limits, availability, symbol coverage, and historical-data limits.

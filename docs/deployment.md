# Telegram bot deployment on Raspberry Pi

Use the **Deploy** workflow’s manual dispatch from a reviewed ref. Its workflow
commit supplies both deployment scripts. The selected branch supplies application
source. The runner records both full SHAs, and the Pi checks the target against
the remote before staging and again before cutover. If the branch moves, review
the new tip before dispatching again.

## Prerequisites

- Obtain operator approval for a real cutover, any subsequent manual recovery, and
  a normal Telegram command check. Verify the unit inventory privately. The
  reviewed unit is `telegram-bot.service`, with the checkout as WorkingDirectory.
  ExecStart must directly run `bot.py` using the checkout's `.venv/bin/python`,
  `python3`, or `python3.11`. The deployer checks the configured executable and
  arguments using unprivileged `busctl` and confirms the interpreter resolves to
  the intended virtualenv before starting the bot. Its service user must be
  the deploy user or root and able to traverse the private release path.
- Use a clean, deploy-user-owned Git checkout with noninteractive access to
  `origin`, Python 3.11, uv on PATH or in `~/.local/bin`, Bash, GNU tar, and
  systemd's `busctl` with JSON support. Keep other Git, package and unit edits
  paused during deployment/recovery. Keep live credentials and data outside Git.
- The deployer manages only `90-deploy-runtime-env.conf`, which appends the
  checkout's `.deploy-runtime.env` after the existing EnvironmentFiles. The
  legacy `10-deploy-runtime-env.conf` and `70-health-alerts.conf` stay in place.
  The post-reload file list must equal the prior list plus this one entry during
  migration, with the metadata file last. An existing managed file must match
  the expected metadata-only content. The deployer checks effective file order
  through systemd without opening the health-alert EnvironmentFile. It pins
  `APP_VERSION`, `COMMIT_SHA`, and the bot's preferred `GIT_COMMIT_SHA` alias,
  and refuses an effective `UnsetEnvironment` that could remove any of them.
- The existing service Type, launch command, watchdog and restart policy are
  kept in place. The script supports the current 180s watchdog and shorter
  configured intervals, plus disabled mode.

Check Pi resources while the current bot runs:

```bash
cd /absolute/path/to/telegram-ai-bot
uname -m
getconf GNU_LIBC_VERSION
python3.11 --version
PATH="$HOME/.local/bin:$PATH" uv --version
free -h
df -h .
du -sh .venv/ .deploy 2>/dev/null
systemctl show telegram-bot.service -p MemoryCurrent -p MemoryMax
```

Keep disk space for the live runtime, a full second virtualenv, staged source and
wheel cache, plus retained backups. Measure a staged release on the Pi to size
that headroom and confirm available RAM with the bot running. uv uses wheels only,
at most two concurrent downloads and one installer worker. A missing compatible
wheel or an install timeout aborts during staging. To check wheel compatibility
on another host, using a Python 3.11 interpreter and glibc 2.28 as the ARM64
minimum:

```bash
wheel_check=$(mktemp -d)
UV_CONCURRENT_DOWNLOADS=2 UV_CONCURRENT_INSTALLS=1 \
  uv --no-config pip install --python "$(command -v python3.11)" \
  --target "$wheel_check" --python-platform aarch64-manylinux_2_28 \
  --only-binary :all: -r requirements.txt
```

### Passwordless sudo

The deploy account needs command-scoped NOPASSWD for `systemctl stop
telegram-bot.service` and `systemctl start telegram-bot.service`. When
`90-deploy-runtime-env.conf` is absent it also needs `systemctl daemon-reload`, and the exact
`mkdir -p --` (if needed), `install -m 0644 --` and rollback `rm --` for
that one managed drop-in. The install argument is the staged `dropin` under
`.deploy/releases/<release-id>/`. Have the unit/sudoers owner review file-write
authority before granting it.

```bash
LC_ALL=C sudo -n -k -ll -u root -- systemctl stop telegram-bot.service
LC_ALL=C sudo -n -k -ll
```

On sudo versions that include a matched rule in the first query, the rule must
show passwordless authorization. The header may include the policy filename.
Bookworm may print only the resolved command, in which case the deployer checks
the ordered sudoers rules from the second query.
It refuses ambiguous policies, including overlapping unsupported expressions.
All root calls use `sudo -n -k -u root --`. A cached credential or a successful
global sudo validation is insufficient. Inspect policy locally.

## Approved manual cutover

From the Pi checkout, set the reviewed workflow/script commit (which must already
be available to local Git) and independently reviewed application branch tip.
Keep the extracted bundle for possible recovery.

```bash
set -euo pipefail
cd /absolute/path/to/telegram-ai-bot
git fetch --no-tags origin refs/heads/main
git rev-parse --verify 'FETCH_HEAD^{commit}'
script_sha='<full reviewed deployment-script commit>'
target_sha='<full approved main tip>'
bundle=$(mktemp -d "$HOME/telegram-deploy.XXXXXX")
git archive "$script_sha" scripts/deploy.sh scripts/deploy_transaction.py |
  tar -xf - -C "$bundle"
bash -n "$bundle/scripts/deploy.sh"
APP_DIR="$PWD" BRANCH=main SERVICE_NAME=telegram-bot COMMIT_SHA="$target_sha" \
  bash "$bundle/scripts/deploy.sh"
```

Staging uses the target’s `requirements.txt` and the complete resolved package
set. This includes pytest while it is a direct requirement there. CI uses
`requirements-dev.txt`. Staged import checks run without the live environment
or external requests. The active bot keeps running during staging.

The deployer takes an exclusive lock on the checkout directory. A verified
release retains `resolved.txt` and `verified.json`, including its commit,
effective policy and service instance. The first verified package set per SHA
is recorded in `.deploy/resolved/<sha>.txt` and used as version constraints
when rebuilding that revision. These are version records; wheel selection is
platform-specific. A same-revision deployment skips only with matching clean
source, the exact active release symlink, dependency consistency and recorded
versions, exact metadata and effective EnvironmentFile order, and the previously
verified active/running instance. With watchdog enabled it also checks freshness
and advancement relative to the recorded heartbeat baseline.

Cutover stops and starts only the configured bot. A new invocation with enabled
watchdog must receive an advancing monotonic watchdog timestamp within the
effective watchdog window plus a short sampling allowance. PID and restart count
must stay stable. With watchdog disabled, the result reports startup verification.
A heartbeat confirms receipt by systemd. Confirm a normal Telegram command
separately with the operator. Avoid API probes, journal dumps, process arguments
and environment dumps in deployment evidence.

## Recovery and retention

Exit **1** means deployment failed before cutover or the prior release was
restored and verified. Exit **2** means an interruption or pending recovery.
A forced kill may yield the operating system’s signal exit status. Always check
the private journal when outcome is uncertain. Recovery restores the prior
source ref, exact physical or symlink `.venv` entry, previous package inventory
and metadata, then starts the prior bot and verifies the recorded policy and
heartbeat if enabled. If the transaction added `90-deploy-runtime-env.conf`,
rollback removes that file and verifies the original effective EnvironmentFile
order before starting the prior bot. If the file was already present, it remains
in place. Use the original reviewed transaction bundle for recovery.

After explicit approval, use the same reviewed bundle for a pending transaction:

```bash
cd /absolute/path/to/telegram-ai-bot
test -f .deploy/pending
cat .deploy/pending
APP_DIR="$PWD" SERVICE_NAME=telegram-bot bash "$bundle/scripts/deploy.sh" --recover
git rev-parse --verify HEAD
systemctl show telegram-bot.service -p ActiveState -p SubState -p Result \
  -p MainPID -p NRestarts -p WatchdogUSec -p WatchdogTimestampMonotonic \
  -p Type -p NotifyAccess -p Restart -p RestartUSec -p StartLimitIntervalUSec -p StartLimitBurst
```

To intentionally roll back the current verified release after operator approval,
use its printed release ID. Keep the currently enabled watchdog compatible with
the prior release.

```bash
APP_DIR="$PWD" SERVICE_NAME=telegram-bot \
  bash "$bundle/scripts/deploy.sh" --rollback '<current verified release ID>'
```

If recovery fails, leave the journal and backups in place. Diagnose the reported
prerequisite privately, then approve one recovery retry after correcting it.
If start limits are hit, wait for the applicable window and review the
[systemd watchdog runbook](systemd-watchdog.md) before any separately approved
one-time start or reset. Do not loop, reset/clean Git, or remove the pending file
to bypass recovery. If a hard interruption left a Git lock or unrecognized
paths, inspect and resolve their ownership and state before retrying.

Keep `.deploy/releases`, `.deploy/resolved` and `refs/deploy-backups/` for
recovery. Retain the active and last-known-good releases, every runtime
referenced by a retained recovery record, and the separately retained
pre-incident runtime. A saved relative venv symlink is interpreted at its
original location in the checkout. Only review inactive, unreferenced releases
for cleanup while holding an exclusive flock on the checkout directory and
with no pending transaction.

## Verification record

The Python 3.11 cross-platform uv check above resolved and installed 14
binary-wheel distributions for `aarch64-manylinux_2_28`. This verifies
wheel availability, including PTB 22.8, python-dotenv 1.2.4 and httpx 0.28.1.
Pi resource use, real systemd/sudo behavior and operator Telegram responses
require a separately approved Pi rollout. Keep
[telegram-ai-bot #144](https://github.com/k11tos/telegram-ai-bot/issues/144) and
[home_service #22](https://github.com/k11tos/home_service/issues/22) open for
their respective live acceptance gates.

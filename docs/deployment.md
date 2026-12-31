# Telegram bot deployment on Raspberry Pi

Use the **Deploy** workflow’s manual dispatch from a reviewed ref. Its workflow
commit supplies both deployment scripts. Set `approved_commit_sha` to the full
lowercase 40-character SHA of the reviewed and staged application commit. The
runner checks that the selected branch tip exactly matches that SHA before
connecting to Tailscale or SSH. It records both full SHAs and passes the approved
application SHA to the Pi, which checks the remote before staging and again
before cutover. If the branch moves, review and stage the new tip before
dispatching again.

## Prerequisites

- Obtain operator approval for a real cutover, any subsequent manual recovery, and
  a normal Telegram command check. Verify the unit inventory privately. The
  reviewed unit is `telegram-bot.service`, with the checkout as WorkingDirectory.
  ExecStart must directly run `bot.py` using the checkout's `.venv/bin/python`,
  `python3` or the matching version-specific executable. Use a generic alias
  for migration from 3.11 to 3.14. A unit pinned to `python3.11` fails before
  downtime. The deployer checks the configured command through unprivileged
  `busctl` and matches the running `/proc/MainPID/exe` inode against the expected
  executable before accepting the active instance. Use the same account for
  deployment and the service so the executable is inspectable. The deployment
  aborts if it cannot prove that identity.
- Use a clean, deploy-user-owned Git checkout with noninteractive access to
  `origin`, host Python 3.11, uv on PATH or in `~/.local/bin`, Bash, GNU tar, and
  systemd's `busctl` with JSON support. Keep Debian's host Python for
  `scripts/deploy.sh` and the transaction helper. The application virtualenv is
  built from the verified CPython 3.14.11 installation described below. Keep other Git, package and unit edits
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

Keep disk space for the interpreter, live and staged virtualenvs, staged source,
wheel cache and retained backups. Run isolated staging while the current service is
running and record free space, available RAM, swap and the stage footprint.
uv uses wheels only, at most two concurrent downloads and one installer worker.
Missing compatible wheels and resolve or install timeouts abort during staging.

### Provision the private application interpreter

Use the reviewed Python Build Standalone **20261215** release on native Linux
ARM64 Debian Bookworm with glibc 2.36. Download the official
`cpython-3.14.11+20261215-aarch64-unknown-linux-gnu-install_only.tar.gz`
release asset into a private workspace. Verify the archive before extraction.
If the official asset or a checksum differs, stop and record the discrepancy.
Use a dedicated Telegram bot installation under the service account.

```bash
set -euo pipefail
umask 077
archive='/private/path/cpython-3.14.11+20261215-aarch64-unknown-linux-gnu-install_only.tar.gz'
runtime_root="$HOME/.local/share/telegram-ai-bot/runtime"
prefix="$runtime_root/cpython-3.14.11-20261215"
test "$(uname -m)" = aarch64
test "$(getconf GNU_LIBC_VERSION)" = 'glibc 2.36'
printf '%s  %s\n' 5426f31ae33f3ace9fed4fea4a381ba8d2592792778933de9e44ca20e2a1805c "$archive" |
  sha256sum --check
mkdir -p -m 700 "$runtime_root"
test ! -e "$prefix"
unpack=$(mktemp -d "$runtime_root/.provision.XXXXXX")
tar -xf "$archive" --strip-components=1 -C "$unpack"
(
  cd "$unpack"
  sha256sum --check <<'CHECKSUMS'
cc9a7e89fa9f3b807638b25f6bee0ca227136f26f5ee1c96a9af385c091fc4c9  bin/python3.14
b3238a8a55ff99dba17ed8d4fddcadb631dd1c1403de96a38b3812ef0855d525  lib/libpython3.14.so.1.0
CHECKSUMS
)
chmod -R a-w "$unpack"
mv -T --no-clobber "$unpack" "$prefix"
test ! -e "$unpack"
```

Use that default location for manual dispatch. For an alternate private Telegram
runtime location in a direct invocation, set `APP_PYTHON` to its absolute
`bin/python3.14` path. The helper verifies the executable and libpython hashes, the file that provides
the running CPython code, GIL, ABI, exact final version, SQLite, base prefix and
read-only layout before staging. Virtualenv validation separately checks the resolved executable. Interpreter
provisioning is an operator step. The deployment uses only the pre-provisioned
interpreter. Keep the prior runtime, including the existing 3.11 interpreter.

### Stage and review the production resolution

Create a clean clone in a private workspace on the target ABI. Use the reviewed
bundle from the [cutover procedure](#approved-manual-cutover).

```bash
umask 077
stage_root=$(mktemp -d "$HOME/telegram-stage.XXXXXX")
git clone --branch main '<reviewed repository URL>' "$stage_root/source"
test "$(git -C "$stage_root/source" rev-parse HEAD)" = "$target_sha"
STAGE_REPO="$stage_root/source" BRANCH=main COMMIT_SHA="$target_sha" \
  bash "$bundle/scripts/deploy.sh" --stage-only
```

Leave `APP_DIR` unset for staging. The helper uses a disposable sibling
directory for the extracted source, dependencies and cache. It reads the clean
staging checkout and the remote tip, and runs an offline import smoke check.
It reports the exact staged SHA, runtime identity, installed versions,
`APP_DEPENDENCIES_SHA256`, allocated disk and peak child RSS. The digest covers
the runtime identity and the complete binary-only dependency lock with approved
distribution hashes. Every installed wheel must match a hash in the lock.
Review and record the stage result and run the full synthetic suite on both
interpreters before approving that digest. The ARM64 PR job exercises staging
on the same OS ABI. The Pi run on the merged SHA is a separate acceptance gate.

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
approved_digest='<reviewed APP_DEPENDENCIES_SHA256 from staging>'
bundle=$(mktemp -d "$HOME/telegram-deploy.XXXXXX")
git archive "$script_sha" scripts/deploy.sh scripts/deploy_transaction.py |
  tar -xf - -C "$bundle"
bash -n "$bundle/scripts/deploy.sh"
APP_DIR="$PWD" BRANCH=main SERVICE_NAME=telegram-bot COMMIT_SHA="$target_sha" \
  APP_DEPENDENCIES_SHA256="$approved_digest" bash "$bundle/scripts/deploy.sh"
```

For workflow dispatch, supply `target_sha` in `approved_commit_sha` and
`approved_digest` in `app_dependencies_sha256`. Source approval applies to the
exact commit, even when successive commits have identical requirements. A
missing or different dependency digest aborts before systemd stops the bot.
Staging uses the target's `requirements.txt`, including pytest as a direct
requirement.
CI also resolves `requirements-dev.txt`. Staged application imports use synthetic
local state and block network and subprocess access. The bot keeps running
while staging takes place.

The deployer takes an exclusive lock on the checkout directory. A verified
release retains `resolved.txt`, `requirements.lock`, `runtime.json` and
`verified.json`. The lock is cached under a name containing the source SHA,
runtime build and approved digest. Retain historical `<sha>.txt` version
manifests with the prior releases. A same-revision deployment skips only if
the clean source, active release symlink, runtime and approved dependency
evidence, metadata and file order, and verified running executable and service
instance all match. With watchdog enabled it also checks freshness
and advancement relative to the recorded heartbeat baseline.

Cutover stops and starts only the configured bot. A new invocation with enabled
watchdog must receive an advancing monotonic watchdog timestamp within the
effective watchdog window plus a short sampling allowance. PID and restart count
must stay stable. With watchdog disabled, the result reports startup verification.
Observe the actual runtime and effective metadata again after cutover. Sample
MainPID, NRestarts and the received watchdog timestamp for at least two complete
watchdog windows. Check for a stable PID, no restarts, advancing timestamps and
no pending transaction. Confirm normal `/version` and `/health` with the
operator after separate approval. Avoid API probes, duplicate polling
consumers, notification claims, raw journals, process arguments and environment
dumps in deployment evidence.

Before cutover, use the actual service configuration privately to locate
`LOCAL_DATA_DIR` and the configuration backup sources. Take a private copy of
`bot_state.json` by reading one complete file, since the bot publishes writes
with atomic replacement. Parse the copy with 3.11, verify its expected state
structure and record a digest and backup permissions privately. Retain an
access-restricted configuration backup and validate its integrity before
cutover. Verify continuity of sessions and settings against the snapshot after
cutover, accounting for legitimate live writes. Keep state data, configuration
contents and backup digests within the operator's private records.

## Recovery and retention

Exit **1** means deployment failed before cutover or the prior release was
restored and verified. Exit **2** means an interruption or pending recovery.
A forced kill may yield the operating system’s signal exit status. Always check
the private journal when outcome is uncertain. Recovery restores the prior
source ref, exact physical or symlink `.venv` entry, previous package inventory
and metadata, then starts the prior bot and verifies the previous executable,
recorded policy and heartbeat if enabled. Recovery uses the retained host helper
and old virtualenv independently of CPython 3.14 or a dependency approval. If the transaction added `90-deploy-runtime-env.conf`,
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

Use the PR's native ARM64 and AMD64 logs for the runtime, exact checkout SHA,
resolved wheel inventories, pytest results and warning details. Record isolated
Pi staging, live resource headroom, backup integrity and operational verification
under [telegram-ai-bot #146](https://github.com/k11tos/telegram-ai-bot/issues/146).

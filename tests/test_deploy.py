import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import site
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
PINS = "httpx==0.28.1\npython-dotenv==1.2.4\npython-telegram-bot==22.8\n"
INVENTORY = PINS + "httpcore==1.0.9\n"
SECRET = "synthetic-secret-must-not-appear"
RUNTIME = {"version": "fixture"}
LOCK = b"synthetic wheel lock\n"
APPROVED = hashlib.sha256(b'{"version":"fixture"}\n' + LOCK).hexdigest()

FAKE = r'''
import json
import os
from pathlib import Path
import subprocess
import sys
import time

test = Path(os.environ["DEPLOY_TEST"])
app = test / "app"
unit = "telegram-bot.service"
drop = test / "systemd" / (unit + ".d") / "90-deploy-runtime-env.conf"
legacy = drop.with_name("10-deploy-runtime-env.conf")
alert_drop = drop.with_name("70-health-alerts.conf")
alert_env = test / "private-health-alerts.env"
metadata = app / ".deploy-runtime.env"
args = sys.argv[1:]
program = Path(sys.argv[0]).name
config = json.loads((test / "config").read_text())
store = test / "service"
state = json.loads(store.read_text())

def event(message):
    with (test / "events").open("a") as stream:
        stream.write(message + "\n")

def fail():
    print("synthetic-secret-must-not-appear", file=sys.stderr)
    sys.exit(1)

if program != "uv" and config.get("stage_only"):
    event("unexpected live access")
    fail()

if program == "sudo":
    assert args[:2] == ["-n", "-k"]
    policy = config.get("sudo", "")
    entry = "Sudoers entry:" + (" /etc/sudoers" if policy.endswith("-named") else "")
    if args[2:] == ["-ll"]:
        print("Matching Defaults entries for fixture on mock:")
        print("    env_reset, verifypw=all\n")
        if config.get("sudo") == "scoped-default":
            print("Runas and Command-specific defaults for fixture:")
        print("User fixture may run the following commands on mock:")
        print(f"\n{entry}\n    RunAsUsers: ALL\n    Commands:\n\tALL")
        print(f"\n{entry}\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:")
        if config.get("sudo") == "ambiguous":
            print("\t/usr/bin/systemctl ^start .*")
        else:
            print("\tALL")
            if config.get("sudo") == "rollback-passwd":
                print(f"\n{entry}\n    RunAsUsers: root\n    Commands:\n\t/usr/bin/rm *")
            if config.get("sudo") == "cached-passwd":
                print(f"\n{entry}\n    RunAsUsers: root\n    Commands:\n\t/usr/bin/systemctl start *")
        sys.exit()
    listing = args[2] == "-ll"
    command = args[6:] if listing else args[5:]
    assert args[3:6] == ["-u", "root", "--"] if listing else args[2:5] == ["-u", "root", "--"]
    if listing:
        if config.get("sudo") == "denied" and command[1] == "start":
            fail()
        exact = " ".join(command)
        if not policy.startswith("modern"):
            print("/usr/bin/" + exact)
        else:
            print(f"{entry}\n    RunAsUsers: root")
            if policy != "modern-passwd-named":
                print("    Options: !authenticate")
            print("    Commands:")
            print("\t/usr/bin/" + exact)
            print("    Matched: /usr/bin/" + exact)
        sys.exit()
    assert command[0] in {"systemctl", "rm", "install", "mkdir"}
    os.execvp(command[0], command)

if program == "uv":
    assert os.environ["UV_CONCURRENT_DOWNLOADS"] == "2"
    assert os.environ["UV_CONCURRENT_INSTALLS"] == "1"
    assert "--no-config" in args and "--no-python-downloads" in args
    if "venv" in args:
        env = Path(args[-1])
        (env / "bin").mkdir(parents=True)
        python = Path(os.environ["FIXTURE_PYTHON"])
        assert Path(args[args.index("--python") + 1]) == python
        (env / "bin/python").symlink_to(python)
        (env / "bin/python3").symlink_to("python")
        version = os.environ["FIXTURE_MINOR"]
        (env / "bin" / ("python" + version)).symlink_to("python")
        (env / "pyvenv.cfg").write_text(
            f"home = {python.parent}\ninclude-system-site-packages = false\n"
        )
        packages = env / f"lib/python{version}/site-packages"
        packages.mkdir(parents=True)
        (packages / "fixture.pth").write_text(os.environ["FIXTURE_SITE"] + "\n")
        sys.exit()
    env = Path(args[args.index("--python") + 1]).parent.parent
    if "compile" in args:
        assert {"--only-binary", "--generate-hashes"} <= set(args)
        req = Path(args[-1])
        assert req.name == "requirements.txt" and req.parent.name == "source"
        assert not (req.parent / ".env").exists()
        assert not (req.parent / "data").exists()
        print(os.environ["FIXTURE_LOCK"], end="")
    elif "freeze" in args:
        print((env / "inventory").read_text(), end="")
    elif "check" in args:
        if "broken" in (env / "inventory").read_text():
            fail()
    elif "--dry-run" in args:
        assert {"--offline", "--no-index", "--no-cache"} <= set(args)
        if "1.2.4" not in (env / "inventory").read_text():
            fail()
    else:
        event("install")
        assert {"--only-binary", "--require-hashes"} <= set(args)
        assert Path(args[args.index("-r") + 1]).read_text() == os.environ["FIXTURE_LOCK"]
        if config.get("move_branch"):
            subprocess.run(["git", "update-ref", "refs/heads/main", "HEAD^"],
                           cwd=test / "origin", check=True)
        if config.get("wheel_failure"):
            fail()
        package_set = os.environ["FIXTURE_INVENTORY"]
        if config.get("bad_pin"):
            package_set = package_set.replace("==1.2.4", "==1.2.2")
        (env / "inventory").write_text(package_set)
    sys.exit()

if program == "busctl":
    assert args[:-1] == [
        "--system", "--json=short", "get-property", "org.freedesktop.systemd1",
        "/org/freedesktop/systemd1/unit/telegram_2dbot_2eservice", "org.freedesktop.systemd1.Service",
    ]
    if args[-1] == "UnsetEnvironment":
        print(json.dumps({"type": "as", "data": config.get("unset_environment", [])}))
    else:
        assert args[-1] == "ExecStart"
        interpreter = str(app / ".venv/bin/python")
        argv = [interpreter, "-u", str(app / "bot.py")]
        if config.get("exec_start") == "system-python":
            interpreter = "/usr/bin/python3.11"
            argv[0] = interpreter
        if config.get("exec_start") == "different-interpreter":
            interpreter = str(app / ".venv/bin/python3.11")
            argv[0] = interpreter
        if config.get("exec_start") == "different-script":
            argv[-1] = "synthetic-secret-must-not-appear"
        command = [interpreter, argv, False, 0, 0, 0, 0, 0, 0, 0]
        print(json.dumps({"type": "a(sasbttttuii)", "data": [command]}))
    sys.exit()

assert program == "systemctl"
action = args[0]
if action == "show":
    assert args[-1] == unit
    fields = args[2].split("=", 1)[1].split(",")
    values = {
        "Id": unit, "LoadState": "loaded", "ActiveState": "active" if state["pid"] else "inactive",
        "SubState": "running" if state["pid"] else "dead", "Result": "success",
        "MainPID": state["pid"], "NRestarts": 0, "Type": "simple", "NotifyAccess": "main",
        "InvocationID": f'{state["starts"] + 1:032x}' if state["pid"] else "",
        "ExecMainStartTimestampMonotonic": state["begin"],
        "WatchdogUSec": config.get("watchdog", "0"),
        "WatchdogTimestampMonotonic": state["tick"],
        "Restart": "on-failure", "RestartUSec": "30s", "StartLimitIntervalUSec": "15min",
        "StartLimitBurst": 3, "User": "", "WorkingDirectory": app, "NeedDaemonReload": "no",
        "EnvironmentFiles": [],
        "DropInPaths": " ".join(str(path) for path in sorted(drop.parent.glob("*.conf"))),
    }
    for entry, env_file in [(legacy, metadata), (alert_drop, alert_env), (drop, metadata)]:
        if entry.exists():
            values["EnvironmentFiles"].append(f"{env_file} (ignore_errors=no)")
    if config.get("later_env"):
        values["EnvironmentFiles"].append(f'{app / ".other"} (ignore_errors=no)')
    if state["starts"] == 1 and state["pid"]:
        behavior = config.get("behavior")
        if behavior == "unstable":
            values["NRestarts"] = state["shows"]
        if behavior == "inactive":
            values.update(ActiveState="inactive", SubState="dead")
        state["shows"] += 1
    if state["pid"] and config.get("watchdog", "0") != "0":
        if config.get("behavior") != "stagnant" or state["starts"] != 1:
            state["tick"] = time.monotonic_ns() // 1000
            values["WatchdogTimestampMonotonic"] = state["tick"]
    store.write_text(json.dumps(state))
    for field in fields:
        if field == "EnvironmentFiles":
            for value in values[field]:
                print(f"{field}={value}")
        else:
            print(f"{field}={values[field]}")
    sys.exit()

assert action == "daemon-reload" or args[1:] == [unit]
event(action)
if action == "stop":
    state["pid"] = 0
elif action == "start":
    state["starts"] += 1
    candidate = (app / ".venv/bin/python").samefile(os.environ["FIXTURE_PYTHON"])
    if candidate and state["starts"] == 1 and config.get("wrong_pid_on_start"):
        candidate = False
    pid = config["candidate_pid"] if candidate else config["prior_pid"]
    state.update(pid=pid, shows=0, begin=time.monotonic_ns() // 1000)
    # Simulate the service manager's access to the private alert environment.
    # The deploy account and these fixture commands never open that file.
    identity = {}
    if legacy.exists():
        identity.update(line.split("=", 1) for line in metadata.read_text().splitlines())
    if alert_drop.exists():
        identity.update(APP_VERSION="alert-value", COMMIT_SHA="alert-value", GIT_COMMIT_SHA="alert-value")
        state["alerts_enabled"] = True
    if drop.exists():
        identity.update(line.split("=", 1) for line in metadata.read_text().splitlines())
    state["identity"] = identity
store.write_text(json.dumps(state))
if action == "start":
    if config.get("interrupt") and state["starts"] == 1:
        os.kill(os.getppid(), 15)
    if (config.get("behavior") == "start-fails" and state["starts"] == 1
            or config.get("restore_fails") and state["starts"] == 2):
        fail()
'''


class Lab:
    def __init__(self, path, host, candidate, processes):
        self.root = path
        self.host = host
        self.candidate = candidate
        self.processes = processes
        self.minor = subprocess.check_output(
            [candidate, "-c", "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"],
            text=True,
        ).strip()
        self.app = path / "app"
        repo = path / "origin"
        repo.mkdir()
        self.git(repo, "init", "-b", "main")
        (repo / ".gitignore").write_text(".env\nlocal.txt\n")
        (repo / "bot.py").write_text(
            "import os\n"
            "assert 'BOT_TOKEN' not in os.environ\n"
            "AI_GATEWAY_CHAT_PATH = '/chat'\n"
            "AI_GATEWAY_STREAM_PATH = '/generate_stream'\n"
            "def main(): pass\n"
        )
        (repo / "requirements.txt").write_text(PINS)
        (repo / "polling_watchdog.py").touch()
        self.git(repo, "add", ".")
        self.git(repo, "commit", "-m", "prior")
        self.prior = self.git(repo, "rev-parse", "HEAD")
        self.git(path, "clone", str(repo), str(self.app))
        (repo / "feature.py").write_text("# candidate\n")
        (repo / ".python-version").write_text("3.14.11\n")
        self.git(repo, "add", "feature.py", ".python-version")
        self.git(repo, "commit", "-m", "candidate")
        self.target = self.git(repo, "rev-parse", "HEAD")

        self.old_runtime = self.app / ".venv"
        (self.old_runtime / "bin").mkdir(parents=True)
        (self.old_runtime / "bin/python").symlink_to(host)
        (self.old_runtime / "inventory").write_text(INVENTORY.replace("==1.2.4", "==1.2.2"))
        self.metadata = self.app / ".deploy-runtime.env"
        self.metadata.write_text(f"APP_VERSION=legacy\nCOMMIT_SHA={self.prior}\n")
        self.original_metadata = self.metadata.read_bytes()
        (self.app / ".env").write_text(f"BOT_TOKEN={SECRET}")
        (self.app / "data").mkdir()
        (self.app / "data/file").write_text(SECRET)
        (self.app / ".last_deploy_commit").write_text(self.prior)

        self.drop = path / "systemd/telegram-bot.service.d/90-deploy-runtime-env.conf"
        self.drop.parent.mkdir(parents=True)
        self.drop.write_text(f"[Service]\nEnvironmentFile={self.metadata}\n")
        self.legacy_drop = self.drop.with_name("10-deploy-runtime-env.conf")
        self.legacy_drop.write_bytes(self.drop.read_bytes())
        self.alert_env = path / "private-health-alerts.env"
        self.alert_env.write_text(f"HEALTH_ALERT_CALLBACKS=1\nPRIVATE={SECRET}\n")
        self.alert_env.chmod(0)
        self.alert_drop = self.drop.with_name("70-health-alerts.conf")
        self.alert_content = f"[Service]\nEnvironmentFile={self.alert_env}\n"
        self.alert_drop.write_text(self.alert_content)
        for name in ("20-hardening.conf", "60-polling-watchdog.conf"):
            (self.drop.parent / name).write_text(name)
        self.config = path / "config"
        (path / "service").write_text(json.dumps({"pid": processes["prior"].pid, "starts": 0, "shows": 0, "tick": 0, "begin": 1}))
        (path / "events").touch()
        fake_bin = path / "bin"
        fake_bin.mkdir()
        mock = fake_bin / "tool"
        mock.write_text(f"#!{os.sys.executable}\n" + FAKE)
        mock.chmod(0o700)
        for command in ("uv", "sudo", "systemctl", "busctl"):
            (fake_bin / command).symlink_to(mock)
        (fake_bin / "python3.11").symlink_to(host)
        shutil.copyfile(ROOT / "scripts/deploy.sh", path / "deploy.sh")
        helper = (ROOT / "scripts/deploy_transaction.py").read_text()
        # Exercise venv and MainPID checks against real executables. The fixture
        # substitutes provisioning of the production ARM64 build.
        helper = helper.replace("def approved_runtime():", "def production_runtime():", 1)
        fixture_runtime = f"""
def approved_runtime():
    executable = Path({str(candidate)!r})
    require(executable.is_file() and not (Path({str(path)!r}) / "runtime-unavailable").exists(),
            "Fixture runtime unavailable")
    return executable, {RUNTIME!r}

"""
        helper = helper.replace("def resolution_digest(", fixture_runtime + "def resolution_digest(", 1)
        (path / "deploy_transaction.py").write_text(helper.replace(
            'SYSTEMD = Path("/etc/systemd/system")', f"SYSTEMD = Path({str(path / 'systemd')!r})",
        ))

    @staticmethod
    def git(cwd, *args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
            cwd=cwd, text=True, stderr=subprocess.DEVNULL,
        ).strip()

    @property
    def events(self):
        return (self.root / "events").read_text().splitlines()

    @property
    def pending(self):
        return self.app / ".deploy/pending"

    def run(self, *args, sha=None, digest=APPROVED, stage_repo=None, **config):
        self.config.write_text(json.dumps({
            **config, "prior_pid": self.processes["prior"].pid,
            "candidate_pid": self.processes["candidate"].pid,
        }))
        checkout = {"STAGE_REPO": str(stage_repo)} if stage_repo else {"APP_DIR": str(self.app)}
        if digest is not None:
            checkout["APP_DEPENDENCIES_SHA256"] = digest
        result = subprocess.run(
            ["bash", str(self.root / "deploy.sh"), *args], capture_output=True, text=True, timeout=30,
            env={"PATH": f"{self.root / 'bin'}:{os.defpath}", "HOME": str(self.root),
                 "DEPLOY_TEST": str(self.root), "FIXTURE_PYTHON": str(self.candidate),
                 "FIXTURE_MINOR": self.minor, "FIXTURE_LOCK": LOCK.decode(), **checkout,
                 "FIXTURE_INVENTORY": INVENTORY,
                 "FIXTURE_SITE": "\n".join(site.getsitepackages()),
                 "COMMIT_SHA": sha or self.target, "STARTUP_WAIT_SECONDS": "0", "BOT_TOKEN": SECRET},
        )
        assert SECRET not in result.stdout + result.stderr
        return result

    def assert_data(self):
        assert (self.app / ".env").read_text() == f"BOT_TOKEN={SECRET}"
        assert (self.app / "data/file").read_text() == SECRET
        assert (self.app / ".last_deploy_commit").read_text() == self.prior
        for name in ("20-hardening.conf", "60-polling-watchdog.conf"):
            assert (self.drop.parent / name).read_text() == name
        assert self.alert_drop.read_text() == self.alert_content
        assert self.alert_env.stat().st_mode & 0o777 == 0
        assert self.legacy_drop.read_text() == f"[Service]\nEnvironmentFile={self.metadata}\n"


@pytest.fixture(scope="session")
def deployment_interpreters(tmp_path_factory):
    host = Path(os.environ.get("TEST_HOST_PYTHON") or shutil.which("python3.11") or sys.executable).resolve()
    subprocess.run([host, "-c", "import sys; assert sys.version_info[:2] == (3, 11)"], check=True)
    configured = os.environ.get("TEST_APP_PYTHON")
    if configured:
        return host, Path(configured).resolve(strict=True)
    # The offline fixture needs a different inode even on a 3.11-only host.
    root = tmp_path_factory.mktemp("fixture-interpreter")
    (root / "lib").symlink_to(host.parent.parent / "lib", target_is_directory=True)
    (root / "bin").mkdir()
    candidate = root / "bin" / host.name
    shutil.copy2(host, candidate)
    return host, candidate


@pytest.fixture
def lab(tmp_path, deployment_interpreters):
    host, candidate = deployment_interpreters
    processes = {}
    try:
        for role, executable in (("prior", host), ("candidate", candidate), ("extra", candidate)):
            process = subprocess.Popen(
                [executable, "-I", "-B", "-c", "import time; print('ready', flush=True); time.sleep(300)"],
                stdout=subprocess.PIPE,
            )
            processes[role] = process
            assert process.stdout.readline() == b"ready\n"
        yield Lab(tmp_path, host, candidate, processes)
    finally:
        for process in processes.values():
            process.terminate()
            process.communicate(timeout=5)


@pytest.mark.parametrize("policy", ["modern", "modern-named", "legacy-named"])
def test_clean_deploy_and_verified_no_restart(lab, policy):
    result = lab.run(watchdog="3min", sudo=policy)
    assert result.returncode == 0, result.stdout
    assert "received watchdog heartbeat" in result.stdout
    assert lab.events == ["install", "stop", "start"]
    assert lab.git(lab.app, "rev-parse", "HEAD") == lab.target
    assert lab.metadata.read_text() == (f"APP_VERSION=main-{lab.target[:12]}\nCOMMIT_SHA={lab.target}\n"
                                        f"GIT_COMMIT_SHA={lab.target}\n")
    release = lab.old_runtime.resolve().parent
    assert (release / "verified.json").exists()
    assert (release / "previous-venv/bin/python").exists()
    assert not (release / "previous-venv/bin/pip").exists()
    assert (release / "resolved.txt").read_text() == "".join(sorted(INVENTORY.splitlines(keepends=True)))
    assert not lab.pending.exists()
    lab.assert_data()

    result = lab.run(watchdog="3min")
    assert result.returncode == 0, result.stdout
    assert "No restart" in result.stdout
    assert lab.events == ["install", "stop", "start"]


@pytest.mark.parametrize("drift", ["transitive", "metadata", "instance"])
def test_same_revision_drift_replays_verified_versions(lab, drift):
    assert lab.run().returncode == 0
    original = lab.old_runtime.resolve()
    if drift == "transitive":
        (original / "inventory").write_text(INVENTORY.replace("httpcore==1.0.9", "httpcore==1.0.8"))
    elif drift == "metadata":
        lab.metadata.write_text(lab.original_metadata.decode())
    else:
        state_path = lab.root / "service"
        state = json.loads(state_path.read_text())
        state["pid"] = lab.processes["extra"].pid
        state_path.write_text(json.dumps(state))
    result = lab.run()
    assert result.returncode == 0, result.stdout
    assert lab.events == ["install", "stop", "start", "install", "stop", "start"]
    assert lab.old_runtime.resolve() != original
    assert original.is_dir()


@pytest.mark.parametrize("failure", ["wrong-sha", "dirty", "locked", "ignored", "hidden", "unsafe"])
def test_preflight_rejects_unsafe_source_without_downtime(lab, failure):
    sha = lab.target
    if failure == "wrong-sha":
        sha = lab.prior
    elif failure == "dirty":
        (lab.app / "bot.py").write_text(SECRET)
    elif failure == "ignored":
        (lab.app / ".git/info/exclude").write_text("feature.py\n")
        (lab.app / "feature.py").write_text(SECRET)
    elif failure == "hidden":
        lab.git(lab.app, "update-index", "--assume-unchanged", "bot.py")
    elif failure == "unsafe":
        (lab.app / ".deploy").symlink_to(lab.root)
    fd = os.open(lab.app, os.O_DIRECTORY)
    try:
        if failure == "locked":
            fcntl.flock(fd, fcntl.LOCK_EX)
        assert lab.run(sha=sha).returncode == 1
    finally:
        os.close(fd)
    assert lab.events == []
    lab.assert_data()


@pytest.mark.parametrize("failure", ["wheel_failure", "bad_pin"])
def test_staging_failure_keeps_live_service(lab, failure):
    result = lab.run(**{failure: True})
    assert result.returncode == 1, result.stdout
    assert lab.events == ["install"]
    assert not lab.pending.exists()
    assert not lab.old_runtime.is_symlink()
    assert lab.metadata.read_bytes() == lab.original_metadata
    lab.assert_data()


@pytest.mark.parametrize("policy", ["denied", "cached-passwd", "rollback-passwd", "ambiguous", "scoped-default", "modern-passwd-named"])
def test_command_scoped_passwordless_preflight(lab, policy):
    original = lab.drop.read_bytes()
    lab.drop.unlink()
    result = lab.run(sudo=policy)
    assert result.returncode == 1, result.stdout
    assert "passwordless sudo" in result.stdout
    assert lab.events == ["install"]
    assert not lab.drop.exists()
    assert not lab.pending.exists()
    assert lab.metadata.read_bytes() == lab.original_metadata
    assert original.startswith(b"[Service]")


def test_watchdog_disabled_first_install(lab):
    default = lab.drop.read_bytes()
    lab.drop.unlink()
    result = lab.run()
    assert result.returncode == 0, result.stdout
    assert "startup verification" in result.stdout
    assert lab.events == ["install", "stop", "daemon-reload", "start"]
    assert lab.drop.read_bytes() == default
    lab.assert_data()


@pytest.mark.parametrize("behavior", ["start-fails", "inactive", "unstable", "stagnant"])
def test_failed_activation_restores_exact_symlink_and_metadata(lab, behavior):
    previous_runtime = lab.app / "retained-venv"
    lab.old_runtime.rename(previous_runtime)
    lab.old_runtime.symlink_to(previous_runtime.name, target_is_directory=True)
    original_inode = lab.old_runtime.lstat().st_ino
    original_dropin = lab.drop.read_bytes()
    lab.drop.unlink()
    result = lab.run(behavior=behavior, watchdog="1000")
    assert result.returncode == 1, result.stdout
    assert "restored with received watchdog heartbeat" in result.stdout
    if behavior == "stagnant":
        assert "No received watchdog heartbeat" in result.stdout
    assert lab.events == ["install", "stop", "daemon-reload", "start", "stop", "daemon-reload", "start"]
    assert not lab.pending.exists()
    assert lab.git(lab.app, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert lab.git(lab.app, "rev-parse", "HEAD") == lab.prior
    assert lab.old_runtime.readlink() == Path(previous_runtime.name)
    assert lab.old_runtime.lstat().st_ino == original_inode
    assert lab.metadata.read_bytes() == lab.original_metadata
    assert not lab.drop.exists()
    assert original_dropin.startswith(b"[Service]")
    lab.assert_data()


@pytest.mark.parametrize("failure", ["rollback-fails", "interruption"])
def test_pending_transaction_fences_deploy_and_can_recover(lab, failure):
    original_inode = lab.old_runtime.stat().st_ino
    config = ({"behavior": "start-fails", "restore_fails": True} if failure == "rollback-fails"
              else {"interrupt": True})
    result = lab.run(**config)
    assert result.returncode == 2, (result.stdout, result.stderr)
    assert lab.pending.is_file()
    release = lab.app / ".deploy/releases" / lab.pending.read_text().strip()
    assert (release / "previous.json").is_file()
    events = lab.events
    assert lab.run().returncode == 2
    assert lab.events == events
    (lab.root / "runtime-unavailable").touch()
    previous_path = release / "previous.json"
    if failure == "interruption":
        previous = json.loads(previous_path.read_text())
        del previous["executable"]
        previous_path.write_text(json.dumps(previous))
    recovered = lab.run("--recover", digest=None)
    assert recovered.returncode == 0, recovered.stdout
    assert not lab.pending.exists()
    assert lab.old_runtime.stat().st_ino == original_inode
    assert lab.metadata.read_bytes() == lab.original_metadata
    lab.assert_data()


def test_operator_can_roll_back_current_verified_release(lab):
    assert lab.run().returncode == 0
    release = lab.old_runtime.resolve().parent
    assert lab.run("--rollback", "0" * 40 + ".aaaaaaaa").returncode == 1
    (lab.root / "runtime-unavailable").touch()
    result = lab.run("--rollback", release.name, digest=None)
    assert result.returncode == 0, result.stdout
    assert not lab.pending.exists()
    assert not lab.old_runtime.is_symlink()
    assert (release / "venv").is_dir()
    assert lab.metadata.read_bytes() == lab.original_metadata
    assert lab.events == ["install", "stop", "start", "stop", "start"]


def test_later_environment_file_blocks_cutover(lab):
    result = lab.run(later_env=True)
    assert result.returncode == 1, result.stdout
    assert "final effective EnvironmentFile" in result.stdout
    assert lab.events == []


def test_remote_branch_moves_during_staging(lab):
    result = lab.run(move_branch=True)
    assert result.returncode == 1, result.stdout
    assert "Branch tip differs" in result.stdout
    assert lab.events == ["install"]
    assert lab.git(lab.app, "rev-parse", "HEAD") == lab.prior


def test_migrates_behind_unreadable_health_alert_environment_and_skips_next_run(lab):
    lab.drop.unlink()
    result = lab.run(unset_environment=["UNRELATED=value"])
    assert result.returncode == 0, result.stdout
    assert lab.events == ["install", "stop", "daemon-reload", "start"]
    service = json.loads((lab.root / "service").read_text())
    assert service["alerts_enabled"]
    assert service["identity"] == {
        "APP_VERSION": f"main-{lab.target[:12]}",
        "COMMIT_SHA": lab.target,
        "GIT_COMMIT_SHA": lab.target,
    }
    release = lab.old_runtime.resolve().parent
    evidence = json.loads((release / "verified.json").read_text())
    assert evidence["environment_files"] == [
        f"{lab.metadata} (ignore_errors=no)",
        f"{lab.alert_env} (ignore_errors=no)",
        f"{lab.metadata} (ignore_errors=no)",
    ]
    skipped = lab.run()
    assert skipped.returncode == 0, skipped.stdout
    assert "No restart" in skipped.stdout
    assert lab.events == ["install", "stop", "daemon-reload", "start"]
    lab.assert_data()


def test_migration_rolls_back_if_another_environment_file_still_wins(lab):
    lab.drop.unlink()
    result = lab.run(later_env=True)
    assert result.returncode == 1, result.stdout
    assert "final effective EnvironmentFile" in result.stdout
    assert lab.events == ["install", "stop", "daemon-reload", "stop", "daemon-reload", "start"]
    assert not lab.drop.exists()
    assert lab.metadata.read_bytes() == lab.original_metadata
    assert lab.git(lab.app, "rev-parse", "HEAD") == lab.prior
    lab.assert_data()


@pytest.mark.parametrize("launcher", ["system-python", "different-script"])
def test_rejects_exec_start_that_does_not_launch_reviewed_bot(lab, launcher):
    result = lab.run(exec_start=launcher)
    assert result.returncode == 1, result.stdout
    assert "ExecStart must launch" in result.stdout
    assert lab.events == []
    assert not lab.pending.exists()


@pytest.mark.parametrize("entry", ["APP_VERSION", "COMMIT_SHA", f"GIT_COMMIT_SHA={SECRET}"])
def test_rejects_systemd_removal_of_version_metadata(lab, entry):
    result = lab.run(unset_environment=[entry])
    assert result.returncode == 1, result.stdout
    assert "UnsetEnvironment conflicts" in result.stdout
    assert lab.events == []


def test_rejects_configured_interpreter_that_points_outside_the_intended_runtime(lab):
    (lab.old_runtime / "bin/python3.11").symlink_to("/usr/bin/false")
    result = lab.run(exec_start="different-interpreter")
    assert result.returncode == 1, result.stdout
    assert "Configured interpreter does not match" in result.stdout
    assert lab.events == []


def test_stage_only_uses_separate_checkout_and_leaves_live_state_untouched(lab):
    stage_repo = lab.root / "stage"
    lab.git(lab.root, "clone", str(lab.root / "origin"), str(stage_repo))
    result = lab.run("--stage-only", stage_repo=stage_repo, digest=None, stage_only=True)
    assert result.returncode == 0, result.stdout
    assert f"APP_DEPENDENCIES_SHA256={APPROVED}" in result.stdout
    assert not (stage_repo / ".deploy").exists()
    assert not (stage_repo / ".venv").exists()
    assert not lab.app.joinpath(".deploy").exists()
    assert lab.events == ["install"]
    lab.assert_data()


def test_stage_only_rejects_live_checkout(lab):
    result = lab.run("--stage-only", stage_repo=lab.app, stage_only=True)
    assert result.returncode == 1
    assert "separate checkout" in result.stdout
    assert lab.events == []


@pytest.mark.parametrize("digest", [None, "invalid", "0" * 64])
def test_missing_or_wrong_digest_fails_before_install_or_stop(lab, digest):
    result = lab.run(digest=digest)
    assert result.returncode == 1
    assert "dependency" in result.stdout
    assert lab.events == []
    assert not lab.pending.exists()


def test_explicit_legacy_alias_is_rejected_before_stop(lab):
    (lab.old_runtime / "bin/python3.11").symlink_to("python")
    result = lab.run(exec_start="different-interpreter")
    assert result.returncode == 1
    assert "python3.11 launch alias" in result.stdout
    assert lab.events == []


def test_old_same_sha_evidence_does_not_skip_migration(lab):
    assert lab.run().returncode == 0
    release = lab.old_runtime.resolve().parent
    evidence = release / "verified.json"
    record = json.loads(evidence.read_text())
    del record["dependencies_sha256"]
    evidence.write_text(json.dumps(record))
    old_manifest = lab.app / ".deploy/resolved" / f"{lab.target}.txt"
    old_manifest.write_text("legacy manifest")
    assert lab.run().returncode == 0
    assert old_manifest.read_text() == "legacy manifest"
    assert lab.events == ["install", "stop", "start"] * 2


def test_same_sha_with_wrong_running_executable_fails_closed(lab):
    assert lab.run().returncode == 0
    service = lab.root / "service"
    state = json.loads(service.read_text())
    state["pid"] = lab.processes["prior"].pid
    service.write_text(json.dumps(state))
    result = lab.run()
    assert result.returncode == 1
    assert "Running MainPID executable differs" in result.stdout
    assert lab.events == ["install", "stop", "start"]


def test_wrong_mainpid_after_start_recovers_prior_executable(lab):
    result = lab.run(wrong_pid_on_start=True)
    assert result.returncode == 1, result.stdout
    assert "Running MainPID executable differs" in result.stdout
    assert "Prior source" in result.stdout
    assert lab.events == ["install", "stop", "start", "stop", "start"]
    assert not lab.pending.exists()

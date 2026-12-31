"""Private deployment transaction for the reviewed Telegram bot unit."""

import contextlib
import fcntl
import fnmatch
import hashlib
import json
import math
import os
from pathlib import Path
import pwd
import re
import resource
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time


UNIT = "telegram-bot.service"
SYSTEMD = Path("/etc/systemd/system")
DROPIN = "90-deploy-runtime-env.conf"
METADATA_KEYS = ("APP_VERSION", "COMMIT_SHA", "GIT_COMMIT_SHA")
SYSTEMD_BUS = "org.freedesktop.systemd1"
UNIT_OBJECT = "/org/freedesktop/systemd1/unit/telegram_2dbot_2eservice"
RUNTIME_ENV = ".deploy-runtime.env"
SHA = r"[0-9a-f]{40}"
SHA256 = r"[0-9a-f]{64}"
APP_VERSION = "3.14.11"
APP_BUILD = "20261215"
APP_ARCH = "aarch64"
APP_GLIBC = "glibc 2.36"
APP_ARCHIVE_SHA256 = "5426f31ae33f3ace9fed4fea4a381ba8d2592792778933de9e44ca20e2a1805c"
APP_EXE_SHA256 = "cc9a7e89fa9f3b807638b25f6bee0ca227136f26f5ee1c96a9af385c091fc4c9"
APP_LIB_SHA256 = "b3238a8a55ff99dba17ed8d4fddcadb631dd1c1403de96a38b3812ef0855d525"
PYTHON_ENV = {"PATH": os.defpath, "LC_ALL": "C", "PYTHON_DOTENV_DISABLED": "1"}
RELEASE_ID = SHA + r"\.[a-z0-9_]{8}"
SAFE_PATH = r"/[a-zA-Z0-9_./+-]+"
SUDO = ("sudo", "-n", "-k")
SUDO_ENTRY = r"Sudoers entry:(?: /[^\r\n]+)?"
POLICY = ("Type", "NotifyAccess", "WatchdogUSec", "Restart", "RestartUSec",
          "StartLimitIntervalUSec", "StartLimitBurst", "User", "WorkingDirectory")
INSTANCE = ("InvocationID", "MainPID", "NRestarts", "ExecMainStartTimestampMonotonic")
PROPERTIES = POLICY + INSTANCE + (
    "Id", "LoadState", "ActiveState", "SubState", "Result", "WatchdogTimestampMonotonic",
    "NeedDaemonReload", "EnvironmentFiles", "DropInPaths",
)


class DeployError(Exception):
    pass


class Interrupted(BaseException):
    pass


def log(message):
    print(f"[deploy] {message}", flush=True)


def require(condition, message):
    if not condition:
        raise DeployError(message)


def present(path):
    return os.path.lexists(path)


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write(path, content, mode=0o600):
    """Publish complete metadata and recovery records."""
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".deploy-write-", delete=False) as stream:
        temp = Path(stream.name)
        os.fchmod(stream.fileno(), mode)
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(path)
    sync_dir(path.parent)


def run(command, error, *, env=None, cwd=None, timeout=12, capture=False):
    try:
        return subprocess.run(
            command, env=env, cwd=cwd, timeout=timeout, check=True,
            stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise DeployError(error) from None


def sudo_listing(*args):
    result = subprocess.run(
        (*SUDO, "-ll", *args), env={**os.environ, "LC_ALL": "C"},
        stdin=subprocess.DEVNULL, capture_output=True, timeout=5, check=True,
    )
    if result.stderr:
        raise ValueError
    return result.stdout.decode().strip("\n")


def sudo_rule(block):
    fields, separator, commands = block.partition("\n    Commands:\n")
    if not separator or not all(line.startswith("\t") for line in commands.split("\n")):
        raise ValueError
    parsed = {}
    for line in fields.split("\n"):
        name, separator, value = line.removeprefix("    ").partition(": ")
        if not line.startswith("    ") or not separator or name in parsed:
            raise ValueError
        parsed[name] = value
    return parsed, [line[1:] for line in commands.split("\n")]


def passwordless(fields):
    options = fields.get("Options", "").split(", ")
    return options.count("!authenticate") == 1 and "authenticate" not in options


def matches_sudo(spec, executable, arguments):
    path, _, pattern = spec.removeprefix("!").partition(" ")
    if path == "ALL" and not pattern:
        return True
    if not re.fullmatch(SAFE_PATH, path) or path.endswith("/"):
        raise ValueError
    if path != executable:
        try:
            if not os.path.samefile(path, executable):
                return False
        except FileNotFoundError:
            if Path(path).name != Path(executable).name:
                return False
            raise ValueError from None
    if not pattern:
        return True
    if pattern == '""':
        return not arguments
    if pattern.startswith("^") or set(pattern) & set("[]\\") or not pattern.isascii():
        raise ValueError
    return fnmatch.fnmatchcase(arguments, pattern)


def legacy_passwordless(executable, arguments):
    # ai-gateway #120. Bookworm lists applicable local sudoers rules in order.
    sources = re.findall(
        r"^\s*sudoers\s*:\s*([^#\n]*)", Path("/etc/nsswitch.conf").read_text(), re.M,
    )
    if sources and [source.split() for source in sources] != [["files"]]:
        return False
    policy = sudo_listing()
    header = re.search(r"^User [^\n]+ may run the following commands on [^\n]+:\n", policy, re.M)
    if not header:
        return False
    if re.search(r"Runas and Command-specific defaults|(?:run)?chroot|(?:run)?cwd",
                 policy[:header.start()]):
        return False
    blocks = re.split(rf"\n{SUDO_ENTRY}\n", policy[header.end():])
    if blocks[0] or len(blocks) < 2:
        return False
    for block in reversed(blocks[1:]):
        fields, commands = sudo_rule(block.strip("\n"))
        if fields.keys() - {"RunAsUsers", "RunAsGroups", "Options"}:
            return False
        for spec in reversed(commands):
            if not matches_sudo(spec, executable, arguments):
                continue
            users = fields.get("RunAsUsers", "").split(", ")
            groups = fields.get("RunAsGroups", "ALL").split(", ")
            if not set(users) <= {"root", "#0", "ALL"} or not set(groups) <= {"root", "#0", "ALL"}:
                return False
            return not spec.startswith("!") and passwordless(fields)
    return False


def prove_sudo(command):
    try:
        output = sudo_listing("-u", "root", "--", *command)
        fields = None
        entry = re.match(rf"{SUDO_ENTRY}\n", output)
        if entry:
            block, separator, output = output[entry.end():].partition("\n    Matched: ")
            if not separator:
                raise ValueError
            fields, _ = sudo_rule(block)
            if fields.keys() - {"RunAsUsers", "RunAsGroups", "Options"}:
                raise ValueError
        executable, _, arguments = output.partition(" ")
        if (not re.fullmatch(SAFE_PATH, executable) or Path(executable).name != command[0]
                or arguments != " ".join(command[1:])):
            raise ValueError
        allowed = passwordless(fields) if fields is not None else legacy_passwordless(executable, arguments)
        if allowed:
            return
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    raise DeployError(f"Could not prove passwordless sudo for {command[0]} {command[1]}")


def seconds(value):
    if value.isdecimal():
        return int(value) / 1_000_000
    scales = {"h": 3600, "min": 60, "s": 1, "ms": .001, "us": .000001}
    parts = [re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)(h|min|s|ms|us)", part) for part in value.split()]
    require(parts and all(parts), "Unsupported systemd watchdog duration")
    return sum(float(part[1]) * scales[part[2]] for part in parts)


def snapshot(path):
    info = path.lstat()
    return [info.st_dev, info.st_ino, os.readlink(path) if path.is_symlink() else None]


def safe_file(path):
    if present(path):
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Unsafe deployment metadata")


def private_directory(path, *, create=False):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and not info.st_mode & 0o077, "Unsafe deployment state directory")


def sha256_file(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def executable_identity(executable):
    info = executable.stat()
    return [info.st_dev, info.st_ino, sha256_file(executable)]


RUNTIME_PROBE = """
from contextlib import closing
import ctypes
import json
import os
import sqlite3
import sys
import sysconfig


def same_file(first, second):
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


class DlInfo(ctypes.Structure):
    _fields_ = [("filename", ctypes.c_char_p), ("base", ctypes.c_void_p),
                ("symbol", ctypes.c_char_p), ("address", ctypes.c_void_p)]


executable, library = sys.argv[1:]
dladdr = ctypes.CDLL(None).dladdr
dladdr.argtypes = [ctypes.c_void_p, ctypes.POINTER(DlInfo)]
dladdr.restype = ctypes.c_int
info = DlInfo()
provider = None
# The executable can provide CPython symbols even when the installation also
# ships libpython. Identify the actual provider without relying on pathname
# spelling in /proc/self/maps.
if dladdr(ctypes.pythonapi.Py_GetVersion, ctypes.byref(info)) and info.filename:
    filename = os.fsdecode(info.filename)
    if same_file(filename, executable):
        provider = "executable"
    elif same_file(filename, library):
        provider = "library"

with closing(sqlite3.connect(":memory:")) as database:
    sqlite_works = database.execute("SELECT sqlite_version()").fetchone() == (sqlite3.sqlite_version,)

print(json.dumps({
    "implementation": sys.implementation.name,
    "version": sys.version_info[:],
    "gil": [sysconfig.get_config_var("Py_GIL_DISABLED") or 0, getattr(sys, "_is_gil_enabled", lambda: None)()],
    "base_prefix": sys.base_prefix,
    "base_executable_matches": same_file("/proc/self/exe", executable),
    "abi": sysconfig.get_config_var("SOABI"),
    "core_provider": provider,
    "sqlite": sqlite3.sqlite_version_info,
    "sqlite_works": sqlite_works,
}))
"""


def approved_runtime():
    default = Path.home() / ".local/share/telegram-ai-bot/runtime" / f"cpython-{APP_VERSION}-{APP_BUILD}"
    executable = Path(os.environ.get("APP_PYTHON", str(default / "bin/python3.14")))
    prefix = executable.parent.parent
    library = prefix / "lib/libpython3.14.so.1.0"
    require(re.fullmatch(SAFE_PATH, str(executable)) and executable.name == "python3.14"
            and executable.parent.name == "bin" and executable.resolve() == executable
            and library.resolve() == library, "Invalid application interpreter layout")
    require(executable.is_file() and library.is_file(), "Approved application runtime is not provisioned")
    require(os.uname().machine == APP_ARCH and os.confstr("CS_GNU_LIBC_VERSION") == APP_GLIBC,
            "Unsupported application runtime host ABI")
    for path in (prefix, executable.parent, library.parent, executable, library):
        info = path.lstat()
        expected_type = stat.S_ISREG if path in (executable, library) else stat.S_ISDIR
        require(expected_type(info.st_mode) and info.st_uid in (0, os.getuid())
                and not info.st_mode & 0o222, "Application interpreter installation must be read-only")
    require(os.access(executable, os.X_OK) and sha256_file(executable) == APP_EXE_SHA256
            and sha256_file(library) == APP_LIB_SHA256, "Application interpreter or library digest differs")
    probe = json.loads(run(
        (str(executable), "-I", "-S", "-B", "-c", RUNTIME_PROBE, str(executable), str(library)),
        "Application interpreter could not start or load its standard library", env=PYTHON_ENV, capture=True,
    ))
    require(probe["base_executable_matches"] and probe["base_prefix"] == str(prefix),
            "Application interpreter executable or base prefix differs")
    require(probe["core_provider"] in {"executable", "library"},
            "Application interpreter loaded CPython code from an unapproved file")
    require(probe["sqlite_works"] and tuple(probe["sqlite"]) >= (3, 40, 1),
            "Application interpreter SQLite check failed")
    require(probe["implementation"] == "cpython"
            and probe["version"] == [3, 14, 11, "final", 0]
            and probe["gil"] == [0, True]
            and probe["abi"] == f"cpython-314-{APP_ARCH}-linux-gnu",
            "Application interpreter identity differs")
    identity = {
        "version": APP_VERSION, "build": APP_BUILD, "abi": probe["abi"], "glibc": APP_GLIBC,
        "sqlite": ".".join(map(str, probe["sqlite"])), "core_provider": probe["core_provider"],
        "archive_sha256": APP_ARCHIVE_SHA256, "executable_sha256": APP_EXE_SHA256,
        "library_sha256": APP_LIB_SHA256,
    }
    return executable, identity


def resolution_digest(identity, lock):
    # The identity is portable between equivalent installations on different paths.
    header = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(header + b"\n" + lock).hexdigest()


class Deployment:
    def __init__(self, path, startup):
        self.app = path
        self.startup = startup
        self.venv = path / ".venv"
        self.metadata = path / RUNTIME_ENV
        self.state = path / ".deploy"
        self.pending = self.state / "pending"
        self.dropdir = SYSTEMD / f"{UNIT}.d"
        self.dropin = self.dropdir / DROPIN
        self.drop_content = f"[Service]\nEnvironmentFile={self.metadata}\n".encode()
        self.git_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.git_env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", LC_ALL="C")

    def git(self, *args):
        return run(("git", "-c", "core.hooksPath=/dev/null", *args),
                   "Git operation failed", cwd=self.app, env=self.git_env, capture=True,
                   timeout=20)

    def head(self):
        return self.git("rev-parse", "HEAD").decode().strip()

    def branch(self):
        result = self.git("rev-parse", "--symbolic-full-name", "HEAD").decode().strip()
        return "" if result == "HEAD" else result

    def checkout(self, *target):
        self.git("checkout", "--no-overwrite-ignore", *target)

    def clean(self):
        require(not self.git("status", "--porcelain=v1", "--untracked-files=no",
                             "--ignore-submodules=none")
                and all(item.startswith(b"H ") for item in
                        self.git("ls-files", "-v", "-z").split(b"\0") if item),
                "Tracked checkout is dirty or index hides changes")
        require(not any(present(self.app / ".git" / flag) for flag in (
            "index.lock", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
            "rebase-apply", "rebase-merge", "BISECT_START", "sequencer",
        )), "Unresolved Git operation")

    def target_tip(self, ref, target):
        found = self.git("ls-remote", "--exit-code", "--refs", "origin", ref)
        require(found == f"{target}\t{ref}\n".encode(), "Branch tip differs from reviewed SHA")

    def tree(self, commit):
        paths = {}
        for entry in self.git("ls-tree", "-rz", commit).split(b"\0"):
            if not entry:
                continue
            header, name = entry.split(b"\t", 1)
            path = Path(os.fsdecode(name))
            require(header.split()[0] in {b"100644", b"100755"}
                    and not path.is_absolute() and ".." not in path.parts
                    and path.parts[0] not in {".deploy", ".venv", "data", RUNTIME_ENV,
                                              ".last_deploy_commit", ".git"}
                    and not any(part == ".gitattributes" or part == ".env" or part.startswith(".env.")
                                for part in path.parts), "Target or prior tree contains unsafe tracked paths")
            paths[path] = header.split()[2].decode()
        return paths

    @staticmethod
    def verify_source(directory, tree):
        for path, blob in tree.items():
            path = directory / path
            require(path.is_file() and not path.is_symlink() and path.resolve() == path,
                    "Source path differs from the reviewed tree")
            content = path.read_bytes()
            oid = hashlib.sha1(f"blob {len(content)}\0".encode() + content, usedforsecurity=False)
            require(oid.hexdigest() == blob, "Source bytes differ from the reviewed tree")

    def check_paths(self, previous, target):
        for added in target.keys() - previous.keys():
            require(not present(self.app / added), "Checkout would overwrite a local path")
            for parent in added.parents:
                path = self.app / parent
                require(not path.is_symlink() and (not path.exists() or path.is_dir()),
                        "Checkout would cross an unsafe local path")

    def service_property(self, name, signature):
        # Query only the required properties. Never print raw ExecStart or
        # UnsetEnvironment data, which can include configured arguments/values.
        output = run(("busctl", "--system", "--json=short", "get-property", SYSTEMD_BUS,
                      UNIT_OBJECT, f"{SYSTEMD_BUS}.Service", name),
                     f"Could not inspect systemd {name}", capture=True, timeout=5)
        value = json.loads(output)
        require(isinstance(value, dict) and value.get("type") == signature
                and isinstance(value.get("data"), list), f"Malformed systemd {name}")
        return value["data"]

    def launch(self):
        commands = self.service_property("ExecStart", "a(sasbttttuii)")
        require(len(commands) == 1 and isinstance(commands[0], list) and len(commands[0]) == 10,
                "ExecStart must contain one reviewed bot launch")
        executable, argv, ignore_failure = commands[0][:3]
        python_paths = {str(self.venv / "bin" / name) for name in ("python", "python3", "python3.11", "python3.14")}
        require(isinstance(executable, str) and executable in python_paths and ignore_failure is False
                and isinstance(argv, list) and len(argv) >= 2 and argv[0] == executable
                and argv[-1] in ("bot.py", str(self.app / "bot.py"))
                and all(flag in ("-u", "-B", "-uB", "-Bu") for flag in argv[1:-1]),
                "ExecStart must launch the checkout's bot.py directly with its .venv Python")
        return argv

    def check_interpreter(self, state, venv=None):
        bin_dir = (self.venv if venv is None else venv) / "bin"
        executable = bin_dir / Path(state["Launch"][0]).name
        require(os.access(executable, os.X_OK) and os.path.samefile(executable, bin_dir / "python"),
                "Configured interpreter does not match the intended virtualenv")

    def check_running_executable(self, state, expected):
        self.active(state)
        try:
            matches = os.path.samefile(Path("/proc") / state["MainPID"] / "exe", expected)
        except OSError:
            matches = False
        require(matches, "Running MainPID executable differs or is inaccessible")

    def check_metadata_removals(self):
        removals = self.service_property("UnsetEnvironment", "as")
        require(all(isinstance(entry, str) and entry.partition("=")[0] not in METADATA_KEYS
                    for entry in removals), "Systemd UnsetEnvironment conflicts with deployment metadata")

    def show(self, *, allow_reload=False):
        output = run(("systemctl", "show", "--no-pager", f"--property={','.join(PROPERTIES)}", UNIT),
                     "Could not inspect systemd state", capture=True, timeout=5,
                     env={**os.environ, "LC_ALL": "C"})
        # Bookworm prints one EnvironmentFiles= line per configured file and
        # omits the property when the list is empty.
        values = {"EnvironmentFiles": []}
        for line in output.decode().splitlines():
            key, sep, value = line.partition("=")
            require(sep and key in PROPERTIES, "Malformed systemd state")
            if key == "EnvironmentFiles":
                require(re.fullmatch(r"/.+ \(ignore_errors=(?:yes|no)\)", value),
                        "Malformed systemd EnvironmentFile")
                values[key].append(value)
            else:
                require(key not in values, "Repeated systemd property")
                values[key] = value
        require(values.keys() == set(PROPERTIES), "Incomplete systemd state")
        require(values["Id"] == UNIT and values["LoadState"] == "loaded"
                and values["Type"] in {"simple", "exec"}
                and (allow_reload or values["NeedDaemonReload"] == "no")
                and values["WorkingDirectory"] == str(self.app)
                and values["User"] in {"", "root", pwd.getpwuid(os.getuid()).pw_name},
                "Unit does not match the reviewed launch prerequisites")
        for key in ("MainPID", "NRestarts", "WatchdogTimestampMonotonic",
                    "ExecMainStartTimestampMonotonic", "StartLimitBurst"):
            require(re.fullmatch(r"[0-9]{1,20}", values[key]), "Malformed numeric systemd state")
        watchdog = seconds(values["WatchdogUSec"])
        require(0 <= watchdog <= 180 and (watchdog == 0 or values["NotifyAccess"] == "main"),
                "Unsupported effective watchdog policy")
        values["Launch"] = self.launch()
        return values

    def policy(self, state):
        return [state[key] for key in POLICY] + [state["Launch"]] + [
            path for path in state["DropInPaths"].split() if path != str(self.dropin)
        ]

    @staticmethod
    def active(state):
        require((state["ActiveState"], state["SubState"], state["Result"]) ==
                ("active", "running", "success") and int(state["MainPID"]) > 0
                and int(state["ExecMainStartTimestampMonotonic"]) > 0
                and re.fullmatch(r"[a-f0-9]{32}", state["InvocationID"]),
                "Bot did not stay active/running")

    def effective_metadata(self, state, expected_files):
        files = state["EnvironmentFiles"]
        require(str(self.dropin) in state["DropInPaths"].split() and files
                and files[-1] == f"{self.metadata} (ignore_errors=no)",
                "Managed metadata is not the final effective EnvironmentFile")
        require(files == expected_files, "Effective EnvironmentFile order changed")
        self.check_metadata_removals()

    def observe(self, baseline, first, expected_files, executable):
        self.check_running_executable(first, executable)
        watchdog = seconds(first["WatchdogUSec"])
        expected = [first[key] for key in INSTANCE]
        require(first["NRestarts"] == "0", "Unexpected automatic restart")
        started = time.monotonic()
        deadline = started + max(self.startup, math.ceil(watchdog) + 2 if watchdog else 0)
        while True:
            self.active(first)
            require(self.policy(first) == baseline, "Effective service policy changed")
            require(first["EnvironmentFiles"] == expected_files, "Effective EnvironmentFile order changed")
            time.sleep(min(1, max(0, deadline - time.monotonic())))
            current = self.show()
            self.check_running_executable(current, executable)
            require([current[key] for key in INSTANCE] == expected
                    and self.policy(current) == baseline, "Service instance or policy changed")
            require(current["EnvironmentFiles"] == expected_files, "Effective EnvironmentFile order changed")
            now = time.monotonic()
            advanced = (int(current["WatchdogTimestampMonotonic"]) >
                        max(int(first["WatchdogTimestampMonotonic"]),
                            int(first["ExecMainStartTimestampMonotonic"])))
            if now >= started + self.startup and (not watchdog or advanced):
                return expected
            require(now < deadline, "No received watchdog heartbeat in the verification window")

    def root(self, *command):
        action = " ".join(command[:2])
        run((*SUDO, "-u", "root", "--", *command), f"Privileged {action} operation failed",
            timeout=25)

    def stop(self, *, recovery=False):
        self.root("systemctl", "stop", UNIT)
        state = self.show(allow_reload=recovery)
        require(state["ActiveState"] in {"inactive", "failed"} and state["MainPID"] == "0",
                "Bot did not stop")

    def check_dropin(self):
        require(self.dropdir.resolve() == self.dropdir
                and (not present(self.dropdir) or self.dropdir.is_dir()),
                "Unsafe systemd drop-in directory")
        safe_file(self.dropin)
        require(not present(self.dropin) or self.dropin.read_bytes() == self.drop_content,
                "Review existing managed runtime drop-in before deploying")

    def preflight(self, release, add_dropin, *, create_dir=False, recovery=False):
        for action in ("stop", "start"):
            prove_sudo(("systemctl", action, UNIT))
        if add_dropin:
            prove_sudo(("systemctl", "daemon-reload"))
            if not recovery:
                if create_dir:
                    prove_sudo(("mkdir", "-p", "--", str(self.dropdir)))
                prove_sudo(("install", "-m", "0644", "--", str(release / "dropin"), str(self.dropin)))
            if not recovery or present(self.dropin):
                prove_sudo(("rm", "--", str(self.dropin)))

    def python(self, venv, cwd, *command):
        return run((str(venv / "bin/python"), "-I", "-B", *command),
                   "Isolated Python validation failed", cwd=cwd, capture=True,
                   env={**PYTHON_ENV, "HOME": str(cwd), "LOCAL_DATA_DIR": str(cwd / "smoke-data")})

    def uv(self, *command, timeout=12, capture=False):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("UV_", "PYTHON", "PIP_", "LD_")) and k not in {"VIRTUAL_ENV", "CONDA_PREFIX"}}
        env.update(UV_CONCURRENT_DOWNLOADS="2", UV_CONCURRENT_INSTALLS="1", UV_CONCURRENT_BUILDS="1",
                   UV_CACHE_DIR=str(self.state / "cache"), LC_ALL="C")
        return run(("uv", "--no-config", "--no-python-downloads", *command),
                   "uv dependency installation or validation failed", env=env, cwd=self.state,
                   timeout=timeout, capture=capture)

    def inventory(self, venv):
        output = self.uv("pip", "freeze", "--python", str(venv / "bin/python"), capture=True)
        lines = output.decode().splitlines()
        require(lines and all(re.fullmatch(r"[a-z0-9][a-z0-9_.-]*==[a-zA-Z0-9_.+!-]+", line)
                              for line in lines)
                and len({line.split("==")[0] for line in lines}) == len(lines),
                "Unexpected package inventory")
        return ("\n".join(sorted(lines)) + "\n").encode()

    def validate_packages(self, venv, requirements, cwd, executable):
        require(os.path.samefile(venv / "bin/python", executable),
                "Candidate virtualenv does not use the approved executable")
        self.python(venv, cwd, "-c", """
import sys
from pathlib import Path

assert sys.prefix != sys.base_prefix
assert Path(sys.base_prefix).resolve() == Path(sys.argv[1]).parent.parent
assert Path("/proc/self/exe").samefile(sys.argv[1])
""", str(executable))
        python = str(venv / "bin/python")
        self.uv("pip", "check", "--python", python)
        # With an empty cache and no distribution sources, uv can only resolve
        # from installed packages. Its resolver checks the direct specifiers.
        self.uv("--no-cache", "pip", "install", "--offline", "--no-index", "--dry-run",
                "--only-binary", ":all:", "--python", python, "-r", str(requirements))
        return self.inventory(venv)

    def stage(self, release, target, tree, app_runtime, resolved=None, approved=None):
        source = release / "source"
        source.mkdir()
        archive = release / "source.tar"
        self.git("archive", "--format=tar", f"--output={archive}", target)
        run(("tar", "-xf", str(archive), "-C", str(source)), "Could not extract reviewed source")
        archive.unlink()
        self.verify_source(source, tree)
        require((source / ".python-version").read_bytes() == f"{APP_VERSION}\n".encode(),
                "Staged source declares a different application runtime")
        requirements = source / "requirements.txt"
        # Only named index requirements. Includes, URLs and installer options
        # could otherwise pull material from outside this staged Git tree.
        for line in requirements.read_text().splitlines():
            line = line.partition("#")[0].strip()
            require(not line or re.fullmatch(r"[A-Za-z0-9_.-]+(?:[<>=!~][A-Za-z0-9_.+!,<>=~*-]+)?",
                                            line), "Unsupported production requirement")
        executable, identity = app_runtime
        venv = release / "venv"
        python = str(venv / "bin/python")
        self.uv("venv", "--python", str(executable), str(venv))
        lock = resolved.read_bytes() if resolved is not None and present(resolved) else self.uv(
            "pip", "compile", "--generate-hashes", "--no-header", "--no-annotate",
            "--only-binary", ":all:", "--python", python, str(requirements),
            capture=True, timeout=110,
        )
        digest = resolution_digest(identity, lock)
        require(approved is None or approved == digest, "Production dependency digest differs")
        lock_path = release / "requirements.lock"
        write(lock_path, lock)
        self.uv("pip", "install", "--python", python, "--only-binary", ":all:",
                "--require-hashes", "-r", str(lock_path), timeout=110)
        installed = self.validate_packages(venv, requirements, source, executable)
        self.python(venv, source, "-c", """
import sys

def offline(event, args):
    if event.startswith(("socket.", "subprocess.")) or event in {"os.system", "os.exec", "os.posix_spawn"}:
        raise RuntimeError("offline import check")

sys.addaudithook(offline)
sys.path.insert(0, ".")
import bot
import dotenv
import httpx
import telegram
assert callable(bot.main)
assert bot.AI_GATEWAY_CHAT_PATH == "/chat"
assert bot.AI_GATEWAY_STREAM_PATH == "/generate_stream"
""")
        write(release / "resolved.txt", installed)
        write(release / "runtime.json", json.dumps(identity, sort_keys=True).encode())
        return installed, digest

    def safe_venv(self):
        require(self.venv.is_dir() and os.access(self.venv / "bin/python", os.X_OK)
                and re.fullmatch(SAFE_PATH, str(self.venv.resolve())),
                "A usable prior virtualenv is required")
        require(self.venv.is_symlink() or self.venv.stat().st_dev == self.app.stat().st_dev,
                "Physical virtualenv must be on the checkout filesystem")

    def identity(self, target, tree, release, runtime, installed):
        self.clean()
        require(self.head() == target and self.venv.is_symlink()
                and os.readlink(self.venv) == str(release / "venv")
                and self.venv.resolve() == release / "venv",
                "Source or active virtualenv differs from the candidate")
        self.verify_source(self.app, tree)
        self.check_dropin()
        safe_file(self.metadata)
        require(self.dropin.is_file() and self.metadata.read_bytes() == runtime
                and self.inventory(self.venv) == installed,
                "Runtime metadata or installed package set differs")

    def can_skip(self, target, tree, runtime, resolved, app_runtime, approved):
        executable, identity = app_runtime
        try:
            require(self.head() == target and self.venv.is_symlink() and resolved.is_file(),
                    "No verified candidate")
            venv = Path(os.readlink(self.venv))
            release = venv.parent
            require(venv.name == "venv" and release.parent == self.state / "releases"
                    and re.fullmatch(RELEASE_ID, release.name), "Unknown active release")
            private_directory(release)
            safe_file(release / "verified.json")
            evidence = json.loads((release / "verified.json").read_bytes())
            for name in ("requirements.lock", "resolved.txt", "runtime.json"):
                safe_file(release / name)
            lock = resolved.read_bytes()
            require(evidence["dependencies_sha256"] == approved == resolution_digest(identity, lock)
                    and lock == (release / "requirements.lock").read_bytes()
                    and json.loads((release / "runtime.json").read_bytes()) == identity,
                    "Verified runtime or dependency evidence differs")
            installed = (release / "resolved.txt").read_bytes()
            self.identity(target, tree, release, runtime, installed)
            require(self.validate_packages(self.venv, self.app / "requirements.txt", release,
                                           executable) == installed,
                    "Verified dependency inventory differs")
            state = self.show()
            self.check_running_executable(state, executable)
            self.effective_metadata(state, evidence["environment_files"])
            self.check_interpreter(state)
            require(evidence["target"] == target and evidence["venv"] == snapshot(venv)
                    and evidence["policy"] == self.policy(state)
                    and evidence["instance"] == [state[key] for key in INSTANCE],
                    "Running service differs from verified instance")
            watchdog = seconds(state["WatchdogUSec"])
            if watchdog:
                timestamp = int(state["WatchdogTimestampMonotonic"])
                age = time.monotonic() - timestamp / 1_000_000
                require(timestamp > evidence["initial_heartbeat"] and 0 <= age < watchdog,
                        "Verified watchdog heartbeat is stale")
            return True
        except (DeployError, OSError, ValueError, KeyError, TypeError):
            return False

    def backup(self, release, current, baseline, target, prior_executable):
        safe_file(self.metadata)
        branch = self.branch()
        require(not branch or re.fullmatch(r"refs/heads/[A-Za-z0-9][A-Za-z0-9_./+-]*", branch),
                "Unsupported prior branch name")
        previous = {
            "head": current, "branch": branch, "target": target,
            "venv": snapshot(self.venv), "packages": self.inventory(self.venv).decode(),
            "executable": prior_executable,
            "metadata_mode": None, "add_dropin": not present(self.dropin),
            "managed_dropin": DROPIN,
            "policy": self.policy(baseline), "environment_files": baseline["EnvironmentFiles"],
        }
        if self.metadata.exists():
            previous["metadata_mode"] = stat.S_IMODE(self.metadata.stat().st_mode)
            write(release / "previous-runtime", self.metadata.read_bytes())
        self.git("update-ref", f"refs/deploy-backups/{release.name}", current)
        write(release / "previous.json", json.dumps(previous).encode())
        return previous

    def validate_prior(self, release, previous):
        require(previous.get("managed_dropin") == DROPIN, "Use the original deployment bundle for recovery")
        self.clean()
        require(self.head() in {previous["target"], previous["head"]}
                and self.git("rev-parse", f"refs/deploy-backups/{release.name}").decode().strip()
                == previous["head"], "Recovery source differs from the transaction")
        if previous["branch"]:
            require(self.git("rev-parse", "--verify", previous["branch"]).decode().strip()
                    == previous["head"], "Prior branch was moved")
        self.check_paths(self.tree(self.head()), self.tree(previous["head"]))
        self.check_dropin()
        require(previous["add_dropin"] or self.dropin.is_file(), "Prior metadata drop-in is missing")
        safe_file(self.metadata)
        safe_file(release / "runtime-env")
        original = release / "previous-runtime"
        if previous["metadata_mode"] is not None:
            safe_file(original)
            require(original.is_file(), "Saved runtime metadata is missing")
        expected_metadata = {(release / "runtime-env").read_bytes()}
        if original.is_file():
            expected_metadata.add(original.read_bytes())
        require(not self.metadata.exists() or self.metadata.read_bytes() in expected_metadata,
                "Runtime metadata changed outside this transaction")
        saved = release / "previous-venv"
        if present(saved):
            require(snapshot(saved) == previous["venv"]
                    and (not present(self.venv) or (self.venv.is_symlink() and
                         os.readlink(self.venv) == str(release / "venv"))),
                    "Saved virtualenv or active entry differs from the transaction")
        else:
            require(present(self.venv) and snapshot(self.venv) == previous["venv"],
                    "Original virtualenv entry is missing")
        # Historical journals have no executable record. The saved venv entry
        # and configured alias still identify the executable for the restored PID.
        original_venv = saved if present(saved) else self.venv
        if original_venv.is_symlink():
            original_venv = self.app / os.readlink(original_venv)
        original_python = original_venv / "bin/python"
        require(os.access(original_python, os.X_OK)
                and ("executable" not in previous
                     or executable_identity(original_python) == previous["executable"]),
                "Prior runtime executable is missing or changed")
        require(self.policy(self.show(allow_reload=previous["add_dropin"])) == previous["policy"],
                "Recovery policy differs from the recorded policy")

    def restore(self, release, previous):
        self.validate_prior(release, previous)
        self.stop(recovery=previous["add_dropin"])
        if previous["branch"]:
            self.checkout(previous["branch"].removeprefix("refs/heads/"))
        else:
            self.checkout("--detach", previous["head"])
        saved = release / "previous-venv"
        if present(saved):
            if present(self.venv):
                self.venv.unlink()
            saved.rename(self.venv)
            sync_dir(release)
            sync_dir(self.app)
        if previous["metadata_mode"] is not None:
            runtime = (release / "previous-runtime").read_bytes()
            write(self.metadata, runtime, previous["metadata_mode"])
        elif present(self.metadata):
            self.metadata.unlink()
            sync_dir(self.app)
        if previous["add_dropin"]:
            if present(self.dropin):
                self.root("rm", "--", str(self.dropin))
            self.root("systemctl", "daemon-reload")
        restored = self.show()
        require(self.policy(restored) == previous["policy"]
                and restored["EnvironmentFiles"] == previous["environment_files"],
                "Restored effective service policy or metadata files differ")
        self.clean()
        self.verify_source(self.app, self.tree(previous["head"]))
        require(self.head() == previous["head"] and self.branch() == previous["branch"]
                and snapshot(self.venv) == previous["venv"]
                and self.inventory(self.venv).decode() == previous["packages"],
                "Restored source or virtualenv differs")
        self.check_interpreter(restored)
        self.root("systemctl", "start", UNIT)
        self.observe(previous["policy"], self.show(), previous["environment_files"],
                     self.venv / "bin/python")
        self.clear_pending()
        log("Prior source, environment, metadata and service restored"
            + (" with received watchdog heartbeat" if seconds(restored["WatchdogUSec"])
               else " with watchdog disabled"))

    def clear_pending(self):
        self.pending.unlink()
        sync_dir(self.state)

    def deploy(self, branch, target, app_runtime, approved):
        executable, identity = app_runtime
        require(not executable.is_relative_to(self.app), "Provision the runtime outside the live checkout")
        ref = f"refs/heads/{branch}"
        self.git("check-ref-format", ref)
        self.clean()
        require(not present(self.pending), "Pending recovery exists")
        self.target_tip(ref, target)
        self.git("fetch", "--no-tags", "--refmap=", "origin", ref)
        require(self.git("rev-parse", "--verify", "FETCH_HEAD^{commit}").decode().strip() == target,
                "Fetched commit differs from reviewed SHA")
        current = self.head()
        before, after = self.tree(current), self.tree(target)
        self.verify_source(self.app, before)
        self.check_paths(before, after)
        self.safe_venv()
        self.check_dropin()
        safe_file(self.metadata)
        baseline = self.show()
        self.check_interpreter(baseline)
        require(Path(baseline["Launch"][0]).name != "python3.11",
                "The configured python3.11 launch alias cannot launch the 3.14 candidate")
        if int(baseline["MainPID"]):
            self.check_running_executable(baseline, self.venv / "bin/python")
        prior_executable = executable_identity(self.venv / "bin/python")
        expected_files = baseline["EnvironmentFiles"].copy()
        if self.dropin.exists():
            self.effective_metadata(baseline, expected_files)
        else:
            self.check_metadata_removals()
            expected_files.append(f"{self.metadata} (ignore_errors=no)")
        if seconds(baseline["WatchdogUSec"]):
            require(Path("polling_watchdog.py") in after, "Target lacks the polling watchdog")
        # The current bot checks GIT_COMMIT_SHA before COMMIT_SHA. Pin both so
        # neither an earlier EnvironmentFile nor dotenv can override the identity.
        runtime = (f"APP_VERSION={branch}-{target[:12]}\nCOMMIT_SHA={target}\n"
                   f"GIT_COMMIT_SHA={target}\n").encode()
        for path in (self.state, self.state / "releases", self.state / "resolved", self.state / "cache"):
            private_directory(path, create=True)
        require(self.state.stat().st_dev == self.app.stat().st_dev,
                "Release state must be on the checkout filesystem")
        resolved = self.state / "resolved" / f"{target}.cp{APP_VERSION}-{APP_BUILD}.{approved}.lock"
        safe_file(resolved)
        if self.can_skip(target, after, runtime, resolved, app_runtime, approved):
            self.target_tip(ref, target)
            log(f"Verified {target} already active. No restart."
                + (" Received watchdog heartbeat verified." if seconds(baseline["WatchdogUSec"])
                   else " Startup state verified with watchdog disabled."))
            return 0

        release = Path(tempfile.mkdtemp(dir=self.state / "releases", prefix=f"{target}."))
        log(f"Staging {target}")
        installed, digest = self.stage(release, target, after, app_runtime, resolved, approved)
        write(release / "dropin", self.drop_content)
        write(release / "runtime-env", runtime)
        self.clean()
        require(self.head() == current, "Source changed during staging")
        self.check_paths(before, after)
        self.safe_venv()
        self.check_dropin()
        current_state = self.show()
        require(self.policy(current_state) == self.policy(baseline)
                and current_state["EnvironmentFiles"] == baseline["EnvironmentFiles"]
                and current_state["DropInPaths"] == baseline["DropInPaths"],
                "Service policy changed during staging")
        self.check_interpreter(current_state)
        if int(current_state["MainPID"]):
            self.check_running_executable(current_state, self.venv / "bin/python")
        require(executable_identity(self.venv / "bin/python") == prior_executable,
                "Prior runtime changed during staging")
        self.check_interpreter(current_state, release / "venv")
        self.check_metadata_removals()
        previous = self.backup(release, current, baseline, target, prior_executable)
        create_dir = not self.dropdir.exists()
        self.preflight(release, previous["add_dropin"], create_dir=create_dir)
        self.target_tip(ref, target)
        require(approved_runtime() == app_runtime, "Approved runtime changed during staging")
        write(self.pending, f"{release.name}\n".encode())
        try:
            log(f"Switching to release {release.name}")
            self.stop()
            self.checkout("--detach", target)
            self.venv.rename(release / "previous-venv")
            sync_dir(release)
            sync_dir(self.app)
            self.venv.symlink_to(release / "venv", target_is_directory=True)
            write(self.metadata, runtime)
            if previous["add_dropin"]:
                self.check_dropin()
                require(not present(self.dropin), "Managed drop-in appeared during cutover")
                if not self.dropdir.exists():
                    require(create_dir, "Managed drop-in directory disappeared during cutover")
                    self.root("mkdir", "-p", "--", str(self.dropdir))
                self.root("install", "-m", "0644", "--", str(release / "dropin"), str(self.dropin))
                self.root("systemctl", "daemon-reload")
            state = self.show()
            self.effective_metadata(state, expected_files)
            require(self.policy(state) == previous["policy"], "Effective service policy changed")
            self.identity(target, after, release, runtime, installed)
            self.check_interpreter(state)
            self.root("systemctl", "start", UNIT)
            first = self.show()
            require(first["InvocationID"] != baseline["InvocationID"], "New invocation was not observed")
            instance = self.observe(previous["policy"], first, expected_files, executable)
            self.identity(target, after, release, runtime, installed)
            state = self.show()
            self.check_running_executable(state, executable)
            self.effective_metadata(state, expected_files)
            self.check_interpreter(state)
            require([state[key] for key in INSTANCE] == instance
                    and self.policy(state) == previous["policy"], "Verified service changed")
            require(approved_runtime() == app_runtime, "Approved runtime changed after startup")
            if not resolved.exists():
                write(resolved, (release / "requirements.lock").read_bytes())
            write(release / "verified.json", json.dumps({
                "target": target, "dependencies_sha256": digest, "policy": previous["policy"], "instance": instance,
                "venv": snapshot(release / "venv"), "environment_files": expected_files,
                "initial_heartbeat": int(first["WatchdogTimestampMonotonic"]),
            }).encode())
            self.clear_pending()
        except (DeployError, OSError, ValueError, KeyError, TypeError) as error:
            report(error)
            log("Attempting one rollback")
            self.restore(release, previous)
            return 1
        log(f"Verified {target} with CPython {identity['version']}, dependency SHA256 {digest}"
            + (" with received watchdog heartbeat" if seconds(state["WatchdogUSec"])
               else " with watchdog disabled (startup verification)"))
        return 0

    def recover(self, release_id=None):
        safe_file(self.pending)
        manual = release_id is not None
        if manual:
            require(not present(self.pending), "Recover the pending transaction first")
        else:
            require(self.pending.is_file(), "No recovery transaction is pending")
            release_id = self.pending.read_text().strip()
        require(re.fullmatch(RELEASE_ID, release_id), "Invalid recovery record")
        private_directory(self.state)
        private_directory(self.state / "releases")
        release = self.state / "releases" / release_id
        require(release.is_dir(), "Recovery release is missing")
        private_directory(release)
        safe_file(release / "previous.json")
        previous = json.loads((release / "previous.json").read_bytes())
        if manual:
            safe_file(release / "verified.json")
            require((release / "verified.json").is_file() and self.head() == previous["target"]
                    and self.venv.is_symlink() and os.readlink(self.venv) == str(release / "venv"),
                    "Only the current verified release can be rolled back")
        self.validate_prior(release, previous)
        self.preflight(release, previous["add_dropin"], recovery=True)
        if manual:
            write(self.pending, f"{release_id}\n".encode())
        self.restore(release, previous)
        return 0


def stage_only(path, branch, target, app_runtime):
    checkout = Deployment(path, 0)
    ref = f"refs/heads/{branch}"
    with checkout_lock(path):
        checkout.clean()
        checkout.git("check-ref-format", ref)
        require(checkout.head() == target, "Staging checkout must be at the reviewed SHA")
        checkout.target_tip(ref, target)
        tree = checkout.tree(target)
        checkout.verify_source(path, tree)
        private_directory(path.parent)
        with tempfile.TemporaryDirectory(dir=path.parent, prefix="telegram-stage-") as work:
            checkout.state = Path(work)
            installed, digest = checkout.stage(checkout.state, target, tree, app_runtime)
            checkout.target_tip(ref, target)
            require(approved_runtime() == app_runtime, "Approved runtime changed during staging")
            log(f"Stage verified for {target}")
            log(f"Runtime: {json.dumps(app_runtime[1], sort_keys=True)}")
            log(f"APP_DEPENDENCIES_SHA256={digest}")
            for package in installed.decode().splitlines():
                log(package)
            disk = sum(item.lstat().st_blocks * 512 for item in checkout.state.rglob("*"))
            rss = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
            log(f"Stage allocated bytes (including cache): {disk}; peak child RSS (KiB): {rss}")
    return 0


def report(error):
    message = str(error) if isinstance(error, DeployError) else "Deployment filesystem or state error"
    log(f"{message} (raw journal output omitted)")


@contextlib.contextmanager
def checkout_lock(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DeployError("Another deployment or recovery holds the checkout lock") from None
        yield
    finally:
        os.close(fd)


def main(args):
    deployment = None
    try:
        require(sys.version_info[:2] == (3, 11), "The transaction helper requires host Python 3.11")
        require(args in ([], ["--stage-only"], ["--recover"])
                or (len(args) == 2 and args[0] == "--rollback"),
                "Usage: deploy.sh [--stage-only | --recover | --rollback RELEASE_ID]")
        stage = args == ["--stage-only"]
        recovery = bool(args) and not stage
        require(stage or os.environ.get("SERVICE_NAME", "telegram-bot") in {"telegram-bot", UNIT},
                "Only the reviewed telegram-bot.service can be deployed")
        path = Path(os.environ.get("STAGE_REPO" if stage else "APP_DIR", "")).expanduser()
        require(re.fullmatch(SAFE_PATH, str(path)) and path.resolve() == path
                and path.is_dir() and not (path / ".git").is_symlink()
                and (path / ".git").is_dir()
                and path.stat().st_uid == os.getuid(), "Unsafe or inaccessible checkout path")
        require(not stage or (not os.environ.get("APP_DIR")
                              and not any(present(path / name) for name in
                                          (".venv", ".deploy", RUNTIME_ENV, ".env", "data"))),
                "Stage-only requires a separate checkout without live paths or APP_DIR")
        startup = "0" if stage else (os.environ.get("STARTUP_WAIT_SECONDS") or "3")
        require(re.fullmatch(r"[0-9]{1,2}", startup) and int(startup) <= 15,
                "Startup wait must be between 0 and 15 seconds")
        for command in ("git", "tar", "uv", "python3.11") + (() if stage else ("sudo", "systemctl", "busctl")):
            require(shutil.which(command), f"Required command unavailable: {command}")
        checkout = Deployment(path, float(startup))
        require(checkout.git("rev-parse", "--show-toplevel").decode().strip() == str(path),
                "The supplied path must be the Git checkout root")
        if not recovery:
            branch = os.environ.get("BRANCH") or "main"
            target = os.environ.get("COMMIT_SHA", "")
            require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./+-]*", branch)
                    and re.fullmatch(SHA, target), "A branch and reviewed full commit SHA are required")
            if stage:
                return stage_only(path, branch, target, approved_runtime())
        deployment = checkout
        with checkout_lock(path):
            if present(deployment.state):
                private_directory(deployment.state)
            if recovery:
                return deployment.recover(args[1] if len(args) == 2 else None)
            require(not present(deployment.pending), "Pending recovery exists")
            approved = os.environ.get("APP_DEPENDENCIES_SHA256", "")
            require(re.fullmatch(SHA256, approved), "An approved production dependency SHA256 is required")
            return deployment.deploy(branch, target, approved_runtime(), approved)
    except Interrupted:
        log("Deployment interrupted")
        if deployment and present(deployment.pending):
            log("Recovery required. Preserve the pending record and backups.")
        return 2
    except (DeployError, OSError, ValueError, KeyError, TypeError) as error:
        report(error)
        if deployment and present(deployment.pending):
            log("Recovery required. Preserve the pending record and backups.")
            return 2
        return 1


def interrupt(signum, frame):
    raise Interrupted


if __name__ == "__main__":
    os.umask(0o077)
    for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, interrupt)
    sys.exit(main(sys.argv[1:]))

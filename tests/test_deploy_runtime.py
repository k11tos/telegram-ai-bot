"""Fail-closed tests for the production interpreter gate."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import sysconfig
from types import SimpleNamespace

import pytest

from scripts import deploy_transaction as deploy


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    prefix = tmp_path / "app-runtime"
    executable = prefix / "bin/python3.14"
    library = prefix / "lib/libpython3.14.so.1.0"
    for path, content, name in (
        (executable, b"fixture executable", "APP_EXE_SHA256"),
        (library, b"fixture libpython", "APP_LIB_SHA256"),
    ):
        path.parent.mkdir(parents=True)
        path.write_bytes(content)
        monkeypatch.setattr(deploy, name, hashlib.sha256(content).hexdigest())

    executable.chmod(0o500)
    library.chmod(0o400)
    for path in (executable.parent, library.parent, prefix):
        path.chmod(0o500)
    monkeypatch.setenv("APP_PYTHON", str(executable))
    monkeypatch.setattr(deploy.os, "uname", lambda: SimpleNamespace(machine="aarch64"))
    monkeypatch.setattr(deploy.os, "confstr", lambda _: "glibc 2.36")
    probe = {
        "implementation": "cpython",
        "version": [3, 14, 11, "final", 0],
        "gil": [0, True],
        "base_prefix": str(prefix),
        "base_executable_matches": True,
        "core_provider": "library",
        "sqlite_works": True,
        "abi": "cpython-314-aarch64-linux-gnu",
        "sqlite": [3, 40, 1],
    }
    calls = []

    def run(command, message, *, env, capture):
        calls.append(command[0])
        assert command[:4] == (str(executable), "-I", "-S", "-B")
        assert command[-2:] == (str(executable), str(library))
        return json.dumps(probe).encode()

    monkeypatch.setattr(deploy, "run", run)
    try:
        yield executable, library, probe, calls
    finally:
        for path in (prefix, executable.parent, library.parent):
            path.chmod(0o700)


def test_collects_verified_runtime_identity(runtime):
    executable, _, _, calls = runtime
    selected, evidence = deploy.approved_runtime()
    assert selected == executable
    assert evidence["version"] == "3.14.11"
    assert evidence["abi"] == "cpython-314-aarch64-linux-gnu"
    assert evidence["sqlite"] == "3.40.1"
    assert calls == [str(executable)]


@pytest.mark.parametrize(("field", "value"), [
    ("version", [3, 14, 10, "final", 0]),
    ("version", [3, 14, 11, "candidate", 1]),
    ("gil", [1, True]),
    ("gil", [0, False]),
    ("abi", "cpython-314-x86_64-linux-gnu"),
])
def test_rejects_unapproved_probe(runtime, field, value):
    runtime[2][field] = value
    with pytest.raises(deploy.DeployError, match="interpreter identity differs"):
        deploy.approved_runtime()


@pytest.mark.parametrize(("field", "value", "message"), [
    ("base_prefix", "/elsewhere", "executable or base prefix differs"),
    ("base_executable_matches", False, "executable or base prefix differs"),
    ("core_provider", None, "unapproved file"),
    ("sqlite", [3, 39, 0], "SQLite check failed"),
    ("sqlite_works", False, "SQLite check failed"),
])
def test_rejects_runtime_file_and_sqlite_mismatches(runtime, field, value, message):
    runtime[2][field] = value
    with pytest.raises(deploy.DeployError, match=message):
        deploy.approved_runtime()


def test_probe_identifies_the_real_interpreter_and_symbol_provider(tmp_path):
    executable = Path(sys.executable).resolve(strict=True)
    library = Path(sysconfig.get_config_var("LIBDIR")) / sysconfig.get_config_var("LDLIBRARY")
    alias = tmp_path / "python-alias"
    alias.symlink_to(executable)

    def probe(expected_executable, expected_library):
        result = subprocess.check_output(
            (str(executable), "-I", "-S", "-B", "-c", deploy.RUNTIME_PROBE,
             str(expected_executable), str(expected_library)),
            env=deploy.PYTHON_ENV, timeout=10,
        )
        return json.loads(result)

    evidence = probe(alias, library)
    assert evidence["base_executable_matches"]
    assert evidence["core_provider"] in {"executable", "library"}
    assert evidence["sqlite_works"]

    mismatch = probe(tmp_path / "missing-executable", tmp_path / "missing-library")
    assert not mismatch["base_executable_matches"]
    assert mismatch["core_provider"] is None


@pytest.mark.parametrize("index", [0, 1])
def test_rejects_modified_files_before_execution(runtime, index):
    path = runtime[index]
    mode = path.stat().st_mode & 0o777
    path.chmod(mode | 0o200)
    path.write_bytes(b"mutated")
    path.chmod(mode)
    with pytest.raises(deploy.DeployError, match="digest differs"):
        deploy.approved_runtime()
    assert not runtime[3]


def test_rejects_unprovisioned_interpreter(runtime, monkeypatch):
    executable = runtime[0]
    monkeypatch.setenv("APP_PYTHON", str(executable.parent / "missing/bin/python3.14"))
    with pytest.raises(deploy.DeployError, match="not provisioned"):
        deploy.approved_runtime()
    assert not runtime[3]


def test_rejects_wrong_host_abi_before_execution(runtime, monkeypatch):
    monkeypatch.setattr(deploy.os, "confstr", lambda _: "glibc 2.41")
    with pytest.raises(deploy.DeployError, match="runtime host ABI"):
        deploy.approved_runtime()
    assert not runtime[3]

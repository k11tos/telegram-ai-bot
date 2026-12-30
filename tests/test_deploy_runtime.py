"""Fail-closed tests for the production interpreter gate."""

import hashlib
import json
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
        "base_executable": str(executable),
        "abi": "cpython-314-aarch64-linux-gnu",
        "sqlite": [3, 40, 1],
    }
    calls = []

    def run(command, message, *, env, capture):
        calls.append(command[0])
        assert command[:4] == (str(executable), "-I", "-S", "-B")
        assert command[-1] == str(library)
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
    ("base_prefix", "/elsewhere"),
    ("base_executable", "/usr/bin/python3"),
    ("sqlite", [3, 39, 0]),
])
def test_rejects_unapproved_probe(runtime, field, value):
    runtime[2][field] = value
    with pytest.raises(deploy.DeployError, match="interpreter identity differs"):
        deploy.approved_runtime()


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

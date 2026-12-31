"""Execute the workflow's approval gates with local Git repositories."""

import os
from pathlib import Path
import re
import subprocess
from textwrap import dedent

import pytest


DEPLOY = Path(__file__).resolve().parents[1] / ".github/workflows/deploy.yml"
DEPENDENCY_DIGEST = "b" * 64


def deploy_step(step_id):
    steps = DEPLOY.read_text().split("\n      - name: ")
    return next(step for step in steps if f"\n        id: {step_id}\n" in step)


def run_step(step_id, root, cwd, **inputs):
    output = root / f"{step_id}.output"
    script = dedent(deploy_step(step_id).split("        run: |\n", 1)[1])
    result = subprocess.run(
        ["bash", "-c", script],
        cwd=cwd,
        env={
            "PATH": os.defpath, "HOME": str(root), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull, "GITHUB_OUTPUT": str(output), **inputs,
        },
        capture_output=True, text=True, timeout=15, check=False,
    )
    values = {}
    if output.exists():
        values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    return result, values


def validate(root, approved_sha):
    approval = {} if approved_sha is None else {"INPUT_APPROVED_COMMIT_SHA": approved_sha}
    return run_step(
        "validate", root, root, **approval,
        INPUT_APP_DEPENDENCIES_SHA256=DEPENDENCY_DIGEST, INPUT_APP_DIR="/opt/synthetic-bot",
        PI_HOST="fixture.invalid", PI_USER="fixture", PI_SSH_KEY="synthetic",
    )


def test_workflow_wires_required_approval_before_connection():
    workflow = DEPLOY.read_text()
    assert re.search(r"(?m)^      approved_commit_sha:\n(?:        .*\n)*        required: true$", workflow)
    assert "INPUT_APPROVED_COMMIT_SHA: ${{ inputs.approved_commit_sha }}" in deploy_step("validate")
    assert "APPROVED_COMMIT_SHA: ${{ steps.validate.outputs.approved_commit_sha }}" in deploy_step("target")
    assert workflow.index("id: target") < workflow.index("- name: Connect to Tailscale")
    assert "COMMIT_SHA: ${{ steps.target.outputs.sha }}" in workflow


@pytest.mark.parametrize("approval", [None, "", "a" * 39, "A" * 40, "g" * 40])
def test_rejects_missing_or_invalid_source_approval(tmp_path, approval):
    result, outputs = validate(tmp_path, approval)
    assert result.returncode == 1
    assert "approved_commit_sha must be a full lowercase" in result.stderr
    assert outputs == {}


def test_branch_tip_must_equal_approved_sha_even_with_identical_requirements(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    checkout = tmp_path / "checkout"

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
            cwd=tmp_path,
            env={"PATH": os.defpath, "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1",
                 "GIT_CONFIG_GLOBAL": os.devnull},
            text=True, stderr=subprocess.DEVNULL, timeout=15,
        ).strip()

    git("init", "-b", "main", str(origin))
    (origin / "requirements.txt").write_text("example==1.0\n")
    (origin / "app.py").write_text("VERSION = 'reviewed'\n")
    git("-C", str(origin), "add", "requirements.txt", "app.py")
    git("-C", str(origin), "commit", "-m", "Reviewed application")
    reviewed = git("-C", str(origin), "rev-parse", "HEAD")
    git("clone", str(origin), str(checkout))
    (origin / "app.py").write_text("VERSION = 'new'\n")
    git("-C", str(origin), "commit", "-am", "Changed code with identical requirements")
    tip = git("-C", str(origin), "rev-parse", "HEAD")

    result, values = validate(tmp_path, reviewed)
    assert result.returncode == 0, result.stderr
    assert values["approved_commit_sha"] == reviewed
    assert values["app_dependencies_sha256"] == DEPENDENCY_DIGEST
    result, outputs = run_step(
        "target", tmp_path, checkout, BRANCH=values["branch"],
        APPROVED_COMMIT_SHA=values["approved_commit_sha"],
    )
    assert result.returncode == 1
    assert f"tip {tip} differs from approved commit {reviewed}" in result.stderr
    assert outputs == {}

    result, outputs = run_step("target", tmp_path, checkout, BRANCH="main", APPROVED_COMMIT_SHA=tip)
    assert result.returncode == 0, result.stderr
    assert outputs == {"sha": tip}

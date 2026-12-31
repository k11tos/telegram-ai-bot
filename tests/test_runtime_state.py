"""Read and write a synthetic state file on both supported runtimes."""

import json
import os
from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
ROUND_TRIP = """
import json
import logging
import os
from pathlib import Path
import sys
from types import ModuleType

# The document mode normalizer imports httpx for its separate download path.
sys.modules["httpx"] = ModuleType("httpx")
sys.path.insert(0, sys.argv[1])
from state_store import load_bot_state, save_bot_state

path = Path(sys.argv[2])
assert path.parent == Path.cwd()
def local_paths_only(event, args):
    if event.startswith(("socket.", "subprocess.")):
        raise RuntimeError(event)
    if event in {"open", "os.rename", "os.mkdir"}:
        paths = args[:2] if event == "os.rename" else args[:1]
        for name in paths:
            if isinstance(name, (str, bytes)):
                assert Path(os.fsdecode(name)).resolve() in {path, path.with_suffix(".json.tmp"), path.parent}

sys.addaudithook(local_paths_only)
logger = logging.getLogger("synthetic-state")
load = lambda: load_bot_state(str(path), lambda name: name.strip().lower(), "default", 10, logger)
if sys.argv[3] == "invalid":
    path.write_text("{", encoding="utf-8")
    assert not any(load().values())
else:
    state = load()
    before = path.stat().st_ino
    save_bot_state(str(path), str(path.parent), *state.values(), logger)
    assert path.stat().st_ino != before
    assert not path.with_suffix(".json.tmp").exists()
    assert load() == state
    print(path.read_text(encoding="utf-8"))
"""


def test_bot_state_across_host_and_application_runtimes(tmp_path):
    host = os.environ.get("TEST_HOST_PYTHON")
    app = os.environ.get("TEST_APP_PYTHON")
    if not (host and app):
        pytest.skip("cross-runtime check requires TEST_HOST_PYTHON and TEST_APP_PYTHON")

    state = tmp_path / "bot_state.json"
    state.write_text(json.dumps({
        "conversations": {
            "1": ["안녕하세요", 0],
            "2": {" Work ": ["π"], "side": ["📝"], "bad": {"unexpected": 1}},
            "bad": ["ignored"],
        },
        "active_sessions": {"2": " Work ", "bad": "ignored"},
        "selected_models": {"1": "model-id", "bad": "ignored"},
        "selected_presets": {"2": "preset-id", "3": None},
        "document_summary_modes": {"2": "summary", "bad": "ignored"},
    }, ensure_ascii=False), encoding="utf-8")

    def exercise(python, mode="roundtrip"):
        result = subprocess.run(
            [str(Path(python).resolve(strict=True)), "-I", "-B", "-c", ROUND_TRIP, str(ROOT), str(state), mode],
            env={"PATH": os.defpath, "HOME": str(tmp_path), "LOCAL_DATA_DIR": str(tmp_path)},
            cwd=tmp_path, capture_output=True, text=True, timeout=10,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout

    baseline = json.loads(exercise(host))
    assert baseline["conversations"] == {"1": {"default": ["안녕하세요"]},
                                         "2": {"work": ["π"], "side": ["📝"]}}
    assert baseline["active_sessions"]["2"] == "work"
    assert baseline["selected_models"] == {"1": "model-id"}
    assert baseline["selected_presets"] == {"2": "preset-id"}
    assert baseline["document_summary_modes"] == {"2": "summary"}
    assert json.loads(exercise(app)) == baseline
    assert json.loads(exercise(host)) == baseline
    exercise(app, "invalid")
    exercise(host, "invalid")

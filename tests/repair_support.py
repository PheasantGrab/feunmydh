"""Isolated fixtures. Never read live config or start editors, installers or a tunnel."""
import functools
import hashlib
import importlib.util
import inspect
import json
import os
import sys
import subprocess
import tempfile
import uuid
from pathlib import Path
from unittest import mock

import anyio

APP = Path(__file__).resolve().parent.parent
SERVER = APP / "server"
if str(SERVER) not in sys.path:
    sys.path.insert(0, str(SERVER))
_DEFAULT_TEMP = Path(os.environ.get("LOCALAPPDATA", tempfile.gettempdir())) / "Temp" / "opencode" if os.name == "nt" else Path(tempfile.gettempdir())
TEMP = Path(os.environ.get("PCBRIDGE_TEST_TEMP") or _DEFAULT_TEMP)
SAFE_COMMANDS = {}


def temporary():
    return tempfile.TemporaryDirectory(prefix="pcbridge_repair_", dir=str(TEMP))


def load_source(name, root):
    spec = importlib.util.spec_from_file_location("repair_" + name + "_" + uuid.uuid4().hex, SERVER / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(os.environ, {"PCBRIDGE_ROOT": str(root)}):
        spec.loader.exec_module(module)
    return module


def load_server(container, **overrides):
    root = Path(container) / "bridge"
    work = root / "workspace"
    work.mkdir(parents=True, exist_ok=True)
    config = {"workspace": str(work), "secret": "repair-test-token-" + "x" * 32, "token_auth": True,
              "full_disk": False, "enable_internet": True, "enable_shell": True, "ctrl_port": 0,
              "enable_blender": False, "enable_godot": False, "enable_unreal": False, "enable_unity": False,
              "enable_roblox": False, "enable_screen": False, "enable_input": False, "enable_desktop": False,
              "blender_path": sys.executable, "godot_path": sys.executable}
    config.update(overrides)
    (root / "config.json").write_text(json.dumps(config), encoding="utf-8")
    return load_source("server", root)


def close_server(module):
    module._stop_all_jobs()
    module.log.removeHandler(module._log_handler)
    module._log_handler.close()


def call(fn, **kwargs):
    return anyio.run(functools.partial(fn, **kwargs)) if inspect.iscoroutinefunction(fn) else fn(**kwargs)


def safe_argv(root, code):
    script = Path(root) / ("pcbridge_repair_stub_" + uuid.uuid4().hex + ".py")
    script.write_text(code, encoding="utf-8")
    argv = [sys.executable, "-B", "-u", str(script)]
    SAFE_COMMANDS[subprocess.list2cmdline(argv)] = (script, hashlib.sha256(script.read_bytes()).hexdigest())
    return argv

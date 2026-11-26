# Python that runs INSIDE Unreal Engine 5 (PythonScriptPlugin). Placeholders are replaced with str.replace.

# These helpers are embedded in both scripts: Unreal's Python cannot import the
# bridge's virtual environment or server helpers.
_FILE_IO = r'''import json
import os
import re
import stat
import uuid
from pathlib import Path


def _checked_id(rid):
    if not isinstance(rid, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", rid):
        raise ValueError("Invalid PC Bridge request id")
    return rid


def _checked_path(path, root=None):
    raw = str(path)
    if "\0" in raw or os.name == "nt" and raw.replace("/", "\\").startswith(("\\\\?\\", "\\\\.\\", "\\??\\")):
        raise ValueError("PC Bridge paths must not use device namespaces")
    path = Path(raw)
    if os.name == "nt":
        if path.drive and not path.is_absolute():
            raise ValueError("PC Bridge drive-relative paths are not allowed")
        for part in path.parts[1:] if path.is_absolute() else path.parts:
            if part in (".", ".."):
                continue
            if ":" in part or part.rstrip(" .") != part or re.match(r"^(con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³]|conin\$|conout\$)(?:\.|$)", part, re.I):
                raise ValueError("Ambiguous PC Bridge path")
    path = Path(os.path.abspath(path))
    if root is not None:
        root = Path(os.path.abspath(root))
        if path != root and root not in path.parents:
            raise ValueError("PC Bridge path is outside its runtime directory")
    for item in (path, *path.parents):
        try:
            info = os.lstat(item)
        except FileNotFoundError:
            continue
        if getattr(info, "st_file_attributes", 0) & 0x400 or stat.S_ISLNK(info.st_mode):
            raise ValueError("PC Bridge paths must not be links or junctions")
        if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
            raise ValueError("PC Bridge hard-linked files are not supported")
    return path


def _script_file(directory, rid, path):
    expected = _checked_path(Path(directory) / (_checked_id(rid) + ".py"), directory)
    if _checked_path(path, directory) != expected or not expected.is_file():
        raise ValueError("PC Bridge script must match the request id")
    if expected.stat().st_size > 1000000:
        raise ValueError("PC Bridge script is too large")
    return expected


def _read_text(path, limit):
    with _checked_path(path).open("rb") as file:
        raw = file.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("PC Bridge input is too large")
    return raw.decode("utf-8-sig")


def _write_json(path, value, root, exclusive=False):
    path = _checked_path(path, root)
    if exclusive and path.exists():
        raise FileExistsError("PC Bridge result already exists")
    tmp = _checked_path(path.with_name("." + path.name + "." + uuid.uuid4().hex + ".tmp"), root)
    path.parent.mkdir(parents=True, exist_ok=True)
    created = False
    try:
        with tmp.open("x", encoding="utf-8") as file:
            created = True
            json.dump(value, file, ensure_ascii=False)
            file.flush()
            os.fsync(file.fileno())
        _checked_path(path, root)
        if exclusive and path.exists():
            raise FileExistsError("PC Bridge result already exists")
        os.replace(tmp, path)
    finally:
        if created:
            try:
                tmp.unlink()
            except OSError:
                pass


'''

LISTENER = _FILE_IO + r'''# PC Bridge listener (installed by the Notion agent bridge). Lets the agent run Python in the OPEN Unreal Editor:
# requests come as Saved/PCBridge/requests/*.json, results go to Saved/PCBridge/results/<id>.json.
# Every request is one undo step (Ctrl+Z in the editor). Safe to delete: the bridge reinstalls it when needed.
import io
import json
import os
import sys
import time
import traceback

import unreal

VERSION = "__VERSION__"
ROOT = _checked_path(Path(unreal.Paths.convert_relative_path_to_full(unreal.Paths.project_saved_dir())) / "PCBridge")
REQ = _checked_path(ROOT / "requests", ROOT)
RES = _checked_path(ROOT / "results", ROOT)
SCRIPTS = _checked_path(ROOT / "scripts", ROOT)
_state = {"next": 0.0, "beat": 0.0, "busy": False}


class _Tee(io.TextIOBase):
    def __init__(self, orig, buf):
        self.orig, self.buf = orig, buf

    def write(self, s):
        remaining = max(0, 200000 - self.buf.tell())
        if remaining:
            self.buf.write(s[:remaining])
        try:
            self.orig.write(s)
        except Exception:
            pass
        return len(s)

    def flush(self):
        try:
            self.orig.flush()
        except Exception:
            pass


def _jsonable(v):
    try:
        json.dumps(v)
        return v
    except Exception:
        return repr(v)[:20000]


def write_result(rid, ok, out, err, data=None):
    path = _checked_path(RES / (_checked_id(rid) + ".json"), RES)
    _write_json(path, {"ok": ok, "log": out, "error": err, "result": _jsonable(data),
                      "unreal": unreal.SystemLibrary.get_engine_version(), "mode": "live"}, RES, exclusive=True)


def run_file(rid, path, transaction=True):
    rid = _checked_id(rid)
    path = _script_file(SCRIPTS, rid, path)
    result = _checked_path(RES / (rid + ".json"), RES)
    if result.exists():
        raise FileExistsError("PC Bridge result already exists")
    src = _read_text(path, 1000000)
    buf = io.StringIO()
    err = None
    g = {"__name__": "__main__", "unreal": unreal}
    old_out, old_err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = _Tee(old_out, buf), _Tee(old_err, buf)
    try:
        code = compile(src, "agent_code", "exec")
        if transaction:
            with unreal.ScopedEditorTransaction("PC Bridge: Notion agent"):
                exec(code, g)
        else:
            exec(code, g)
    except SystemExit:
        pass
    except Exception:
        err = traceback.format_exc()
    finally:
        sys.stdout, sys.stderr = old_out, old_err
    if err:
        unreal.log_error("[PC Bridge] " + err)
    write_result(rid, err is None, buf.getvalue(), err, g.get("RESULT"))


def _beat():
    try:
        _write_json(ROOT / "listener.json",
                    {"version": VERSION, "unreal": unreal.SystemLibrary.get_engine_version(), "pid": os.getpid(),
                     "t": time.time()}, ROOT)
    except Exception:
        pass


def _tick(_dt):
    now = time.time()
    if now >= _state["beat"]:
        _state["beat"] = now + 2
        _beat()
    if now < _state["next"] or _state["busy"]:
        return
    _state["next"] = now + 0.4
    try:
        names = sorted(n for n in os.listdir(_checked_path(REQ, ROOT)) if n.endswith(".json"))
    except (OSError, ValueError):
        return
    for name in names:
        try:
            rid = _checked_id(name[:-5])
            p = _checked_path(REQ / name, REQ)
            r = json.loads(_read_text(p, 65536))
            if not isinstance(r, dict) or r.get("id") != rid or not isinstance(r.get("transaction", True), bool):
                raise ValueError("Invalid PC Bridge request")
            script = _script_file(SCRIPTS, rid, r["script"])
            result = _checked_path(RES / (rid + ".json"), RES)
            if result.exists():
                raise FileExistsError("PC Bridge result already exists")
        except Exception:
            continue
        try:
            _checked_path(p, REQ).unlink()  # claim before execution; failed removal must never replay code
        except (OSError, ValueError):
            continue
        _state["busy"] = True
        try:
            run_file(rid, script, r.get("transaction", True))
        except Exception as error:
            try:
                write_result(rid, False, "", type(error).__name__)
            except Exception:
                unreal.log_error("[PC Bridge] request failed: " + type(error).__name__)
        finally:
            _state["busy"] = False
            try:
                _checked_path(script, SCRIPTS).unlink()
            except Exception:
                pass
        return  # one request per tick keeps the editor responsive


def start():
    cmd = unreal.SystemLibrary.get_command_line().lower()
    if "-run=" in cmd or "-nullrhi" in cmd:  # commandlets / hidden runs: no listener
        return
    paths = [_checked_path(path, ROOT) for path in (REQ, RES, SCRIPTS, ROOT / "listener.json")]
    for directory in paths[:3]:
        directory.mkdir(parents=True, exist_ok=True)
    old = getattr(sys, "_pcbridge_tick", None)
    if old is not None:
        try:
            unreal.unregister_slate_post_tick_callback(old)
        except Exception:
            pass
    sys._pcbridge_tick = unreal.register_slate_post_tick_callback(_tick)
    _beat()
    unreal.log("[PC Bridge] listener " + VERSION + " is running - the Notion agent can work in this editor")


start()
'''

INIT_LINE = "import pcbridge_listener  # PC Bridge: lets the Notion agent run Python in this editor\n"

WRAPPER = _FILE_IO + r'''# Temporary script from PC Bridge (Notion agent), hidden run without the editor window.
import io
import json
import os
import sys
import traceback

import unreal

RID = __RID__
CODE = __CODE__
RES = __RES__
RID = _checked_id(RID)
RES = _checked_path(RES)
CODE = _script_file(RES.parent / "scripts", RID, CODE)
RESULT_FILE = _checked_path(RES / (RID + ".json"), RES)
if RESULT_FILE.exists():
    raise FileExistsError("PC Bridge result already exists")
SOURCE = _read_text(CODE, 1000000)
buf = io.StringIO()
err = None
g = {"__name__": "__main__", "unreal": unreal}
old_out, old_err = sys.stdout, sys.stderr


class _Tee(io.TextIOBase):
    def __init__(self, orig):
        self.orig = orig

    def write(self, s):
        remaining = max(0, 200000 - buf.tell())
        if remaining:
            buf.write(s[:remaining])
        try:
            self.orig.write(s)
        except Exception:
            pass
        return len(s)


sys.stdout, sys.stderr = _Tee(old_out), _Tee(old_err)
try:
    exec(compile(SOURCE, "agent_code", "exec"), g)
except SystemExit:
    pass
except Exception:
    err = traceback.format_exc()
finally:
    sys.stdout, sys.stderr = old_out, old_err
if err:
    unreal.log_error("[PC Bridge] " + err)
data = g.get("RESULT")
try:
    json.dumps(data)
except Exception:
    data = repr(data)[:20000]
_write_json(RESULT_FILE, {"ok": err is None, "log": buf.getvalue(), "error": err, "result": data,
                          "unreal": unreal.SystemLibrary.get_engine_version(), "mode": "batch"}, RES, exclusive=True)
'''

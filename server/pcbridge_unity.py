"""Optional loopback-only CoplayDev/MCP for Unity proxy and locally invoked installer."""
import argparse
from datetime import timedelta
import json
from pathlib import Path
import re
import stat
import sys
import time
import urllib.parse
import uuid

from pcbridge_privacy import install_private_logging

install_private_logging()

import anyio
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from pydantic import AnyUrl

import os


def is_reparse(p):
    try:
        info = os.lstat(p)
    except FileNotFoundError:
        return False
    return bool(getattr(info, "st_file_attributes", 0) & 0x400) or stat.S_ISLNK(info.st_mode)


def checked_path(path):
    raw = os.path.expanduser(str(path))
    if "\0" in raw or os.name == "nt" and raw.replace("/", "\\").startswith(("\\\\?\\", "\\\\.\\", "\\??\\")):
        raise ValueError("Unity paths must not use Win32 device namespaces or NUL characters")
    path = Path(raw)
    if os.name == "nt":
        if path.drive and not path.is_absolute():
            raise ValueError("Unity drive-relative paths are not supported")
        for part in path.parts[1:] if path.is_absolute() else path.parts:
            if part in (".", ".."):
                continue
            if ":" in part or part.rstrip(" .") != part or re.match(r"^(con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³]|conin\$|conout\$)(?:\.|$)", part, re.I):
                raise ValueError("Unity paths must not use ambiguous Win32 names or alternate streams")
    path = Path(os.path.abspath(path))
    for item in (path, *path.parents):
        if is_reparse(item):
            raise ValueError("Unity paths must not be links or junctions")
    if path.is_file() and path.stat().st_nlink > 1:
        raise ValueError("Unity hard-linked files are ambiguous aliases and are not supported")
    return path


def atomic_write(path, data):
    path = checked_path(path)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    created = False
    try:
        with tmp.open("xb") as fh:
            created = True
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        checked_path(path)
        os.replace(tmp, path)
    finally:
        if created:
            try:
                tmp.unlink()
            except OSError:
                pass


def text_bytes(text, like=b""):
    nl = "\r\n" if b"\r\n" in like else "\n"
    body = text.replace("\r\n", "\n").replace("\n", nl).encode("utf-8")
    return (b"\xef\xbb\xbf" if like.startswith(b"\xef\xbb\xbf") else b"") + body

UNITY_VERSION = "10.3.0"
PACKAGE_ID = "com.coplaydev.unity-mcp"
PACKAGE_URL = "https://github.com/CoplayDev/unity-mcp.git?path=/MCPForUnity#v" + UNITY_VERSION


def local_url(url):
    value = urllib.parse.urlsplit(url)
    host = value.hostname
    if host == "localhost":
        host = "127.0.0.1"  # Never resolve localhost through DNS or a proxy.
    if value.scheme not in ("http", "https") or host not in ("127.0.0.1", "::1"):
        raise ValueError("Unity MCP must use a loopback URL: http://127.0.0.1:8080/mcp")
    if value.username or value.password or value.query or value.fragment or value.path.rstrip("/") != "/mcp":
        raise ValueError("Unity endpoint must end in /mcp, with no credentials, query or fragment")
    port = value.port or (443 if value.scheme == "https" else 80)
    if not 1 <= port <= 65535:
        raise ValueError("Unity port must be 1..65535")
    authority = f"[{host}]:{port}" if host == "::1" else f"{host}:{port}"
    return urllib.parse.urlunsplit((value.scheme, authority, "/mcp", "", ""))


class UnityProxy:
    def __init__(self, url, instance=""):
        self.url = local_url(url)
        self.instance = instance

    async def request(self, operation, *, name="", arguments=None, uri="", timeout=30, instance="",
                      use_default_instance=True, endpoint=None):
        if not 1 <= timeout <= 300:
            raise ValueError("Unity timeout must be 1..300 seconds")
        selected = (instance or self.instance) if use_default_instance else instance
        endpoint = local_url(self.url if endpoint is None else endpoint)
        arguments = json.loads(json.dumps(arguments or {}))
        # No environment proxies, no OAuth, no LLM sampling, no remote approval callbacks.
        async def validate_request(request):
            if local_url(str(request.url)) != endpoint:
                raise ValueError("Unity attempted to redirect outside its configured endpoint")
        with anyio.fail_after(timeout):
            async with httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                        timeout=httpx.Timeout(10, read=timeout),
                                        event_hooks={"request": [validate_request]}) as client:
                async with streamable_http_client(endpoint, http_client=client) as (read, write, _):
                    async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=timeout)) as session:
                        initialized = await session.initialize()
                        if operation == "status":
                            result = {"mcp_reachable": True, "server": initialized.serverInfo.model_dump(mode="json"),
                                      "endpoint": endpoint, "package_version": UNITY_VERSION,
                                      "editor_verified": False,
                                      "hint": "MCP availability is not proof of an active Editor. Read unity://instances to inspect connected projects"}
                        else:
                            if selected:
                                routing = await session.call_tool("set_active_instance", {"instance": selected})
                                if routing.isError:
                                    return {"isError": True, "routing": routing.model_dump(mode="json")}
                            if operation == "tools":
                                result = (await session.list_tools()).model_dump(mode="json")
                            elif operation == "resources":
                                result = (await session.list_resources()).model_dump(mode="json")
                            elif operation == "read":
                                result = (await session.read_resource(AnyUrl(uri))).model_dump(mode="json")
                            elif operation == "call":
                                if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", name):
                                    raise ValueError("Invalid Unity tool name")
                                if len(json.dumps(arguments or {}, ensure_ascii=True)) > 256000:
                                    raise ValueError("Unity arguments exceed 256 KB")
                                reply = await session.call_tool(name, arguments or {})
                                result = reply.model_dump(mode="json")
                                # Session-scoped selection is repeated in each new session.
                                if name == "set_active_instance" and not reply.isError:
                                    self.instance = str((arguments or {}).get("instance", ""))
                            else:
                                raise ValueError("Unknown Unity operation")
                        if len(json.dumps(result, ensure_ascii=True)) > 4 * 1024 * 1024:
                            raise ValueError("Unity response exceeds 4 MiB; request a smaller result")
                        return result


def inspect_project(project):
    root = checked_path(project)
    assets = checked_path(root / "Assets")
    version = checked_path(root / "ProjectSettings" / "ProjectVersion.txt")
    manifest = checked_path(root / "Packages" / "manifest.json")
    if not assets.is_dir() or not version.is_file() or not manifest.is_file():
        raise ValueError("Select a Unity project containing Assets, Packages/manifest.json and ProjectSettings/ProjectVersion.txt")
    if manifest.stat().st_size > 1024 * 1024:
        raise ValueError("Unity manifest is too large")
    with manifest.open("rb") as fh:
        raw = fh.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("Unity manifest is too large")
    value = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(value, dict) or not isinstance(value.get("dependencies"), dict):
        raise ValueError("Unity manifest has no dependencies object")
    return root, manifest, raw, value


def install_project(project, backup_root):
    """No downloads or editor launch: add the pinned package after a local caller's Yes."""
    root, manifest, raw, value = inspect_project(project)
    current = value["dependencies"].get(PACKAGE_ID)
    if current == PACKAGE_URL:
        return {"changed": False, "project": str(root), "package": PACKAGE_URL, "reason": "Pinned package already present"}
    if current:
        raise ValueError("A different Unity MCP package/version is already present. Change it locally in Package Manager; it was not overwritten")
    backups = checked_path(backup_root)
    backups.mkdir(parents=True, exist_ok=True)
    backup = checked_path(backups / (time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8] + ".manifest.json"))
    if backup.exists():
        raise FileExistsError("Unity manifest backup already exists")
    atomic_write(backup, raw)
    value["dependencies"][PACKAGE_ID] = PACKAGE_URL
    with checked_path(manifest).open("rb") as fh:
        current_raw = fh.read(1024 * 1024 + 1)
    if current_raw != raw:
        raise ValueError("Unity manifest changed during installation; it was not overwritten")
    atomic_write(manifest, text_bytes(json.dumps(value, indent=2, ensure_ascii=False) + "\n", raw))
    return {"changed": True, "project": str(root), "backup": str(backup), "package": PACKAGE_URL,
            "hint": "Open the project in Unity; Package Manager will download the pinned package. Window > MCP for Unity > HTTP > Start Server (loopback only)"}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--project")
    parser.add_argument("--install", action="store_true")
    parser.add_argument("--url", default="http://127.0.0.1:8080/mcp")
    parser.add_argument("--instance", default="")
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parent.parent
    try:
        if args.install:
            if not args.project:
                raise ValueError("Project is required")
            result = install_project(args.project, root / ".unity-backups")
        else:
            proxy = UnityProxy(args.url, args.instance)
            result = anyio.run(lambda: proxy.request("status", timeout=8))
        result["ok"] = True
        code = 0
    except Exception as exc:
        result = {"ok": False, "error": str(exc)[:1000]}
        code = 1
    atomic_write(args.output, json.dumps(result, ensure_ascii=True).encode("ascii"))
    return code


if __name__ == "__main__":
    sys.exit(main())

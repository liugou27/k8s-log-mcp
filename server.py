"""Read-only Kubernetes log MCP server (stdio) built on the official Python SDK.

Authentication is delegated entirely to kubectl / kubeconfig — no cloud-vendor
or in-house API. Three tools let an agent discover namespaces, find pods and
read container logs with entry-aware filtering. All kubectl calls are read-only.

Start: python3 server.py
"""

from __future__ import annotations

import functools
import json
import logging
import os
import re
import subprocess
import sys
import traceback
from datetime import datetime
from typing import Any

from mcp.server.fastmcp import FastMCP

from log_filter import (
    DEFAULT_GREP,
    DEFAULT_SINCE,
    DEFAULT_TAIL,
    LogFilterError,
    filter_log,
    truncate_log,
)

KUBECTL = os.environ.get("KUBECTL_BIN", "kubectl")
CALL_TIMEOUT = int(os.environ.get("K8S_CALL_TIMEOUT", "90"))

logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("k8s-log-mcp")

mcp = FastMCP("k8s-log")


class KubectlError(Exception):
    """A kubectl command failed."""


# Kubernetes resource names (DNS-1123 subdomain / label value). Rejecting names
# with a leading '-' also prevents them being parsed as kubectl flags.
_NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$")


def _resource_name(value: str, label: str) -> str:
    name = (value or "").strip()
    if not name or not _NAME_RE.fullmatch(name) or len(name) > 253:
        raise LogFilterError(
            f"Invalid {label} [{value!r}]: use lowercase letters, digits, '-' and '.', "
            "starting with a letter or digit."
        )
    return name


def _kubectl_since(since: str | None) -> list[str]:
    """Push the lower time bound into kubectl so it does not stream all history."""
    if not since or not since.strip():
        return []
    text = since.strip()
    if re.fullmatch(r"\d+[smhd]", text, re.I):
        return [f"--since={text}"]
    fmt = None
    for candidate in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(text, candidate)
            fmt = candidate
            break
        except ValueError:
            continue
    if fmt is None:
        try:
            dt = datetime.strptime(text, "%H:%M").replace(
                year=datetime.now().year,
                month=datetime.now().month,
                day=datetime.now().day,
            )
        except ValueError:
            return []  # invalid value is rejected later by filter_log
    offset = datetime.now().astimezone().utcoffset()
    tz = "+00:00" if offset is None else (
        f"{'+' if offset.total_seconds() >= 0 else '-'}"
        f"{abs(offset.seconds) // 3600:02d}:{abs(offset.seconds) % 3600 // 60:02d}"
    )
    return [f"--since-time={dt.isoformat()}{tz}"]


def _err(msg: str) -> str:
    return json.dumps({"error": True, "message": msg}, ensure_ascii=False)


def _safe_call(fn):
    """Return readable errors without crashing the MCP protocol layer."""
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> str:
        try:
            return fn(*args, **kwargs)
        except (KubectlError, LogFilterError) as e:
            return _err(str(e))
        except Exception as e:  # noqa: BLE001 - keep protocol alive
            logger.error("unexpected error: %s\n%s", e, traceback.format_exc())
            return _err(f"execution failed: {e}")
    return wrapper


def kubectl_json(*args: str) -> Any:
    """Run a read-only kubectl command and parse its JSON output."""
    return json.loads(kubectl(*args))


def kubectl(*args: str) -> str:
    """Run kubectl with an argument list (never a shell) and a timeout.

    KUBECONFIG / context / credentials are read by kubectl itself, so this
    server holds no secrets. Every command used here only reads resources.
    """
    cmd = [KUBECTL, *args]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=CALL_TIMEOUT,
            check=False,
        )
    except FileNotFoundError as e:
        raise KubectlError(f"kubectl not found: {KUBECTL}") from e
    except subprocess.TimeoutExpired as e:
        raise KubectlError(f"kubectl timed out after {CALL_TIMEOUT}s: {' '.join(args)}") from e
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-800:]
        raise KubectlError(f"kubectl {' '.join(args)} failed: {detail}")
    return proc.stdout


@mcp.tool()
@_safe_call
def list_namespaces() -> str:
    """List all Kubernetes namespaces visible to the current kubeconfig context."""
    data = kubectl_json("get", "namespaces", "-o", "json")
    names = [item["metadata"]["name"] for item in data.get("items", [])]
    return json.dumps({"namespaces": names, "count": len(names)}, ensure_ascii=False)


@mcp.tool()
@_safe_call
def list_pods(namespace: str, app: str | None = None, phase: str | None = None) -> str:
    """List pods in a namespace with their phase and container names.

    Args:
        namespace: Kubernetes namespace.
        app: optional app label value (selector app=<value>) to narrow results.
        phase: optional pod phase to filter, e.g. Running.
    """
    ns = _resource_name(namespace, "namespace")
    args = ["get", "pods", "-n", ns, "-o", "json"]
    if app and app.strip():
        label_value = _resource_name(app.strip(), "app label value")
        args += ["-l", f"app={label_value}"]
    data = kubectl_json(*args)
    pods = []
    for item in data.get("items", []):
        p = item.get("status", {}).get("phase", "")
        if phase and p.lower() != phase.strip().lower():
            continue
        pods.append({
            "name": item["metadata"]["name"],
            "phase": p,
            "containers": [c["name"] for c in item.get("spec", {}).get("containers", [])],
        })
    return json.dumps(
        {"namespace": namespace, "pods": pods, "count": len(pods)}, ensure_ascii=False
    )


@mcp.tool()
@_safe_call
def container_logs(
    namespace: str,
    pod: str,
    container: str | None = None,
    grep: str = DEFAULT_GREP,
    since: str | None = DEFAULT_SINCE,
    until: str | None = None,
    tail: int = DEFAULT_TAIL,
    all_lines: bool = False,
) -> str:
    """Read a container's logs with entry-aware filtering.

    A timestamp line plus its following stack-trace lines form one entry;
    grep/since/until apply to whole entries so stack traces stay intact.

    Args:
        namespace: Kubernetes namespace.
        pod: pod name from list_pods.
        container: container name; omit for single-container pods.
        grep: case-insensitive regex over entries. '' disables; default ERROR|Exception.
        since: start of window, e.g. 30m / 2h / 1d or 'YYYY-MM-DD HH:MM:SS'.
               Empty string disables the lower bound. Default 2h.
        until: end of window, same formats as since.
        tail: tail lines from the API (default 500); ignored when since or all_lines is set.
        all_lines: fetch full logs without --tail.
    """
    ns = _resource_name(namespace, "namespace")
    pod_name = _resource_name(pod, "pod name")
    # Pod/container names are validated to start alphanumeric, so they can
    # never be parsed as kubectl flags; no shell is involved either.
    args = ["logs", "-n", ns, pod_name]
    if container and container.strip():
        args += ["-c", _resource_name(container, "container name")]
    # Push the time bound to the API server; keep tail only for unbounded reads.
    if since and since.strip():
        args += _kubectl_since(since)
    elif not all_lines:
        args += ["--tail", str(max(1, int(tail)))]
    raw = kubectl(*args)
    filtered = filter_log(
        raw,
        grep=grep or "",
        since=since or None,
        until=until or None,
    )
    log_text, truncated = truncate_log(filtered)
    return json.dumps(
        {
            "namespace": namespace,
            "pod": pod,
            "container": container or "(default)",
            "grep": grep,
            "since": since,
            "until": until,
            "truncated": truncated,
            "log": log_text,
        },
        ensure_ascii=False,
    )


if __name__ == "__main__":
    mcp.run(transport="stdio")

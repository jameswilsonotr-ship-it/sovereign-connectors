#!/usr/bin/env python3
"""
vesper_colab_mcp_streamable_http_bridge.py
Sovereign Streamable-HTTP Colab MCP Bridge for Vesper (Mcp Typescript Server On Vercel),
Olivia (Grok / Grok Bot), and Olette (O01).

Pinned for mcp[cli]>=1.8.0,<2 (verified live on 127.0.0.1:8788 with ~/.config/colab-cli/token.json).

`colab exec` does not accept a code string as a positional argument. Payloads are
written to a temp file and invoked as `colab exec --file <tmp> [--timeout N] [-s ID]`.
"""

import argparse
import contextlib
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
import uvicorn

STATE_DIR = Path(os.environ.get("COLAB_BRIDGE_STATE_DIR", Path.home() / ".local/share/vesper-colab-mcp"))
JOBS_DIR = STATE_DIR / "jobs"
JOBS_DIR.mkdir(parents=True, exist_ok=True)

BRIDGE_TOKEN = os.environ.get("COLAB_MCP_BRIDGE_TOKEN", "").strip()
IDLE_TIMEOUT_SEC = int(os.environ.get("COLAB_IDLE_TIMEOUT_SEC", "1800"))
COLAB_BIN = os.environ.get("COLAB_CLI_BIN", "colab")

_last_activity_ts = time.time()
_activity_lock = threading.Lock()

# Status lines look like: "[cd50a6] gpu-l4-s-... | Hardware: L4 | ... | Status: IDLE"
_SESSION_LINE_RE = re.compile(r"^\[([^\]]+)\]")


def _touch_activity() -> None:
    global _last_activity_ts
    with _activity_lock:
        _last_activity_ts = time.time()


def _session_flag(session_id: Optional[str]) -> List[str]:
    """Return `['-s', <id>]` when session_id is provided. Verified: `colab * --session|-s <str>`."""
    sid = (session_id or "").strip()
    return ["-s", sid] if sid else []


def build_colab_exec_args(
    file_path: str,
    timeout_sec: int | float,
    session_id: Optional[str] = None,
) -> List[str]:
    """Pure `colab exec` argv constructor. Does not run the CLI or allocate a GPU."""
    # Verified against `colab exec --help`: --file/-f, --timeout, --session/-s. No positional code arg.
    args: List[str] = ["exec", "--file", file_path, "--timeout", str(timeout_sec)]
    args.extend(_session_flag(session_id))
    return args


def build_colab_stop_args(session_id: Optional[str] = None) -> List[str]:
    """Pure `colab stop` argv constructor. Verified: `colab stop --session|-s <str>`."""
    return ["stop"] + _session_flag(session_id)


def build_colab_new_args(accelerator: str, session_id: Optional[str] = None) -> List[str]:
    """Pure `colab new` argv constructor. Verified: `colab new --gpu <T4|L4|...> --session|-s <str>`."""
    accel = accelerator.upper().strip()
    args: List[str] = ["new"] if accel == "CPU" else ["new", "--gpu", accel]
    args.extend(_session_flag(session_id))
    return args


def parse_session_ids(status_stdout: str) -> List[str]:
    """Extract session names from `colab status` / `colab sessions` stdout. Skip orphan `[?]` rows."""
    ids: List[str] = []
    for raw in (status_stdout or "").splitlines():
        m = _SESSION_LINE_RE.match(raw.strip())
        if not m:
            continue
        sid = m.group(1).strip()
        # Skip CLI banners like "[colab] No active sessions." and orphan "[?]" rows.
        if sid and sid not in {"?", "colab"}:
            ids.append(sid)
    return ids


def _run_colab_cli(args: list[str], timeout: int = 300) -> Dict[str, Any]:
    _touch_activity()
    cmd = [COLAB_BIN] + args
    env = os.environ.copy()
    # CRITICAL: Never set PYTHON_KEYRING_BACKEND=keyring.backends.null.Keyring — null keyring returns None
    # and causes google-colab-cli to overwrite ~/.config/colab-cli/token.json! Preserve default file fallback.
    env.pop("PYTHON_KEYRING_BACKEND", None)
    env.setdefault("COLAB_CLI_NO_UPDATE_CHECK", "1")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False, env=env)
        _touch_activity()
        return {
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "command": " ".join(cmd),
            "stdout": proc.stdout[-16000:],
            "stderr": proc.stderr[-8000:],
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "exit_code": 124,
            "command": " ".join(cmd),
            "error": f"Timed out after {timeout}s — use colab_start_background_job for long GPU passes.",
            "stdout": (exc.stdout or "")[-8000:] if isinstance(exc.stdout, str) else "",
        }


def _run_colab_exec_code(
    code: str,
    timeout_sec: int,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Write code to a secure temp .py and run `colab exec --file <tmp> ...`. Always unlink the temp file."""
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".py",
            delete=False,
            encoding="utf-8",
            prefix="vesper_colab_exec_",
        ) as tmp:
            tmp.write(code)
            if code and not code.endswith("\n"):
                tmp.write("\n")
            tmp_path = tmp.name
        args = build_colab_exec_args(tmp_path, timeout_sec, session_id)
        # Give the local subprocess a small buffer over `colab exec --timeout`.
        return _run_colab_cli(args, timeout=max(int(timeout_sec) + 15, 20))
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _stop_runtime(session_id: Optional[str] = None) -> Dict[str, Any]:
    """Stop one named session, or every session listed by `colab status` when session_id is omitted."""
    sid = (session_id or "").strip() or None
    if sid:
        res = _run_colab_cli(build_colab_stop_args(sid), timeout=60)
        res["session_id"] = sid
        return res
    status = _run_colab_cli(["status"], timeout=45)
    ids = parse_session_ids(status.get("stdout", "") or "")
    if not ids:
        return {
            "ok": True,
            "stopped": [],
            "message": "No active sessions.",
            "status": status,
        }
    results = []
    for sess in ids:
        r = _run_colab_cli(build_colab_stop_args(sess), timeout=60)
        r["session_id"] = sess
        results.append(r)
    return {
        "ok": all(bool(r.get("ok")) for r in results),
        "stopped": ids,
        "results": results,
        "status_before": status,
        "message": (
            f"Stopped {len(ids)} session(s) with `colab stop -s <session_id>`."
            if len(ids) > 1
            else f"Stopped session {ids[0]} with `colab stop -s`."
        ),
    }


def _idle_watchdog_loop() -> None:
    while True:
        time.sleep(60)
        with _activity_lock:
            idle_for = time.time() - _last_activity_ts
        running_jobs = [
            p for p in JOBS_DIR.glob("*.json")
            if json.loads(p.read_text(encoding="utf-8")).get("status") == "RUNNING"
        ]
        if running_jobs:
            _touch_activity()
            continue
        if idle_for >= IDLE_TIMEOUT_SEC:
            _stop_runtime()
            _touch_activity()


mcp = FastMCP(
    "vesper-sovereign-colab-mcp",
    # Bearer auth already guards /mcp. Disable DNS-rebinding Host checks so
    # Tailscale Funnel :8443 and trycloudflare slugs are both accepted.
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)



@mcp.tool()
def colab_status_and_quota() -> Dict[str, Any]:
    """Check headless Google Colab CLI auth state, active GPU runtime, and idle watchdog timer."""
    status = _run_colab_cli(["status"], timeout=45)
    with _activity_lock:
        idle_sec = round(time.time() - _last_activity_ts, 1)
    return {
        "cli_status": status,
        "idle_seconds": idle_sec,
        "auto_stop_after_idle_seconds": IDLE_TIMEOUT_SEC,
        "token_file_present": (Path.home() / ".config/colab-cli/token.json").exists(),
        "parsed_session_ids": parse_session_ids(status.get("stdout", "") or ""),
    }


@mcp.tool()
def colab_allocate_gpu(accelerator: str = "L4") -> Dict[str, Any]:
    """Allocate a fresh headless Colab GPU runtime (T4, L4, or A100) without any browser tab."""
    accel = accelerator.upper().strip()
    if accel not in {"T4", "L4", "A100", "CPU"}:
        return {"ok": False, "error": f"Unsupported accelerator {accel}; choose T4, L4, A100, or CPU."}
    return _run_colab_cli(build_colab_new_args(accel), timeout=180)


@mcp.tool()
def colab_exec_code(
    code: str,
    timeout_sec: int = 240,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Execute Python on the headless Colab runtime via `colab exec --file` (optional `-s session_id`)."""
    timeout = min(max(int(timeout_sec), 10), 540)
    return _run_colab_exec_code(code, timeout, session_id)


@mcp.tool()
def colab_start_background_job(
    job_name: str,
    shell_command: str,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Launch a detached background GPU job on Colab so MCP HTTP calls never hit 100s proxy timeouts."""
    _touch_activity()
    job_id = f"{int(time.time())}-{uuid.uuid4().hex[:8]}"
    job_file = JOBS_DIR / f"{job_id}.json"
    remote_log = f"/content/vesper_job_{job_id}.log"
    remote_rc = f"/content/vesper_job_{job_id}.rc"
    py_launcher = (
        "import subprocess; "
        f"cmd = {shell_command!r}; "
        f"proc = subprocess.Popen(['bash', '-lc', cmd + ' > {remote_log} 2>&1; echo $? > {remote_rc}'], start_new_session=True); "
        "print('LAUNCHED_PID=' + str(proc.pid))"
    )
    launch_res = _run_colab_exec_code(py_launcher, 60, session_id)
    meta = {
        "job_id": job_id,
        "job_name": job_name,
        "shell_command": shell_command,
        "session_id": (session_id or "").strip() or None,
        "remote_log": remote_log,
        "remote_rc": remote_rc,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "status": "RUNNING" if launch_res.get("ok") else "FAILED_TO_START",
        "launch_result": launch_res,
    }
    job_file.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return meta


@mcp.tool()
def colab_get_job_status(
    job_id: str,
    tail_lines: int = 60,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Poll status and tail live logs of a detached Colab GPU background job."""
    job_file = JOBS_DIR / f"{job_id}.json"
    if not job_file.exists():
        return {"ok": False, "error": f"Unknown job_id: {job_id}"}
    meta = json.loads(job_file.read_text(encoding="utf-8"))
    sid = (session_id or "").strip() or meta.get("session_id")
    probe = (
        "import pathlib; "
        f"rc_p = pathlib.Path({meta['remote_rc']!r}); "
        f"lg_p = pathlib.Path({meta['remote_log']!r}); "
        "rc = rc_p.read_text().strip() if rc_p.exists() else 'RUNNING'; "
        f"lines = lg_p.read_text(errors='replace').splitlines()[-{int(tail_lines)}:] if lg_p.exists() else []; "
        "print('JOB_RC=' + rc); print('\\n'.join(lines))"
    )
    res = _run_colab_exec_code(probe, 60, sid)
    stdout = res.get("stdout", "")
    if "JOB_RC=0" in stdout:
        meta["status"] = "SUCCEEDED"
    elif "JOB_RC=" in stdout and "JOB_RC=RUNNING" not in stdout:
        meta["status"] = "FAILED"
    job_file.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return {"job": meta, "probe": res}


@mcp.tool()
def colab_run_nttg_lane_b_latentsync(
    accelerator: str = "L4",
    steps: int = 30,
    guidance: float = 1.5,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    """One-call Cut 01 Colab L4 launcher for all 9 Lane-B sung shots (S01, S02, S04, S08, S11, S22, S24, S29, S34)."""
    accel = accelerator.upper().strip()
    if accel not in {"T4", "L4", "A100", "CPU"}:
        return {"ok": False, "error": f"Unsupported accelerator {accel}; choose T4, L4, A100, or CPU."}
    alloc = _run_colab_cli(build_colab_new_args(accel, session_id), timeout=180)
    if not alloc.get("ok"):
        return {"ok": False, "stage": "allocate_gpu", "detail": alloc}
    cmd = (
        "set -euo pipefail && mkdir -p /content/nttg && cd /content/nttg && pip install -q gdown && "
        "gdown --fuzzy 'https://drive.google.com/uc?id=140CI2KBNQ0Txq3zXFB2kk8Teav3cTddD' -O run_lane_b_latentsync_pass_v2.py && "
        "gdown --folder 'https://drive.google.com/drive/folders/1WWSLmHqkK3JF6SoRarHqx4sQ6YDcmrrl' -O /content/nttg/base_mp4s && "
        "gdown --folder 'https://drive.google.com/drive/folders/1YySsoIE7TvWvylRQtL59PLhCFvcHaCtQ' -O /content/nttg/padded_wavs && "
        "if [ ! -d /content/LatentSync ]; then git clone --depth 1 https://github.com/bytedance/LatentSync.git /content/LatentSync && "
        "pip install -q -r /content/LatentSync/requirements.txt huggingface_hub && "
        "huggingface-cli download ByteDance/LatentSync-1.6 --local-dir /content/LatentSync/checkpoints; fi && "
        f"python3 run_lane_b_latentsync_pass_v2.py --base-dir /content/nttg/base_mp4s --wav-dir /content/nttg/padded_wavs "
        f"--out-dir /content/nttg/lipsync_out --latentsync-repo /content/LatentSync --steps {int(steps)} --guidance {float(guidance)} && "
        "echo 'ALL_9_CLIPS_SYNCED'"
    )
    return colab_start_background_job("nttg_cut01_colab_9shots_latentsync", cmd, session_id=session_id)


@mcp.tool()
def colab_stop_runtime(session_id: Optional[str] = None) -> Dict[str, Any]:
    """Stop a named Colab session (`-s session_id`), or every listed session if omitted, so zero CUs burn."""
    return _stop_runtime(session_id)


class BearerAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if request.url.path == "/healthz":
            return await call_next(request)
        if BRIDGE_TOKEN:
            auth = request.headers.get("Authorization", "")
            path_secret = request.query_params.get("token", "")
            if auth != f"Bearer {BRIDGE_TOKEN}" and path_secret != BRIDGE_TOKEN:
                return JSONResponse({"error": "Unauthorized — missing Bearer COLAB_MCP_BRIDGE_TOKEN"}, status_code=401)
        return await call_next(request)


async def healthz(_request: Request) -> JSONResponse:
    return JSONResponse({"ok": True, "service": "vesper-sovereign-colab-mcp", "idle_timeout_sec": IDLE_TIMEOUT_SEC})


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Vesper Sovereign Streamable-HTTP Colab MCP Bridge")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8788)
    args = parser.parse_args()
    threading.Thread(target=_idle_watchdog_loop, daemon=True).start()
    # Must build the streamable app first so mcp.session_manager exists.
    mcp_http_app = mcp.streamable_http_app()

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        async with mcp.session_manager.run():
            yield

    app = Starlette(
        routes=[
            Route("/healthz", endpoint=healthz),
            Mount("/", app=mcp_http_app),
        ],
        lifespan=lifespan,
    )
    app.add_middleware(BearerAuthMiddleware)
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()

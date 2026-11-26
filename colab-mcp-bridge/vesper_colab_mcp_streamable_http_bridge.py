#!/usr/bin/env python3
"""
vesper_colab_mcp_streamable_http_bridge.py
Sovereign Streamable-HTTP Colab MCP Bridge for Vesper (Mcp Typescript Server On Vercel),
Olivia (Grok / Grok Bot), and Olette (O01).

Pinned for mcp[cli]>=1.8.0,<2 (verified live on 127.0.0.1:8788 with ~/.config/colab-cli/token.json).

`colab exec` does not accept a code string as a positional argument. Payloads are
written to a temp file and invoked as `colab exec --file <tmp> [--timeout N] [-s ID]`.

Dual auth on /mcp:
  * existing static Authorization: Bearer <COLAB_MCP_BRIDGE_TOKEN> (Grok / Composio)
  * MCP OAuth 2.1 + RFC 7591 DCR (Gemini Spark), persisted at
    ~/.config/vesper-colab-mcp-oauth.json
"""

import argparse
import base64
import contextlib
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode, urlparse

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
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

# ---------------------------------------------------------------------------
# MCP OAuth 2.1 + Dynamic Client Registration (fleet-compatible with Notejoy)
# ---------------------------------------------------------------------------

DEFAULT_PUBLIC_ORIGIN = "https://olette-box-1-1.tail74fa86.ts.net:8443"
OAUTH_STORE_PATH = Path(os.environ.get(
    "COLAB_MCP_OAUTH_STORE",
    Path.home() / ".config/vesper-colab-mcp-oauth.json",
))
ACCESS_TTL_SEC = 24 * 3600
REFRESH_TTL_SEC = 30 * 24 * 3600
AUTH_CODE_TTL_SEC = 5 * 60
CSRF_TTL_SEC = 10 * 60

STATIC_OAUTH_CLIENT_ID = os.environ.get("COLAB_MCP_OAUTH_CLIENT_ID", "").strip()
STATIC_OAUTH_CLIENT_SECRET = os.environ.get("COLAB_MCP_OAUTH_CLIENT_SECRET", "").strip()
STATIC_OAUTH_REDIRECT_URIS = [
    u.strip() for u in os.environ.get("COLAB_MCP_OAUTH_REDIRECT_URIS", "").split(",") if u.strip()
]

_oauth_lock = threading.Lock()

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS, DELETE, HEAD",
    "Access-Control-Allow-Headers": (
        "Authorization, Content-Type, Accept, mcp-session-id, "
        "MCP-Protocol-Version, Last-Event-ID"
    ),
    "Access-Control-Expose-Headers": "mcp-session-id, WWW-Authenticate",
    "Access-Control-Max-Age": "600",
}

_PUBLIC_EXACT = {
    "/healthz",
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-protected-resource/mcp",
    "/.well-known/oauth-authorization-server",
    "/.well-known/oauth-authorization-server/mcp",
    "/.well-known/openid-configuration",
    "/register",
    "/authorize",
    "/token",
}


def public_origin(request: Optional[Request] = None) -> str:
    """Public issuer/resource origin: env, else forwarded Host, else the Funnel default."""
    env = os.environ.get("COLAB_MCP_PUBLIC_ORIGIN", "").strip().rstrip("/")
    if env:
        return env
    if request is not None:
        host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").strip()
        proto = (request.headers.get("x-forwarded-proto") or "").strip()
        if not proto:
            scheme = request.url.scheme or "https"
            proto = "http" if scheme == "http" and host.startswith(("127.", "localhost")) else "https"
        if host and not host.startswith(("127.", "localhost", "[::1]", "0.0.0.0")):
            return f"{proto}://{host}".rstrip("/")
    return DEFAULT_PUBLIC_ORIGIN


def _www_authenticate(origin: str) -> str:
    return f'Bearer resource_metadata="{origin}/.well-known/oauth-protected-resource"'


def _is_public_path(path: str) -> bool:
    if path in _PUBLIC_EXACT:
        return True
    return path.startswith("/.well-known/oauth-protected-resource")


def _consteq(a: str, b: str) -> bool:
    ba = (a or "").encode("utf-8")
    bb = (b or "").encode("utf-8")
    if not ba or not bb or len(ba) != len(bb):
        hmac.compare_digest(b"x", b"x")
        return False
    return hmac.compare_digest(ba, bb)


def _sha256_hex(value: str) -> str:
    return hashlib.sha256((value or "").encode("utf-8")).hexdigest()


def pkce_challenge_s256(verifier: str) -> str:
    digest = hashlib.sha256((verifier or "").encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _valid_redirect_uri(uri: str) -> bool:
    try:
        ru = urlparse(uri)
    except Exception:
        return False
    if not ru.scheme or not ru.scheme.isascii() or not re.match(r"^[a-z][a-z0-9+.-]*$", ru.scheme, re.I):
        return False
    if ru.scheme in {"http", "https"} and not ru.netloc:
        return False
    return True


def _empty_store() -> Dict[str, Any]:
    return {"clients": {}, "codes": {}, "csrf": {}, "access": {}, "refresh": {}}


def _oauth_load() -> Dict[str, Any]:
    try:
        raw = json.loads(OAUTH_STORE_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return _empty_store()
        for key in ("clients", "codes", "csrf", "access", "refresh"):
            raw.setdefault(key, {})
            if not isinstance(raw[key], dict):
                raw[key] = {}
        return raw
    except FileNotFoundError:
        return _empty_store()
    except (json.JSONDecodeError, OSError):
        return _empty_store()


def _purge_expired(st: Dict[str, Any], now: Optional[int] = None) -> None:
    now = int(time.time() if now is None else now)
    for bucket in ("codes", "csrf", "access", "refresh"):
        recs = st.get(bucket) or {}
        st[bucket] = {k: v for k, v in recs.items() if int((v or {}).get("exp") or 0) > now}


def _oauth_save(st: Dict[str, Any]) -> None:
    _purge_expired(st)
    path = OAUTH_STORE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".vesper-colab-mcp-oauth.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(st, fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _static_client_record() -> Optional[Dict[str, Any]]:
    if not STATIC_OAUTH_CLIENT_ID:
        return None
    method = "client_secret_post" if STATIC_OAUTH_CLIENT_SECRET else "none"
    return {
        "client_id": STATIC_OAUTH_CLIENT_ID,
        "client_name": "static-env",
        "redirect_uris": list(STATIC_OAUTH_REDIRECT_URIS),
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": method,
        "static": True,
    }


def _get_client(st: Dict[str, Any], client_id: str) -> Optional[Dict[str, Any]]:
    cid = (client_id or "").strip()
    if not cid:
        return None
    if STATIC_OAUTH_CLIENT_ID and cid == STATIC_OAUTH_CLIENT_ID:
        return _static_client_record()
    rec = (st.get("clients") or {}).get(cid)
    return rec if isinstance(rec, dict) else None


def _redirect_uri_allowed(client: Dict[str, Any], redirect_uri: str) -> bool:
    if not _valid_redirect_uri(redirect_uri):
        return False
    allowed = list(client.get("redirect_uris") or [])
    if allowed:
        return redirect_uri in allowed
    return bool(client.get("static"))


def _client_secret_ok(client: Dict[str, Any], presented: str) -> bool:
    if client.get("static") and STATIC_OAUTH_CLIENT_SECRET:
        return _consteq(presented, STATIC_OAUTH_CLIENT_SECRET)
    stored = (client.get("client_secret_hash") or "").strip()
    if not stored or not presented:
        return False
    return _consteq(stored, _sha256_hex(presented))


def _parse_basic_auth(header: str) -> Optional[Tuple[str, str]]:
    if not header or not header.lower().startswith("basic "):
        return None
    try:
        raw = base64.b64decode(header.split(None, 1)[1].encode("ascii"), validate=False).decode("utf-8")
    except Exception:
        return None
    if ":" not in raw:
        return None
    cid, _, secret = raw.partition(":")
    return cid, secret


def _is_public_client(client: Dict[str, Any]) -> bool:
    method = (client.get("token_endpoint_auth_method") or "none").strip() or "none"
    if client.get("static") and not STATIC_OAUTH_CLIENT_SECRET:
        return True
    return method == "none" and not client.get("client_secret_hash")


def _oauth_error(status: int, error: str, description: Optional[str] = None) -> JSONResponse:
    payload: Dict[str, Any] = {"error": error}
    if description:
        payload["error_description"] = description
    return JSONResponse(payload, status_code=status, headers={"cache-control": "no-store", **CORS_HEADERS})


def _oauth_json(payload: Dict[str, Any], status: int = 200) -> JSONResponse:
    return JSONResponse(payload, status_code=status, headers={"cache-control": "no-store", **CORS_HEADERS})


def _authenticate_oauth_client(
    request: Request, body: Dict[str, Any], st: Dict[str, Any]
) -> Tuple[Optional[Dict[str, Any]], Optional[JSONResponse]]:
    basic = _parse_basic_auth(request.headers.get("authorization") or "")
    client_id = (basic[0] if basic else "") or str(body.get("client_id") or "").strip()
    presented_secret = (basic[1] if basic else "") or str(body.get("client_secret") or "")
    client = _get_client(st, client_id)
    if not client:
        return None, _oauth_error(401, "invalid_client", "Unknown client_id")
    if _is_public_client(client):
        if presented_secret:
            return None, _oauth_error(401, "invalid_client", "Public client must not send a client_secret")
        return {**client, "client_id": client_id}, None
    if not presented_secret or not _client_secret_ok(client, presented_secret):
        return None, _oauth_error(401, "invalid_client", "Client authentication failed")
    return {**client, "client_id": client_id}, None


def _mint_tokens(st: Dict[str, Any], client_id: str, scope: str = "mcp") -> Dict[str, Any]:
    now = int(time.time())
    access = secrets.token_urlsafe(32)
    refresh = secrets.token_urlsafe(32)
    st.setdefault("access", {})[_sha256_hex(access)] = {
        "client_id": client_id, "scope": scope, "exp": now + ACCESS_TTL_SEC,
    }
    st.setdefault("refresh", {})[_sha256_hex(refresh)] = {
        "client_id": client_id, "scope": scope, "exp": now + REFRESH_TTL_SEC,
    }
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": ACCESS_TTL_SEC,
        "refresh_token": refresh,
        "scope": scope,
    }


def oauth_access_token_ok(token: str) -> bool:
    if not token:
        return False
    with _oauth_lock:
        st = _oauth_load()
        rec = (st.get("access") or {}).get(_sha256_hex(token))
        return bool(rec and int(rec.get("exp") or 0) > int(time.time()))


def static_bearer_ok(presented: str) -> bool:
    if not BRIDGE_TOKEN or not presented:
        return False
    return _consteq(presented, BRIDGE_TOKEN)


async def _read_oauth_body(request: Request) -> Dict[str, Any]:
    from urllib.parse import parse_qs
    ctype = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    raw = await request.body()
    if not raw:
        return {}
    if ctype == "application/json":
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {}
    parsed = parse_qs(text, keep_blank_values=True)
    return {k: (vs[-1] if vs else "") for k, vs in parsed.items()}


def _authorize_html(client: Dict[str, Any], fields: Dict[str, str], error: Optional[str] = None) -> str:
    hidden = []
    for key, val in fields.items():
        hidden.append(
            f'<input type="hidden" name="{html.escape(key, quote=True)}" '
            f'value="{html.escape(val, quote=True)}">'
        )
    err = f'<p style="color:#f77">{html.escape(error)}</p>' if error else ""
    name = html.escape(str(client.get("client_name") or client.get("client_id") or "MCP client"))
    redir = html.escape(fields.get("redirect_uri") or "")
    cid = html.escape(str(client.get("client_id") or fields.get("client_id") or ""))
    return (
        "<!doctype html>\n<html lang=\"en\">\n<meta charset=\"utf-8\">\n"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">\n"
        "<title>Approve Colab MCP access</title>\n"
        "<body style=\"font-family:system-ui,sans-serif;background:#111;color:#eee;"
        "max-width:440px;margin:12vh auto;padding:0 20px\">\n"
        "  <h2 style=\"margin-bottom:8px\">Vesper Colab MCP</h2>\n"
        f"  <p>Approve access for <strong>{name}</strong> to this Colab MCP bridge?</p>\n"
        f"  <p style=\"color:#9aa;font-size:14px\">Client: <code>{cid}</code><br>"
        f"Redirect: <code style=\"word-break:break-all\">{redir}</code></p>\n"
        f"  {err}\n"
        "  <form method=\"post\" action=\"/authorize\">\n"
        f"    {''.join(hidden)}\n"
        "    <button type=\"submit\" name=\"approve\" value=\"1\"\n"
        "      style=\"margin-top:14px;width:100%;padding:12px;font-size:16px;"
        "border-radius:8px;border:0;background:#3b82f6;color:#fff;cursor:pointer\">\n"
        "      Approve\n"
        "    </button>\n"
        "  </form>\n"
        "  <p style=\"color:#666;font-size:12px;margin-top:24px\">"
        "Click Approve to issue a short-lived authorization code. No secret paste required.</p>\n"
        "</body>\n</html>\n"
    )


async def oauth_protected_resource(request: Request) -> JSONResponse:
    origin = public_origin(request)
    return _oauth_json({
        "resource": f"{origin}/mcp",
        "authorization_servers": [origin],
        "bearer_methods_supported": ["header"],
        "scopes_supported": ["mcp"],
    })


async def oauth_authorization_server(request: Request) -> JSONResponse:
    origin = public_origin(request)
    return _oauth_json({
        "issuer": origin,
        "authorization_endpoint": f"{origin}/authorize",
        "token_endpoint": f"{origin}/token",
        "registration_endpoint": f"{origin}/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
        "code_challenge_methods_supported": ["S256"],
        "scopes_supported": ["mcp"],
    })


async def oauth_register(request: Request) -> JSONResponse:
    body = await _read_oauth_body(request)
    redirect_uris = body.get("redirect_uris") or []
    if isinstance(redirect_uris, str):
        redirect_uris = [redirect_uris]
    if not isinstance(redirect_uris, list) or not redirect_uris:
        return _oauth_error(400, "invalid_client_metadata", "redirect_uris is required")
    redirect_uris = [str(u) for u in redirect_uris]
    if any(not _valid_redirect_uri(u) for u in redirect_uris):
        return _oauth_error(400, "invalid_redirect_uri", "One or more redirect_uris are not valid URIs")
    grant_types = body.get("grant_types") or ["authorization_code", "refresh_token"]
    if isinstance(grant_types, str):
        grant_types = [grant_types]
    response_types = body.get("response_types") or ["code"]
    if isinstance(response_types, str):
        response_types = [response_types]
    method = str(body.get("token_endpoint_auth_method") or "none").strip() or "none"
    if method not in {"none", "client_secret_post", "client_secret_basic"}:
        return _oauth_error(400, "invalid_client_metadata", "Unsupported token_endpoint_auth_method")
    client_name = str(body.get("client_name") or "mcp-client").strip() or "mcp-client"
    client_id = "mcp-" + secrets.token_urlsafe(16)
    issued_at = int(time.time())
    rec: Dict[str, Any] = {
        "client_name": client_name,
        "redirect_uris": redirect_uris,
        "grant_types": list(grant_types),
        "response_types": list(response_types),
        "token_endpoint_auth_method": method,
        "client_id_issued_at": issued_at,
        "static": False,
    }
    resp: Dict[str, Any] = {
        "client_id": client_id,
        "client_id_issued_at": issued_at,
        "client_name": client_name,
        "redirect_uris": redirect_uris,
        "grant_types": rec["grant_types"],
        "response_types": rec["response_types"],
        "token_endpoint_auth_method": method,
    }
    if method != "none":
        secret = secrets.token_urlsafe(32)
        rec["client_secret_hash"] = _sha256_hex(secret)
        rec["client_secret_expires_at"] = 0
        resp["client_secret"] = secret
        resp["client_secret_expires_at"] = 0
    with _oauth_lock:
        st = _oauth_load()
        st.setdefault("clients", {})[client_id] = rec
        _oauth_save(st)
    return _oauth_json(resp, status=201)


def _authorize_params(data: Dict[str, Any]) -> Dict[str, str]:
    keys = [
        "client_id", "redirect_uri", "state", "code_challenge",
        "code_challenge_method", "response_type", "scope", "resource",
    ]
    return {k: str(data.get(k) or "") for k in keys if data.get(k)}


async def oauth_authorize(request: Request) -> Response:
    if request.method == "POST":
        data = await _read_oauth_body(request)
    else:
        data = {k: v for k, v in request.query_params.items()}
    params = _authorize_params(data)
    client_id = params.get("client_id") or ""
    redirect_uri = params.get("redirect_uri") or ""
    response_type = (params.get("response_type") or "code").strip() or "code"
    challenge = params.get("code_challenge") or ""
    method = (params.get("code_challenge_method") or "").strip()
    with _oauth_lock:
        st = _oauth_load()
        client = _get_client(st, client_id)
    if not client:
        return HTMLResponse(
            "unknown client_id", status_code=400,
            headers={"cache-control": "no-store", **CORS_HEADERS},
        )
    if not redirect_uri or not _redirect_uri_allowed(client, redirect_uri):
        return HTMLResponse(
            "bad redirect_uri", status_code=400, media_type="text/plain",
            headers={"cache-control": "no-store", **CORS_HEADERS},
        )
    if response_type != "code":
        return HTMLResponse(
            "unsupported response_type", status_code=400,
            headers={"cache-control": "no-store", **CORS_HEADERS},
        )
    public = _is_public_client(client)
    if public or challenge:
        if not challenge:
            return HTMLResponse(
                "code_challenge required", status_code=400,
                headers={"cache-control": "no-store", **CORS_HEADERS},
            )
        if method != "S256":
            return HTMLResponse(
                "code_challenge_method must be S256", status_code=400,
                headers={"cache-control": "no-store", **CORS_HEADERS},
            )

    if request.method == "GET":
        csrf = secrets.token_urlsafe(24)
        with _oauth_lock:
            st = _oauth_load()
            st.setdefault("csrf", {})[csrf] = {"exp": int(time.time()) + CSRF_TTL_SEC, "params": params}
            _oauth_save(st)
        fields = dict(params)
        fields["csrf"] = csrf
        page = _authorize_html({**client, "client_id": client_id}, fields)
        return HTMLResponse(page, status_code=200, headers={"cache-control": "no-store", **CORS_HEADERS})

    csrf = str(data.get("csrf") or "")
    approve = str(data.get("approve") or "")
    with _oauth_lock:
        st = _oauth_load()
        csrf_rec = (st.get("csrf") or {}).pop(csrf, None)
        _oauth_save(st)
    if not csrf or not csrf_rec or int(csrf_rec.get("exp") or 0) <= int(time.time()):
        fields = dict(params)
        page = _authorize_html({**client, "client_id": client_id}, fields, error="Approval form expired. Reload and try again.")
        return HTMLResponse(page, status_code=401, headers={"cache-control": "no-store", **CORS_HEADERS})
    snap = csrf_rec.get("params") or {}
    for key in ("client_id", "redirect_uri", "state", "code_challenge", "code_challenge_method", "response_type"):
        if str(snap.get(key) or "") != str(params.get(key) or ""):
            return HTMLResponse("csrf mismatch", status_code=400, headers={"cache-control": "no-store", **CORS_HEADERS})
    if approve not in {"1", "true", "Approve", "approve"}:
        fields = dict(params)
        fields["csrf"] = secrets.token_urlsafe(24)
        with _oauth_lock:
            st = _oauth_load()
            st.setdefault("csrf", {})[fields["csrf"]] = {"exp": int(time.time()) + CSRF_TTL_SEC, "params": params}
            _oauth_save(st)
        page = _authorize_html({**client, "client_id": client_id}, fields, error="Approval was not confirmed.")
        return HTMLResponse(page, status_code=401, headers={"cache-control": "no-store", **CORS_HEADERS})

    code = secrets.token_urlsafe(32)
    with _oauth_lock:
        st = _oauth_load()
        st.setdefault("codes", {})[_sha256_hex(code)] = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": method or "S256",
            "scope": params.get("scope") or "mcp",
            "resource": params.get("resource") or "",
            "exp": int(time.time()) + AUTH_CODE_TTL_SEC,
        }
        _oauth_save(st)
    dest = urlparse(redirect_uri)
    from urllib.parse import parse_qsl, urlunparse
    q = dict(parse_qsl(dest.query, keep_blank_values=True))
    q["code"] = code
    if params.get("state"):
        q["state"] = params["state"]
    location = urlunparse((dest.scheme, dest.netloc, dest.path, dest.params, urlencode(q), dest.fragment))
    return RedirectResponse(location, status_code=302, headers={"cache-control": "no-store", **CORS_HEADERS})


async def oauth_token(request: Request) -> JSONResponse:
    body = await _read_oauth_body(request)
    grant = str(body.get("grant_type") or "").strip()
    with _oauth_lock:
        st = _oauth_load()
        client, err = _authenticate_oauth_client(request, body, st)
        if err:
            return err
        assert client is not None
        client_id = client["client_id"]
        now = int(time.time())
        if grant == "authorization_code":
            code = str(body.get("code") or "")
            rec = (st.get("codes") or {}).pop(_sha256_hex(code), None) if code else None
            if rec:
                _oauth_save(st)
            if not rec or int(rec.get("exp") or 0) <= now:
                return _oauth_error(400, "invalid_grant", "Authorization code is invalid or expired")
            if rec.get("client_id") != client_id:
                return _oauth_error(400, "invalid_grant", "Authorization code was issued to a different client")
            presented_redirect = str(body.get("redirect_uri") or "")
            if presented_redirect and presented_redirect != rec.get("redirect_uri"):
                return _oauth_error(400, "invalid_grant", "redirect_uri mismatch")
            challenge = rec.get("code_challenge") or ""
            if challenge:
                verifier = str(body.get("code_verifier") or "")
                if rec.get("code_challenge_method") != "S256" or pkce_challenge_s256(verifier) != challenge:
                    return _oauth_error(400, "invalid_grant", "PKCE verification failed")
            tokens = _mint_tokens(st, client_id, scope=str(rec.get("scope") or "mcp"))
            _oauth_save(st)
            return _oauth_json(tokens)
        if grant == "refresh_token":
            refresh = str(body.get("refresh_token") or "")
            rec = (st.get("refresh") or {}).pop(_sha256_hex(refresh), None) if refresh else None
            if rec:
                _oauth_save(st)
            if not rec or int(rec.get("exp") or 0) <= now:
                return _oauth_error(400, "invalid_grant", "Refresh token is invalid or expired")
            if rec.get("client_id") != client_id:
                return _oauth_error(400, "invalid_grant", "Refresh token was issued to a different client")
            tokens = _mint_tokens(st, client_id, scope=str(rec.get("scope") or "mcp"))
            _oauth_save(st)
            return _oauth_json(tokens)
        return _oauth_error(400, "unsupported_grant_type", "Supported grants: authorization_code, refresh_token")


class BearerAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=CORS_HEADERS)
        path = request.url.path
        if _is_public_path(path):
            response = await call_next(request)
            for k, v in CORS_HEADERS.items():
                response.headers.setdefault(k, v)
            return response
        auth = request.headers.get("Authorization", "")
        presented = ""
        if auth.lower().startswith("bearer "):
            presented = auth.split(None, 1)[1].strip()
        path_secret = request.query_params.get("token", "")
        ok = static_bearer_ok(presented) or static_bearer_ok(path_secret) or oauth_access_token_ok(presented)
        if not ok:
            origin = public_origin(request)
            return JSONResponse(
                {"error": "Unauthorized — missing or invalid Bearer token"},
                status_code=401,
                headers={
                    "WWW-Authenticate": _www_authenticate(origin),
                    "cache-control": "no-store",
                    **CORS_HEADERS,
                },
            )
        response = await call_next(request)
        for k, v in CORS_HEADERS.items():
            response.headers.setdefault(k, v)
        return response


async def healthz(_request: Request) -> JSONResponse:
    return JSONResponse(
        {"ok": True, "service": "vesper-sovereign-colab-mcp", "idle_timeout_sec": IDLE_TIMEOUT_SEC},
        headers=CORS_HEADERS,
    )


def _oauth_routes() -> List[Route]:
    return [
        Route("/healthz", endpoint=healthz, methods=["GET", "HEAD"]),
        Route("/.well-known/oauth-protected-resource", endpoint=oauth_protected_resource, methods=["GET", "HEAD"]),
        Route("/.well-known/oauth-protected-resource/mcp", endpoint=oauth_protected_resource, methods=["GET", "HEAD"]),
        Route("/.well-known/oauth-authorization-server", endpoint=oauth_authorization_server, methods=["GET", "HEAD"]),
        Route("/.well-known/oauth-authorization-server/mcp", endpoint=oauth_authorization_server, methods=["GET", "HEAD"]),
        Route("/.well-known/openid-configuration", endpoint=oauth_authorization_server, methods=["GET", "HEAD"]),
        Route("/register", endpoint=oauth_register, methods=["POST"]),
        Route("/authorize", endpoint=oauth_authorize, methods=["GET", "POST"]),
        Route("/token", endpoint=oauth_token, methods=["POST"]),
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Vesper Sovereign Streamable-HTTP Colab MCP Bridge")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8788)
    args = parser.parse_args()
    threading.Thread(target=_idle_watchdog_loop, daemon=True).start()
    mcp_http_app = mcp.streamable_http_app()

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        async with mcp.session_manager.run():
            yield

    app = Starlette(
        routes=[
            *_oauth_routes(),
            Mount("/", app=mcp_http_app),
        ],
        lifespan=lifespan,
    )
    app.add_middleware(BearerAuthMiddleware)
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""ABI-1 per-slot kin-codex-kernel with container-isolated native Codex Responses passthrough.

Every request runs INSIDE the slot's own isolated Docker container (`kin-<vm_id>`) via
`docker exec -i -u <uid:gid>`, inheriting the container's network namespace and dedicated
MESL proxy egress (`kin-eg-<proxy_id>`).

Forwards the full native Codex Responses payload verbatim (tools, tool_choice,
parallel_tool_calls, input_image, input_audio, reasoning, function_call, custom_tool_call,
etc.) directly to `https://chatgpt.com/backend-api/codex/responses`, and streams raw upstream
SSE frames + real `x-codex-*` / `x-codex-safety-buffering-*` headers back to `kin-gateway`.

Also preserves `codex-app-server 0.179.0` self-heal into `slot-guest-bin` and keeps
`/opt/vm2api/vms/<vm_id>/cli-home/.codex/{auth.json,config.toml}` synced for interactive
use inside each container.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import pathlib
import re
import shutil
import signal
import sys
import time
import uuid
from typing import Any

from aiohttp import web

VERSION_STR = "kin-codex-kernel 0.5.9 (codex-app-server 0.179.0)"
CONTAINER_APP_SERVER = "/usr/local/bin/codex-app-server"
HOST_APP_SERVER = os.environ.get("CODEX_APP_SERVER_BIN", "/opt/vm2api/image-bin/codex-app-server")
PROJECT_ROOT = pathlib.Path(os.environ.get("KIN_PROJECT_ROOT", "/opt/vm2api"))
SLOT_GUEST_BIN = PROJECT_ROOT / "data" / "run" / "slot-guest-bin" / "codex-app-server"
CODEX_RESPONSES_URL = os.environ.get(
    "KIN_CODEX_RESPONSES_URL", "https://chatgpt.com/backend-api/codex/responses"
)
DEFAULT_CONNECT_TIMEOUT = int(os.environ.get("KIN_CODEX_CONNECT_TIMEOUT_SEC", "30"))
DEFAULT_MAX_TIME = int(os.environ.get("KIN_CODEX_MAX_TIME_SEC", "600"))

DROP_REQUEST_HEADERS = frozenset({
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
    "accept-encoding",
    "authorization",
    "chatgpt-account-id",
})

DROP_RESPONSE_HEADERS = frozenset({
    "transfer-encoding",
    "connection",
    "keep-alive",
    "content-length",
    "content-encoding",
    "upgrade",
})

# Curl exit codes that mean the request failed before an HTTP response/body was sent upstream.
PRE_SEND_CURL_EXIT_CODES = frozenset({5, 6, 7, 28, 35, 52, 56})

HTTP_STATUS_RE = re.compile(rb"^HTTP/[0-9.]+\s+(\d{3})")


def usage_exit() -> None:
    sys.stderr.write("usage: kin-codex-kernel <config.json> | --shared <shared.json> | --version\n")
    sys.stderr.flush()
    sys.exit(2)


def _ensure_slot_guest_bin() -> None:
    """Self-heal official codex-app-server binary into slot-guest-bin (RO mounted to containers)."""
    try:
        src = pathlib.Path(HOST_APP_SERVER)
        if not src.is_file():
            return
        if SLOT_GUEST_BIN.is_file() and SLOT_GUEST_BIN.stat().st_size == src.stat().st_size:
            return
        SLOT_GUEST_BIN.parent.mkdir(parents=True, exist_ok=True)
        tmp = SLOT_GUEST_BIN.with_suffix(".tmp")
        shutil.copy2(src, tmp)
        os.chmod(tmp, 0o755)
        os.replace(tmp, SLOT_GUEST_BIN)
    except Exception:
        pass


def _decode_jwt_account_id(access_token: str) -> str | None:
    try:
        parts = access_token.split(".")
        if len(parts) < 2:
            return None
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
        auth_obj = claims.get("https://api.openai.com/auth")
        if isinstance(auth_obj, dict):
            aid = auth_obj.get("chatgpt_account_id")
            if aid:
                return str(aid).strip() or None
    except Exception:
        return None
    return None


def _normalize_auth_doc(raw_doc: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize vm2api codex-credentials.json or Codex CLI auth.json into official auth.json."""
    if not isinstance(raw_doc, dict):
        return None
    src = raw_doc
    if isinstance(raw_doc.get("accounts"), list) and raw_doc["accounts"]:
        first = raw_doc["accounts"][0]
        if isinstance(first, dict):
            src = first
    elif isinstance(raw_doc.get("accounts"), dict) and raw_doc["accounts"]:
        first = next(iter(raw_doc["accounts"].values()), None)
        if isinstance(first, dict):
            src = first
    if isinstance(src.get("tokens"), dict):
        t = src["tokens"]
        at = t.get("access_token")
        rt = t.get("refresh_token")
        idt = t.get("id_token")
        aid = t.get("account_id") or src.get("chatgpt_account_id")
    else:
        at = src.get("access_token") or src.get("accessToken")
        rt = src.get("refresh_token") or src.get("refreshToken")
        idt = src.get("id_token") or src.get("idToken")
        aid = (
            src.get("account_id")
            or src.get("accountId")
            or src.get("chatgpt_account_id")
        )
    if not at and not rt:
        return None
    if not aid and at:
        aid = _decode_jwt_account_id(str(at))
    tokens: dict[str, Any] = {}
    if at:
        tokens["access_token"] = str(at)
    if rt:
        tokens["refresh_token"] = str(rt)
    if idt:
        tokens["id_token"] = str(idt)
    if aid:
        tokens["account_id"] = str(aid)
    return {
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": None,
        "tokens": tokens,
        "last_refresh": (
            src.get("last_refresh")
            or src.get("updated_at")
            or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        ),
    }


def _clean_header_value(value: Any) -> str:
    return re.sub(r"[\r\n\x00]+", " ", str(value)).strip()


def _curl_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _find_header_end(buf: bytearray) -> tuple[int, int] | None:
    """Return (end_index, sep_len) for the first HTTP header terminator in buf."""
    i_crlf = buf.find(b"\r\n\r\n")
    i_lf = buf.find(b"\n\n")
    if i_crlf == -1 and i_lf == -1:
        return None
    if i_crlf != -1 and (i_lf == -1 or i_crlf < i_lf):
        return i_crlf, 4
    return i_lf, 2


def _parse_header_block(raw_block: bytes) -> tuple[int, list[tuple[str, str]]] | None:
    text = raw_block.decode("latin-1", errors="replace")
    lines = text.replace("\r\n", "\n").split("\n")
    if not lines:
        return None
    m = HTTP_STATUS_RE.match(lines[0].encode("latin-1", errors="replace").strip())
    if not m:
        return None
    status = int(m.group(1))
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        k = k.strip()
        if not k:
            continue
        headers.append((k, v.strip()))
    return status, headers


def _extract_completed_sse_response(raw_sse: bytes) -> dict[str, Any] | None:
    """Extract the final response object from a buffered Codex Responses SSE stream."""
    last_completed: dict[str, Any] | None = None
    last_any: dict[str, Any] | None = None
    text = raw_sse.decode("utf-8", errors="replace")
    for block in re.split(r"\r?\n\r?\n", text):
        event_name = ""
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if not data_lines:
            continue
        data_str = "\n".join(data_lines).strip()
        if not data_str or data_str == "[DONE]":
            continue
        try:
            obj = json.loads(data_str)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        ev_type = str(obj.get("type") or event_name or "")
        resp = obj.get("response")
        if isinstance(resp, dict):
            last_any = resp
            if ev_type in ("response.completed", "response.done", "response.failed", "response.incomplete"):
                last_completed = resp
    return last_completed or last_any


class SlotPassthroughEngine:
    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self.vm_id: str = cfg["vm_id"]
        self.device_id: str = cfg["device_id"]
        self.cred_path = pathlib.Path(cfg["credential_path"])
        self.proxy_url: str = str(cfg.get("proxy_url") or "").strip()
        self.vm_dir = PROJECT_ROOT / "vms" / self.vm_id
        self.last_cred_mtime: float = -1.0
        self.last_uid_gid: str = "10001:987"
        self.last_home: str = "/home/kincli"
        self.user_detected_for: str = ""
        self.last_mode: str = "docker"
        self.last_container: str = f"kin-{self.vm_id}"
        self.last_error: str | None = None
        self._active_procs: dict[str, asyncio.subprocess.Process] = {}
        self._latest_req_id: str | None = None
        _ensure_slot_guest_bin()

    def _slot_runtime(self) -> tuple[str, str]:
        vm_json = self.vm_dir / "vm.json"
        if vm_json.exists():
            try:
                doc = json.loads(vm_json.read_text(encoding="utf-8"))
                rt = doc.get("runtime") if isinstance(doc.get("runtime"), dict) else {}
                rtype = str(rt.get("type") or doc.get("runtime_type") or "docker").strip().lower()
                cname = str(
                    rt.get("container_name") or doc.get("container_name") or f"kin-{self.vm_id}"
                ).strip()
                if rtype in ("host", "host-kernel"):
                    self.last_mode = "host"
                    self.last_container = ""
                    return "host", ""
                self.last_mode = "docker"
                self.last_container = cname
                return "docker", cname
            except Exception:
                pass
        self.last_mode = "docker"
        self.last_container = f"kin-{self.vm_id}"
        return "docker", self.last_container

    async def _ensure_container_user(self, container: str) -> tuple[str, str]:
        if self.user_detected_for == container:
            return self.last_uid_gid, self.last_home
        try:
            p = await asyncio.create_subprocess_exec(
                "docker", "exec", container, "sh", "-c",
                'printf "%s:%s:%s" "$(id -u)" "$(id -g)" "$HOME"',
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await asyncio.wait_for(p.communicate(), timeout=5)
            if p.returncode == 0 and out:
                parts = out.decode("utf-8", "replace").strip().split(":", 2)
                if (
                    len(parts) == 3
                    and parts[0].isdigit()
                    and parts[1].isdigit()
                    and parts[2].startswith("/")
                ):
                    self.last_uid_gid = f"{parts[0]}:{parts[1]}"
                    self.last_home = parts[2]
                    self.user_detected_for = container
        except Exception:
            pass
        return self.last_uid_gid, self.last_home

    async def _load_fresh_creds(self, rtype: str, container: str) -> tuple[str, str | None]:
        """Always read fresh credentials from disk; sync .codex/auth.json when mtime changes."""
        if not self.cred_path.exists():
            raise RuntimeError("credential file missing")
        st = self.cred_path.stat()
        raw_doc = json.loads(self.cred_path.read_text(encoding="utf-8"))
        auth_doc = _normalize_auth_doc(raw_doc)
        if not auth_doc:
            raise RuntimeError("credential missing access_token/refresh_token")
        tokens = auth_doc["tokens"]
        access_token = str(tokens.get("access_token") or "").strip()
        if not access_token:
            raise RuntimeError("credential missing access_token")
        account_id = str(tokens.get("account_id") or "").strip() or _decode_jwt_account_id(access_token)

        if st.st_mtime != self.last_cred_mtime:
            try:
                auth_bytes = json.dumps(auth_doc, ensure_ascii=False).encode("utf-8")
                cfg_toml = b'cli_auth_credentials_store = "file"\n'
                if rtype == "docker":
                    uid_gid, _c_home = await self._ensure_container_user(container)
                    uid_i, gid_i = (int(x) for x in uid_gid.split(":"))
                    host_cli_home = self.vm_dir / "cli-home"
                    if host_cli_home.is_dir():
                        codex_dir = host_cli_home / ".codex"
                        codex_dir.mkdir(parents=True, exist_ok=True)
                        af = codex_dir / "auth.json"
                        tmp = codex_dir / "auth.json.tmp"
                        tmp.write_bytes(auth_bytes)
                        os.chmod(tmp, 0o600)
                        os.chown(tmp, uid_i, gid_i)
                        os.replace(tmp, af)
                        cf = codex_dir / "config.toml"
                        cf.write_bytes(cfg_toml)
                        os.chmod(cf, 0o644)
                        os.chown(cf, uid_i, gid_i)
                        os.chown(codex_dir, uid_i, gid_i)
                else:
                    home = self.vm_dir / "codex_home"
                    home.mkdir(parents=True, exist_ok=True)
                    af = home / "auth.json"
                    tmp = home / "auth.json.tmp"
                    tmp.write_bytes(auth_bytes)
                    os.chmod(tmp, 0o600)
                    os.replace(tmp, af)
                    cf = home / "config.toml"
                    if not cf.exists():
                        cf.write_bytes(cfg_toml)
            except Exception:
                pass
            self.last_cred_mtime = st.st_mtime

        return access_token, account_id

    async def cancel_request(self, request_id: str | None = None) -> bool:
        target_id = request_id if (request_id and request_id in self._active_procs) else self._latest_req_id
        if not target_id:
            return False
        proc = self._active_procs.get(target_id)
        if not proc or proc.returncode is not None:
            return False
        try:
            proc.terminate()
            return True
        except ProcessLookupError:
            return False
        except Exception:
            return False

    async def stop(self) -> None:
        for proc in list(self._active_procs.values()):
            if proc.returncode is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
        self._active_procs.clear()


def _build_upstream_body(envelope: dict[str, Any]) -> dict[str, Any]:
    raw_body = envelope.get("body")
    body = dict(raw_body) if isinstance(raw_body, dict) else {
        k: v for k, v in envelope.items()
        if k not in ("headers", "session", "request_id", "account", "options", "stream")
    }
    if isinstance(body.get("input"), str):
        body["input"] = [{
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": body["input"]}],
        }]
    body["stream"] = True
    body["store"] = False
    return body


def _build_upstream_headers(
    envelope: dict[str, Any],
    access_token: str,
    account_id: str | None,
) -> list[tuple[str, str]]:
    in_headers = envelope.get("headers") if isinstance(envelope.get("headers"), dict) else {}
    out: list[tuple[str, str]] = []
    seen_lower: set[str] = set()

    for k, v in in_headers.items():
        lk = str(k).strip().lower()
        if not lk or lk in DROP_REQUEST_HEADERS:
            continue
        clean_k = re.sub(r"[^A-Za-z0-9\-_]", "", str(k).strip())
        clean_v = _clean_header_value(v)
        if not clean_k or not clean_v:
            continue
        out.append((clean_k, clean_v))
        seen_lower.add(lk)

    out.append(("Authorization", f"Bearer {_clean_header_value(access_token)}"))
    if account_id:
        out.append(("ChatGPT-Account-Id", _clean_header_value(account_id)))
    if "originator" not in seen_lower:
        out.append(("originator", "codex_cli_rs"))
    if "user-agent" not in seen_lower:
        out.append(("User-Agent", "codex_cli_rs/0.179.0 (Debian GNU/Linux 12; x86_64)"))

    session_obj = envelope.get("session") if isinstance(envelope.get("session"), dict) else {}
    session_id = _clean_header_value(session_obj.get("session_id") or "")
    if session_id and "session_id" not in seen_lower and "session-id" not in seen_lower:
        out.append(("session_id", session_id))

    if "content-type" not in seen_lower:
        out.append(("Content-Type", "application/json"))
    if "accept" not in seen_lower:
        out.append(("Accept", "text/event-stream"))
    return out


async def _write_stdin_safely(proc: asyncio.subprocess.Process, payload: bytes) -> None:
    try:
        if proc.stdin is not None:
            proc.stdin.write(payload)
            await proc.stdin.drain()
            proc.stdin.close()
            try:
                await proc.stdin.wait_closed()
            except Exception:
                pass
    except Exception:
        pass


def build_app(cfg: dict[str, Any]) -> web.Application:
    token = cfg["internal_token"]
    engine = SlotPassthroughEngine(cfg)

    def check_auth(request: web.Request) -> web.Response | None:
        kt = request.headers.get("X-Kin-Internal-Token", "")
        it = request.headers.get("X-Internal-Token", "")
        if kt != token and it != token:
            return web.json_response(
                {"error": {"code": "unauthorized", "message": "unauthorized", "type": "kin_error"}},
                status=401,
                headers={"x-kin-upstream-sent": "0"},
            )
        return None

    async def handle_health(request: web.Request) -> web.Response:
        bad = check_auth(request)
        if bad:
            return bad
        rtype, container = engine._slot_runtime()
        return web.json_response({
            "ok": True,
            "abi": 1,
            "pid": os.getpid(),
            "vm_id": cfg["vm_id"],
            "device_id": cfg["device_id"],
            "version": "0.5.9",
            "codex_app_server_version": "0.179.0",
            "runtime_mode": rtype,
            "container": container or None,
            "ready": True,
            "last_error": engine.last_error,
        })

    async def handle_describe(request: web.Request) -> web.Response:
        bad = check_auth(request)
        if bad:
            return bad
        return web.json_response({
            "abi": 1,
            "kernel": "codex-app-server",
            "kernel_version": "0.179.0",
            "capabilities": ["responses"],
        })

    async def handle_interrupt(request: web.Request) -> web.Response:
        bad = check_auth(request)
        if bad:
            return bad
        rid = None
        try:
            body = await request.json()
            rid = body.get("request_id")
        except Exception:
            pass
        ok = await engine.cancel_request(rid)
        return web.Response(status=204 if ok else 409)

    async def handle_cancel(request: web.Request) -> web.Response:
        bad = check_auth(request)
        if bad:
            return bad
        rid = None
        try:
            body = await request.json()
            rid = body.get("request_id")
        except Exception:
            pass
        await engine.cancel_request(rid)
        return web.Response(status=204)

    async def handle_responses(request: web.Request) -> web.StreamResponse:
        bad = check_auth(request)
        if bad:
            return bad
        try:
            envelope = await request.json()
        except Exception as e:
            return web.json_response(
                {"error": {"code": "invalid_json", "message": str(e), "type": "invalid_request_error"}},
                status=400,
                headers={"x-kin-upstream-sent": "0"},
            )
        if not isinstance(envelope, dict):
            return web.json_response(
                {"error": {"code": "invalid_request", "message": "envelope must be object", "type": "invalid_request_error"}},
                status=400,
                headers={"x-kin-upstream-sent": "0"},
            )

        request_id = str(envelope.get("request_id") or f"req_{uuid.uuid4().hex[:16]}")
        want_stream = bool(envelope.get("stream", True))
        rtype, container = engine._slot_runtime()

        try:
            access_token, account_id = await engine._load_fresh_creds(rtype, container)
        except Exception as e:
            engine.last_error = str(e)
            return web.json_response(
                {"error": {"code": "credential_error", "message": str(e), "type": "authentication_error"}},
                status=401,
                headers={"x-kin-upstream-sent": "0"},
            )

        body = _build_upstream_body(envelope)
        headers = _build_upstream_headers(envelope, access_token, account_id)
        body_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")

        req_uid = uuid.uuid4().hex
        cfg_lines = [
            f'header = "{_curl_escape(k + ": " + v)}"\n'
            for k, v in headers
        ]
        cfg_content = "".join(cfg_lines).encode("utf-8")

        host_cfg_path: pathlib.Path | None = None
        proc: asyncio.subprocess.Process | None = None
        stdin_task: asyncio.Task | None = None

        try:
            if rtype == "docker":
                uid_gid, c_home = await engine._ensure_container_user(container)
                uid_i, gid_i = (int(x) for x in uid_gid.split(":"))
                codex_dir = engine.vm_dir / "cli-home" / ".codex"
                codex_dir.mkdir(parents=True, exist_ok=True)
                host_cfg_path = codex_dir / f".req_{req_uid}.cfg"
                host_cfg_path.write_bytes(cfg_content)
                os.chmod(host_cfg_path, 0o600)
                os.chown(host_cfg_path, uid_i, gid_i)
                os.chown(codex_dir, uid_i, gid_i)
                container_cfg_path = f"{c_home}/.codex/.req_{req_uid}.cfg"
                cmd = [
                    "docker", "exec", "-i", "-u", uid_gid, container,
                    "curl", "-sS", "--http2", "--no-buffer", "-i",
                    "--connect-timeout", str(DEFAULT_CONNECT_TIMEOUT),
                    "--max-time", str(DEFAULT_MAX_TIME),
                    "-X", "POST", CODEX_RESPONSES_URL,
                    "-K", container_cfg_path,
                    "--data-binary", "@-",
                ]
            else:
                home = engine.vm_dir / "codex_home"
                home.mkdir(parents=True, exist_ok=True)
                host_cfg_path = home / f".req_{req_uid}.cfg"
                host_cfg_path.write_bytes(cfg_content)
                os.chmod(host_cfg_path, 0o600)
                cmd = [
                    "curl", "-sS", "--http2", "--no-buffer", "-i",
                    "--connect-timeout", str(DEFAULT_CONNECT_TIMEOUT),
                    "--max-time", str(DEFAULT_MAX_TIME),
                    "-X", "POST", CODEX_RESPONSES_URL,
                    "-K", str(host_cfg_path),
                    "--data-binary", "@-",
                ]
                if engine.proxy_url:
                    cmd.extend(["-x", engine.proxy_url])

            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            engine._active_procs[request_id] = proc
            engine._latest_req_id = request_id
            stdin_task = asyncio.create_task(_write_stdin_safely(proc, body_bytes))

            assert proc.stdout is not None
            buf = bytearray()
            status: int | None = None
            raw_resp_headers: list[tuple[str, str]] = []

            while True:
                found = _find_header_end(buf)
                if found is not None:
                    end_idx, sep_len = found
                    block = bytes(buf[:end_idx])
                    del buf[:end_idx + sep_len]
                    parsed = _parse_header_block(block)
                    if parsed is None:
                        continue
                    st_code, hdrs = parsed
                    # Skip HTTP 1xx informational or proxy CONNECT 200 preambles
                    if st_code in (100, 101, 102, 103) or (
                        st_code == 200 and block.lower().find(b"connection established") != -1
                    ):
                        continue
                    status = st_code
                    raw_resp_headers = hdrs
                    break
                chunk = await proc.stdout.read(8192)
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > 512 * 1024:
                    break

            if status is None:
                rc = await proc.wait()
                err_text = ""
                if proc.stderr is not None:
                    err_text = (await proc.stderr.read()).decode("utf-8", errors="replace").strip()
                if stdin_task:
                    await stdin_task
                    stdin_task = None
                engine.last_error = err_text[:400] or f"curl exit {rc}"
                upstream_sent = "0" if rc in PRE_SEND_CURL_EXIT_CODES else "1"
                return web.json_response(
                    {
                        "error": {
                            "code": "upstream_transport_error",
                            "message": engine.last_error,
                            "type": "server_error",
                        }
                    },
                    status=502,
                    headers={
                        "x-kin-upstream-sent": upstream_sent,
                        "x-codex-transport": "http",
                    },
                )

            fwd_headers: dict[str, str] = {}
            content_type = ""
            for k, v in raw_resp_headers:
                lk = k.lower()
                if lk in DROP_RESPONSE_HEADERS:
                    continue
                if lk == "content-type":
                    content_type = v
                # Preserve exact upstream header names/values (including x-codex-safety-buffering-*)
                fwd_headers[k] = v
            fwd_headers["x-kin-upstream-sent"] = "1"
            fwd_headers["x-codex-transport"] = "http"

            engine.last_error = None
            is_sse = "text/event-stream" in content_type.lower()

            if want_stream or status != 200 or not is_sse:
                if status == 200 and not content_type:
                    fwd_headers["Content-Type"] = "text/event-stream; charset=utf-8"
                if is_sse:
                    fwd_headers.setdefault("Cache-Control", "no-cache")
                sr = web.StreamResponse(status=status, headers=fwd_headers)
                await sr.prepare(request)
                try:
                    if buf:
                        await sr.write(bytes(buf))
                        buf.clear()
                    while True:
                        chunk = await proc.stdout.read(8192)
                        if not chunk:
                            break
                        await sr.write(chunk)
                    await sr.write_eof()
                except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
                    if proc.returncode is None:
                        try:
                            proc.terminate()
                        except Exception:
                            pass
                    raise
                await proc.wait()
                return sr

            # Non-streaming caller receiving SSE from upstream: aggregate final response object
            sse_chunks = [bytes(buf)] if buf else []
            buf.clear()
            while True:
                chunk = await proc.stdout.read(16384)
                if not chunk:
                    break
                sse_chunks.append(chunk)
            await proc.wait()
            completed = _extract_completed_sse_response(b"".join(sse_chunks))
            if completed is not None:
                fwd_headers["Content-Type"] = "application/json"
                return web.json_response(completed, status=200, headers=fwd_headers)
            return web.json_response(
                {
                    "error": {
                        "code": "upstream_empty_response",
                        "message": "SSE stream ended without response.completed",
                        "type": "server_error",
                    }
                },
                status=502,
                headers=fwd_headers,
            )
        finally:
            engine._active_procs.pop(request_id, None)
            if engine._latest_req_id == request_id:
                engine._latest_req_id = None
            if proc is not None and proc.returncode is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            if stdin_task is not None and not stdin_task.done():
                stdin_task.cancel()
                try:
                    await stdin_task
                except Exception:
                    pass
            if host_cfg_path is not None:
                try:
                    host_cfg_path.unlink(missing_ok=True)
                except Exception:
                    pass

    async def on_cleanup(_app: web.Application) -> None:
        await engine.stop()

    app = web.Application(client_max_size=int(cfg.get("max_request_bytes") or (64 * 1024 * 1024)))
    app.on_cleanup.append(on_cleanup)
    app.router.add_get("/internal/health", handle_health)
    app.router.add_get("/internal/v1/describe", handle_describe)
    app.router.add_post("/internal/v1/interrupt", handle_interrupt)
    app.router.add_post("/internal/v1/cancel", handle_cancel)
    app.router.add_post("/internal/v1/codex/responses", handle_responses)
    app.router.add_post("/internal/v1/codex/responses/packed", handle_responses)
    return app


async def serve(cfg: dict[str, Any]) -> None:
    sock_path = cfg["socket_path"]
    pathlib.Path(sock_path).parent.mkdir(parents=True, exist_ok=True)
    if os.path.exists(sock_path):
        os.unlink(sock_path)
    app = build_app(cfg)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.UnixSite(runner, sock_path)
    await site.start()
    try:
        os.chmod(sock_path, 0o600)
    except OSError:
        pass
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass
    await stop_event.wait()
    await runner.cleanup()
    try:
        if os.path.exists(sock_path):
            os.unlink(sock_path)
    except OSError:
        pass


def main() -> None:
    args = sys.argv[1:]
    if args == ["--version"]:
        sys.stdout.write(VERSION_STR + "\n")
        sys.stdout.flush()
        sys.exit(0)
    if len(args) == 2 and args[0] == "--shared":
        sys.stderr.write("shared mode disabled for per-slot container isolation\n")
        sys.stderr.flush()
        sys.exit(2)
    if len(args) != 1 or args[0].startswith("-"):
        usage_exit()
    with open(args[0], "r", encoding="utf-8") as f:
        cfg = json.load(f)
    for req in ("vm_id", "device_id", "socket_path", "credential_path", "internal_token"):
        val = cfg.get(req)
        if not isinstance(val, str) or not val.strip():
            sys.stderr.write(f"config error: missing or empty {req}\n")
            sys.stderr.flush()
            sys.exit(1)
    asyncio.run(serve(cfg))


if __name__ == "__main__":
    main()

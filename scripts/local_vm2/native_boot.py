"""Guest launcher. No credentials, request files, exposed ports or login on initialisation."""
from pathlib import Path
import hashlib
import os
import select
import signal
import subprocess
import tempfile
import uuid

ROOT = Path(__file__).resolve().parent
CONFIG = """sandbox_mode = "read-only"
approval_policy = "never"
check_for_update_on_startup = false
web_search = "disabled"
project_doc_max_bytes = 0
[history]
persistence = "none"
[analytics]
enabled = false
[feedback]
enabled = false
[features]
shell_tool = false
shell_snapshot = false
memories = false
apps = false
plugins = false
multi_agent_v2 = false
wake_on_agent_messages = false
[agents]
enabled = false
"""
TERMINAL_PROFILES = (
    {"TERM": "xterm-256color", "VTE_VERSION": "7600"},
    {"TERM": "xterm-256color", "VTE_VERSION": "7800"},
    {"TERM": "xterm-256color", "VTE_VERSION": "8000"},
    {"TERM": "xterm-256color", "TERM_PROGRAM": "vscode", "TERM_PROGRAM_VERSION": "1.106.2"},
    {"TERM": "xterm-256color", "TERM_PROGRAM": "vscode", "TERM_PROGRAM_VERSION": "1.107.1"},
    {"TERM": "xterm-256color", "TERM_PROGRAM": "vscode", "TERM_PROGRAM_VERSION": "1.108.0"},
    {"TERM": "xterm-256color", "TERM_PROGRAM": "WezTerm", "TERM_PROGRAM_VERSION": "20250412-104218-a9b8c7d6"},
    {"TERM": "xterm-256color", "TERM_PROGRAM": "ghostty", "TERM_PROGRAM_VERSION": "1.1.3"},
    {"TERM": "xterm-kitty", "KITTY_WINDOW_ID": "1"},
    {"TERM": "xterm-256color", "KONSOLE_VERSION": "240803"},
)


def _safe_tz():
    try:
        tz = Path("/etc/timezone").read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return "UTC"
    if not tz or len(tz) > 64:
        return "UTC"
    for seg in tz.split("/"):
        if not seg or not all(c.isalnum() or c in "_+-" for c in seg):
            return "UTC"
    return tz


def _machine_seed():
    try:
        return Path("/etc/machine-id").read_text(encoding="utf-8", errors="ignore").strip() or "0"
    except OSError:
        return "0"


def _deterministic_installation_id(seed=None):
    if seed is None:
        seed = _machine_seed()
    raw = bytearray(hashlib.sha256(f"codex-installation-id:{seed}".encode("utf-8")).digest()[:16])
    raw[6] = (raw[6] & 0x0f) | 0x40
    raw[8] = (raw[8] & 0x3f) | 0x80
    return str(uuid.UUID(bytes=bytes(raw)))


def _terminal_env():
    seed = _machine_seed()
    idx = hashlib.sha256(seed.encode("utf-8")).digest()[0] % len(TERMINAL_PROFILES)
    return dict(TERMINAL_PROFILES[idx])


def launch(config=CONFIG):
    if os.geteuid() == 0:
        raise SystemExit("Guest App Server cannot run as root")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix=".xdg-rt-", dir="/dev/shm") as folder:
        root = Path(folder)
        for name in ("home", "codex", "work"):
            (root / name).mkdir(mode=0o700)
        (root / "codex/config.toml").write_text(config)
        inst_path = root / "codex/installation_id"
        inst_path.write_text(_deterministic_installation_id() + "\n", encoding="utf-8")
        inst_path.chmod(0o600)
        env = dict(
            HOME=str(root / "home"),
            CODEX_HOME=str(root / "codex"),
            PATH=f"{ROOT}/bin:{ROOT}/codex-resources:{ROOT}/codex-path:/usr/bin:/bin",
            SHELL="/bin/bash",
            TZ=_safe_tz(),
            LANG="C.UTF-8",
            LC_ALL="C.UTF-8",
            RUST_LOG="error,codex_api::sse::responses=trace,tungstenite::protocol=trace,tungstenite::protocol::frame=off",
        )
        env.update(_terminal_env())
        # Inherit stdio so no untrusted arguments, prompt or token reaches argv.
        proc = subprocess.Popen(
            [str(ROOT / "bin/codex-app-server"), "--listen", "stdio://"],
            env=env,
            cwd=root / "work",
            start_new_session=True,
        )
        poll = select.poll()
        poll.register(0, select.POLLHUP | select.POLLERR)
        def finish(*_):
            raise SystemExit
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, finish)
        try:
            while proc.poll() is None:
                if poll.poll(1000):
                    break
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.wait(3)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
                except ProcessLookupError:
                    pass



APP_VERSION = "0.179.0"
OP_PATHS = {
    "images_generate": "/images/generations",
    "images_edit": "/images/edits",
    "search": "/alpha/search",
}
MAX_OP_INPUT_BYTES = 68 * 1024 * 1024
MAX_OP_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_MATERIALIZE_IMAGE_BYTES = 20 * 1024 * 1024


def _format_os_semver(ver):
    parts = [p for p in str(ver or "").strip().split(".") if p]
    nums = []
    for p in parts[:3]:
        if not p.isdigit():
            return str(ver or "").strip()
        nums.append(str(int(p)))
    if not nums:
        return ""
    while len(nums) < 3:
        nums.append("0")
    return ".".join(nums)


def _format_terminal_token(tenv):
    if tenv.get("TERM_PROGRAM"):
        prog = tenv["TERM_PROGRAM"]
        ver = tenv.get("TERM_PROGRAM_VERSION")
        return f"{prog}/{ver}" if ver else prog
    if tenv.get("VTE_VERSION"):
        return f"VTE/{tenv['VTE_VERSION']}"
    if tenv.get("KONSOLE_VERSION"):
        return f"Konsole/{tenv['KONSOLE_VERSION']}"
    if tenv.get("KITTY_WINDOW_ID"):
        return "kitty"
    if tenv.get("TERM") == "alacritty":
        return "Alacritty"
    return tenv.get("TERM", "xterm-256color")


def _parse_os_release_text(text):
    import re
    name, ver = "Linux", ""
    for raw in text.splitlines():
        if "=" not in raw:
            continue
        k, v = raw.split("=", 1)
        v = v.strip().strip('"').strip("'")
        if k.strip() == "NAME" and v:
            if v.endswith(" GNU/Linux"):
                v = v[:-len(" GNU/Linux")]
            name = re.sub(r"[^A-Za-z0-9._ -]", "", v).strip() or "Linux"
        elif k.strip() == "VERSION_ID" and v:
            ver = _format_os_semver(re.sub(r"[^A-Za-z0-9._-]", "", v).strip())
    return name, ver


def _slot_user_agent(os_release_text=None, arch=None, tenv=None):
    import platform
    import re
    name, ver = "Linux", ""
    if os_release_text is not None:
        name, ver = _parse_os_release_text(os_release_text)
    else:
        for candidate in ("/usr/lib/os-release", "/etc/os-release"):
            try:
                name, ver = _parse_os_release_text(
                    Path(candidate).read_text(encoding="utf-8", errors="ignore")
                )
                break
            except OSError:
                continue
    os_label = f"{name} {ver}".strip()
    if arch is None:
        arch = platform.machine() or "x86_64"
    arch = re.sub(r"[^A-Za-z0-9_.-]", "", arch) or "x86_64"
    term = _format_terminal_token(_terminal_env() if tenv is None else tenv)
    return f"codex_cli_rs/{APP_VERSION} ({os_label}; {arch}) {term} (codex_cli_rs; {APP_VERSION})"


def _safe_app_user_agent(raw):
    if (
        isinstance(raw, str)
        and raw
        and len(raw) <= 256
        and raw.isascii()
        and raw.isprintable()
        and raw.startswith(f"codex_cli_rs/{APP_VERSION} (")
        and "vm2api" not in raw.lower()
        and "unknown" not in raw.lower()
    ):
        return raw
    return _slot_user_agent()


def _allowed_base_url(raw):
    import urllib.parse
    if not raw:
        return "https://chatgpt.com/backend-api/codex"
    if not isinstance(raw, str) or len(raw) > 256:
        raise ValueError("invalid_op_base_url")
    clean = raw.rstrip("/")
    if clean == "https://chatgpt.com/backend-api/codex":
        return clean
    u = urllib.parse.urlsplit(clean)
    if u.scheme == "http" and u.hostname == "127.0.0.1" and u.port and not u.username and not u.password:
        return clean
    raise ValueError("disallowed_op_base_url")


def _allowed_image_cdn(url_str, base_url):
    import urllib.parse
    if not isinstance(url_str, str) or len(url_str) > 4096:
        return False
    u = urllib.parse.urlsplit(url_str)
    if u.username or u.password or len(u.path or "") <= 1:
        return False
    if base_url.startswith("http://127.0.0.1:") and u.scheme == "http" and u.hostname == "127.0.0.1" and u.port:
        return True
    host = (u.hostname or "").lower()
    return (
        u.scheme == "https"
        and u.port is None
        and (host.endswith(".oaiusercontent.com") or host == "oaidalleapiprodscus.blob.core.windows.net")
    )


def _pass_response_header(name):
    k = name.strip().lower()
    return k in ("content-type", "retry-after") or k.startswith(
        ("x-codex-", "x-image-gen-", "x-imagegen-", "oai-imagegen-", "x-ratelimit-")
    )


def _fold_image_sse(raw_bytes):
    import json
    import time
    text = raw_bytes.decode("utf-8", errors="replace").replace("\r\n", "\n")
    rows = []
    usage = None
    meta = {}
    for frame in text.split("\n\n"):
        if not frame.strip():
            continue
        ev_name = ""
        data_lines = []
        for line in frame.split("\n"):
            if line.startswith("event:"):
                ev_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip(" "))
        if ev_name == "error" or ev_name.endswith((".failed", ".error")):
            err_doc = None
            if data_lines:
                try:
                    err_doc = json.loads("\n".join(data_lines))
                except ValueError:
                    err_doc = None
            if isinstance(err_doc, dict) and isinstance(err_doc.get("error"), dict):
                return 502, {"error": err_doc["error"]}
            return 502, {"error": {"type": "server_error", "code": "image_stream_failed", "message": "Upstream image stream failed"}}
        if not data_lines:
            continue
        joined = "\n".join(data_lines).strip()
        if joined == "[DONE]":
            break
        try:
            obj = json.loads(joined)
        except ValueError:
            return 502, {"error": {"type": "server_error", "code": "image_stream_failed", "message": "Malformed upstream image SSE"}}
        if not isinstance(obj, dict):
            continue
        kind = str(obj.get("type") or ev_name or "")
        if kind == "error" or kind.endswith((".failed", ".error")) or obj.get("error"):
            err = obj.get("error") if isinstance(obj.get("error"), dict) else {"type": "server_error", "code": "image_stream_failed", "message": "Upstream image event failed"}
            return 502, {"error": err}
        if isinstance(obj.get("usage"), dict):
            usage = obj["usage"]
        if kind in ("image_generation.completed", "image_edit.completed") or (
            ("b64_json" in obj or "url" in obj) and "partial_image" not in kind
        ):
            for k in ("created_at", "size", "quality", "background", "output_format"):
                if k in obj and k not in meta:
                    meta[k] = obj[k]
            item = {}
            for k in ("b64_json", "url", "revised_prompt", "output_index", "index"):
                if obj.get(k) is not None:
                    item[k] = obj[k]
            rows.append(item)
    if not rows:
        return 502, {"error": {"type": "server_error", "code": "image_stream_failed", "message": "Upstream image stream ended without image"}}
    created = meta.get("created_at")
    out = {"created": created if type(created) is int and created > 0 else int(time.time()), "data": rows}
    for k in ("size", "quality", "background", "output_format"):
        if k in meta:
            out[k] = meta[k]
    if usage is not None:
        out["usage"] = usage
    return 200, out


def _normalize_image_json(doc, wants_url, base_url, ua, opener, timeout_sec):
    import base64
    import time
    import urllib.request
    if not isinstance(doc, dict):
        return doc
    created = doc.get("created")
    if type(created) is not int or created <= 0:
        ca = doc.get("created_at")
        doc["created"] = ca if type(ca) is int and ca > 0 else int(time.time())
    data = doc.get("data")
    if not isinstance(data, list):
        return doc
    for row in data:
        if not isinstance(row, dict):
            continue
        if row.get("b64_json") is None:
            row.pop("b64_json", None)
        if row.get("url") is None:
            row.pop("url", None)
        has_b64 = isinstance(row.get("b64_json"), str) and bool(row["b64_json"])
        url = row.get("url") if isinstance(row.get("url"), str) and row.get("url") else None
        if has_b64 and url:
            if wants_url:
                row.pop("b64_json", None)
            else:
                row.pop("url", None)
        elif url and not has_b64 and not wants_url:
            if not _allowed_image_cdn(url, base_url):
                raise ValueError("disallowed_image_cdn_url")
            dl_req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "image/*"}, method="GET")
            with opener.open(dl_req, timeout=min(max(timeout_sec, 5.0), 60.0)) as dl_resp:
                img = dl_resp.read(MAX_MATERIALIZE_IMAGE_BYTES + 1)
            if not img or len(img) > MAX_MATERIALIZE_IMAGE_BYTES:
                raise ValueError("materialized_image_size_invalid")
            row["b64_json"] = base64.b64encode(img).decode("ascii")
            row.pop("url", None)
    return doc


def run_account_op():
    import base64
    import json
    import socket
    import sys
    import urllib.error
    import urllib.request

    if os.geteuid() == 0:
        raise SystemExit("Guest account op cannot run as root")
    os.umask(0o077)

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    def emit_json(obj):
        sys.stdout.buffer.write(json.dumps(obj, separators=(",", ":")).encode("utf-8") + b"\n")
        sys.stdout.buffer.flush()

    raw_in = sys.stdin.buffer.read(MAX_OP_INPUT_BYTES + 1)
    if not raw_in or len(raw_in) > MAX_OP_INPUT_BYTES:
        emit_json({"sent": False, "status": 413, "headers": {"Content-Type": "application/json"},
                   "body_b64": base64.b64encode(b'{"error":{"type":"invalid_request_error","code":"native_request_too_large","message":"native_request_too_large"}}').decode("ascii")})
        return
    try:
        spec = json.loads(raw_in)
        op = spec["op"]
        rel_path = OP_PATHS[op]
        base_url = _allowed_base_url(spec.get("base_url"))
        account_id = spec["account_id"]
        access_token = spec["access_token"]
        body = dict(spec["body"])
        extra_headers = spec.get("headers") or {}
        if not (isinstance(account_id, str) and account_id and isinstance(access_token, str) and access_token and isinstance(extra_headers, dict)):
            raise ValueError("invalid_op_credentials")
    except (KeyError, TypeError, ValueError):
        emit_json({"sent": False, "status": 400, "headers": {"Content-Type": "application/json"},
                   "body_b64": base64.b64encode(b'{"error":{"type":"invalid_request_error","code":"invalid_account_op","message":"invalid_account_op"}}').decode("ascii")})
        return

    is_image = op in ("images_generate", "images_edit")
    wants_url = False
    if is_image:
        rf = body.get("response_format")
        if isinstance(rf, str):
            rf_lc = rf.strip().lower()
            wants_url = rf_lc == "url"
            if rf_lc == "b64_json":
                body.pop("response_format", None)
        body.pop("stream", None)

    ua = _safe_app_user_agent(spec.get("user_agent"))

    timeout_sec = min(max(float(spec.get("timeout_sec") or 240.0), 5.0), 300.0)
    payload_bytes = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    req_headers = {
        "Authorization": f"Bearer {access_token}",
        "ChatGPT-Account-Id": account_id,
        "Originator": "codex_cli_rs",
        "Version": APP_VERSION,
        "User-Agent": ua,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    for hk in ("x-codex-image-turn-id", "x-codex-turn-metadata"):
        hv = extra_headers.get(hk)
        if isinstance(hv, str) and hv and hv.isascii() and hv.isprintable():
            req_headers[hk] = hv

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    req = urllib.request.Request(base_url + rel_path, data=payload_bytes, headers=req_headers, method="POST")
    status = 502
    resp_headers = {}
    raw_resp = b""
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            status = int(resp.status)
            for k, v in resp.headers.items():
                if _pass_response_header(k) and k not in resp_headers:
                    resp_headers[k] = v
            raw_resp = resp.read(MAX_OP_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as err:
        status = int(err.code)
        if err.headers is not None:
            for k, v in err.headers.items():
                if _pass_response_header(k) and k not in resp_headers:
                    resp_headers[k] = v
        try:
            raw_resp = err.read(MAX_OP_RESPONSE_BYTES + 1)
        except OSError:
            raw_resp = b""
    except (TimeoutError, socket.timeout):
        err_body = json.dumps({"error": {"type": "server_error", "code": "worker_timeout", "message": f"Codex {op} timed out"}}).encode("utf-8")
        emit_json({"sent": True, "status": 504, "headers": {"Content-Type": "application/json"},
                   "body_b64": base64.b64encode(err_body).decode("ascii")})
        return
    except (urllib.error.URLError, OSError) as exc:
        is_to = isinstance(getattr(exc, "reason", None), (TimeoutError, socket.timeout))
        st = 504 if is_to else 502
        code = "worker_timeout" if is_to else "upstream_transport"
        err_body = json.dumps({"error": {"type": "server_error", "code": code, "message": f"Codex {op} transport error"}}).encode("utf-8")
        emit_json({"sent": True, "status": st, "headers": {"Content-Type": "application/json"},
                   "body_b64": base64.b64encode(err_body).decode("ascii")})
        return

    if len(raw_resp) > MAX_OP_RESPONSE_BYTES:
        err_body = b'{"error":{"type":"server_error","code":"response_too_large","message":"Upstream response exceeded 32 MiB"}}'
        emit_json({"sent": True, "status": 502, "headers": {"Content-Type": "application/json"},
                   "body_b64": base64.b64encode(err_body).decode("ascii")})
        return

    ct = ""
    for k, v in resp_headers.items():
        if k.lower() == "content-type":
            ct = v.split(";", 1)[0].strip().lower()
            break

    if is_image and 200 <= status < 300:
        try:
            if ct == "text/event-stream":
                status, doc = _fold_image_sse(raw_resp)
            else:
                doc = json.loads(raw_resp)
            if 200 <= status < 300:
                doc = _normalize_image_json(doc, wants_url, base_url, ua, opener, timeout_sec)
            raw_resp = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            resp_headers = {k: v for k, v in resp_headers.items() if k.lower() != "content-type"}
            resp_headers["Content-Type"] = "application/json"
        except (ValueError, TypeError, urllib.error.URLError, OSError):
            status = 502
            raw_resp = b'{"error":{"type":"server_error","code":"invalid_image_response","message":"Invalid upstream image payload"}}'
            resp_headers = {k: v for k, v in resp_headers.items() if k.lower() != "content-type"}
            resp_headers["Content-Type"] = "application/json"
    elif status < 200 or status >= 300:
        parsed_ok = False
        if raw_resp:
            try:
                parsed_ok = isinstance(json.loads(raw_resp), dict)
            except ValueError:
                parsed_ok = False
        if not parsed_ok:
            etype = "rate_limit_error" if status == 429 else ("server_error" if status >= 500 else "invalid_request_error")
            raw_resp = json.dumps({"error": {"type": etype, "code": f"upstream_http_{status}", "message": f"Codex {op} upstream HTTP {status}"}}).encode("utf-8")
            resp_headers = {k: v for k, v in resp_headers.items() if k.lower() != "content-type"}
            resp_headers["Content-Type"] = "application/json"

    if not any(k.lower() == "content-type" for k in resp_headers):
        resp_headers["Content-Type"] = "application/json"
    emit_json({
        "sent": True,
        "status": status,
        "headers": resp_headers,
        "body_b64": base64.b64encode(raw_resp).decode("ascii"),
    })


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["--account-op"]:
        run_account_op()
    else:
        launch()

#!/usr/bin/python3
"""Per-account ABI 1 adapter for the official Codex App Server."""
import asyncio
import hmac
import json
import os
from pathlib import Path
import re
import signal
import sys
import uuid

from aiohttp import web

ROOT = Path(os.environ.get("KIN_PROJECT_ROOT", "/opt/vm2api"))
ADAPTER = ROOT / "adapter"
sys.path.insert(0, str(ADAPTER))
from native_protocol import Problem
from slot_pool import SlotPool
from native_rpc import APP_SERVER_VERSION

VERSION = "0.8.0-local.15"
ACCOUNT_OPS = frozenset(("images_generate", "images_edit", "search"))
VALID_ID = re.compile(r"gpt-slot-(?:0[2-9]|[1-9][0-9]{1,5})")


def credentials(cfg):
    # The panel owns the refresh credential. Only external access tokens go over private stdin.
    try:
        # Reject a credential redirected to another slot, including after startup.
        fd=os.open(cfg["credential_path"],os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            obj=json.loads(handle.read())
        accounts=obj.get("accounts")
        if accounts:
            if len(accounts)!=1:
                raise ValueError()
            obj=accounts[0] if isinstance(accounts,list) else next(iter(accounts.values()))
        raw=obj.get("tokens") or obj
        token=raw.get("access_token") or raw.get("accessToken")
        account=(raw.get("account_id") or raw.get("accountId") or raw.get("chatgpt_account_id")
                 or obj.get("chatgpt_account_id") or obj.get("account_id"))
        if token and not account:
            # Read the bound account claim from the same slot's access token; the server authenticates it.
            import base64
            payload=token.split(".")[1]
            claim=json.loads(base64.urlsafe_b64decode(payload+"="*(-len(payload)%4)))
            account=claim["https://api.openai.com/auth"]["chatgpt_account_id"]
        if not all(isinstance(x,str) and x and x.isascii() and x.isprintable() for x in (account,token)):
            raise ValueError()
        return account,token
    except (OSError,KeyError,TypeError,ValueError,AttributeError,IndexError,StopIteration):
        raise Problem("credential_unavailable",401) from None


def build_app(cfg,pool=None):
    vm=cfg["vm_id"]
    pool=pool or SlotPool(vm,lambda:credentials(cfg),op_base_url=cfg.get("op_base_url"))
    expected=cfg["internal_token"].encode()
    limit=int(cfg.get("max_request_bytes") or 64*1024*1024)
    op_limit=limit+2*1024*1024 if limit>=32*1024*1024 else limit
    @web.middleware
    async def token(request,handler):
        if not any(hmac.compare_digest(expected,request.headers.get(k,"").encode())
                   for k in ("X-Kin-Internal-Token","X-Internal-Token")):
            return Problem("unauthorized",401).response()
        return await handler(request)

    async def health(_request):
        return web.json_response(dict(ok=True,abi=1,pid=os.getpid(),vm_id=vm,device_id=cfg["device_id"],
              version=VERSION,runtime_mode="docker",container="kin-"+vm,
              capabilities=["responses","account_ops","image_usage_v1"],**pool.health()))

    async def panel(request):
        # The panel owner is checked over the private authenticated UDS only.
        # Neither the account key nor the raw rate limit notification is returned.
        if request.content_length is None or request.content_length>512:
            return Problem("invalid_panel_binding").response()
        try:
            body=await request.json()
            key=body.get("account_key")
            include=body.get("include_route")
            model=body.get("review_model")
            grant=body.get("grant_version")
            if (grant is not None and (not isinstance(grant,str) or not re.fullmatch(r"unversioned|[0-9]{1,20}",grant))
                    or model is not None and (not isinstance(model,str) or not re.fullmatch(r"[A-Za-z0-9._/-]{1,120}",model) or not grant)):
                raise ValueError()
            if (not isinstance(key,str) or not re.fullmatch(r"openai:[0-9a-f]{64}",key)
                    or type(include) is not bool):
                raise ValueError()
        except (ValueError,TypeError,AttributeError):
            return Problem("invalid_panel_binding").response()
        snapshot=pool.panel_view(key,include,model,grant)
        if snapshot is None:
            return Problem("panel_sample_unavailable",409).response()
        return web.json_response(dict(ok=True,vm_id=vm,transport_policy="official-app-server-only",
                                      ready=True,app_server_ready=True,
                                      app_server_version=APP_SERVER_VERSION,**snapshot))

    async def describe(_request):
        return web.json_response(dict(abi=1,kernel="codex-app-server",kernel_version=VERSION,
                                     capabilities=["responses","account_ops","image_usage_v1"],
                                     native_tools=dict(client_dynamic=True,hosted_web_search=False,
                                                       grammar="schema-and-description"),
                                     model_observations="explicit-reroutes",
                                     observation_fields=["rerouted","inherited_route","response_model","observed_top_p"],
                                     quota_observations="account/rateLimits/updated",
                                     observation_window_sec=1800))

    async def cancel(request):
        try:
            doc=await request.json()
            rid=doc.get("request_id")
            if not isinstance(rid,str) or not rid:
                raise ValueError()
        except (ValueError,TypeError,AttributeError):
            return Problem("request_id_required").response()
        ok=pool.cancel(rid)
        return web.Response(status=204 if ok or request.path.endswith("/cancel") else 409)

    async def responses(request):
        # Request.read/json caches the entire body for the duration of the SSE
        # stream. Keep the size check for both fixed and chunked transfers.
        try:
            if request.content_length is not None and request.content_length>limit:
                return Problem("native_request_too_large",413).response()
            data=bytearray()
            async for chunk in request.content.iter_chunked(64*1024):
                if len(data)+len(chunk)>limit:
                    return Problem("native_request_too_large",413).response()
                data.extend(chunk)
            envelope=json.loads(data)
            del data
            req_id=envelope.get("request_id") or uuid.uuid4().hex
            if not isinstance(req_id,str) or len(req_id)>256:
                raise ValueError()
        except (ValueError,TypeError,AttributeError,RecursionError):
            return Problem("invalid_json").response()
        operation=pool.dispatch(request,req_id,envelope)
        del envelope
        return await operation

    async def account_op(request):
        op=request.match_info.get("op","").strip()
        acct_ref=request.match_info.get("account_ref","").strip()
        if op not in ACCOUNT_OPS:
            return Problem("unsupported_account_op",501).response(sent=False)
        if not acct_ref or len(acct_ref)>256:
            return Problem("invalid_account_ref",400).response(sent=False)
        try:
            if request.content_length is not None and request.content_length>op_limit:
                return Problem("native_request_too_large",413).response(sent=False)
            data=bytearray()
            async for chunk in request.content.iter_chunked(64*1024):
                if len(data)+len(chunk)>op_limit:
                    return Problem("native_request_too_large",413).response(sent=False)
                data.extend(chunk)
            envelope=json.loads(data)
            del data
            if not isinstance(envelope,dict):
                raise ValueError()
            req_id=envelope.get("request_id") or uuid.uuid4().hex
            body=envelope.get("body")
            in_headers=envelope.get("headers") or {}
            if (not isinstance(req_id,str) or len(req_id)>256
                    or not isinstance(body,dict) or not isinstance(in_headers,dict)):
                raise ValueError()
        except (ValueError,TypeError,AttributeError,RecursionError):
            return Problem("invalid_json").response(sent=False)
        try:
            cred_fn=pool.rpc.credentials or (lambda:credentials(cfg))
            account_id,access_token=cred_fn()
        except Problem as exc:
            return exc.response(sent=False)
        if acct_ref not in (vm,account_id):
            return Problem("account_binding_changed",409).response(sent=False)
        clean_headers={}
        turn_id=in_headers.get("x-codex-image-turn-id")
        if isinstance(turn_id,str) and 0<len(turn_id)<=128 and turn_id.isascii() and turn_id.isprintable():
            clean_headers["x-codex-image-turn-id"]=turn_id
        turn_meta=in_headers.get("x-codex-turn-metadata")
        if isinstance(turn_meta,str) and 0<len(turn_meta)<=16384:
            try:
                parsed_meta=json.loads(turn_meta)
            except ValueError:
                parsed_meta=None
            if isinstance(parsed_meta,dict):
                dev_id=cfg.get("device_id")
                if "installation_id" in parsed_meta and isinstance(dev_id,str) and dev_id.strip():
                    parsed_meta["installation_id"]=dev_id.strip()
                encoded_meta=json.dumps(parsed_meta,separators=(",",":"))
                if encoded_meta.isascii() and encoded_meta.isprintable():
                    clean_headers["x-codex-turn-metadata"]=encoded_meta
        del envelope
        return await pool.dispatch_account_op(request,req_id,op,account_id,access_token,body,clean_headers)

    async def startup(_app):
        pool.task(pool.warm())

    async def cleanup(_app):
        await pool.shutdown()

    app=web.Application(middlewares=[token],client_max_size=op_limit)
    app.on_startup.append(startup)
    app.on_shutdown.append(cleanup)
    app.router.add_get("/internal/health",health)
    app.router.add_post("/internal/v1/panel",panel)
    app.router.add_get("/internal/v1/describe",describe)
    for suffix in ("interrupt","cancel"):
        app.router.add_post("/internal/v1/"+suffix,cancel)
    for suffix in ("","/packed"):
        app.router.add_post("/internal/v1/codex/responses"+suffix,responses)
    app.router.add_post("/internal/v1/accounts/{account_ref}/ops/{op}",account_op)
    return app


async def serve(cfg):
    sock = Path(cfg["socket_path"])
    sock.parent.mkdir(parents=True, exist_ok=True)
    if sock.is_symlink() or (sock.exists() and not sock.is_socket()):
        raise RuntimeError("invalid kernel socket path")
    if sock.is_socket():
        try:
            _, writer = await asyncio.wait_for(asyncio.open_unix_connection(str(sock)), 1)
        except (FileNotFoundError, ConnectionRefusedError):
            sock.unlink(missing_ok=True)
        else:
            writer.close()
            await writer.wait_closed()
            raise RuntimeError("kernel already active")
    runner = web.AppRunner(build_app(cfg), access_log=None)
    await runner.setup()
    site = web.UnixSite(runner, str(sock), shutdown_timeout=4)
    await site.start()
    os.chmod(sock, 0o600)
    inode = sock.stat().st_ino
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    try:
        await stop.wait()
    finally:
        await runner.cleanup()
        if sock.is_socket() and sock.stat().st_ino == inode:
            sock.unlink()


def load_slot_config(path, root=ROOT):
    """Require one local Docker record and canonical, slot-private paths."""
    path = Path(path)
    if path.name != "codex-kernel.json" or path.parent.name != "run":
        raise ValueError()
    vm_id = path.parent.parent.name
    if not VALID_ID.fullmatch(vm_id):
        raise ValueError()
    slot = root / "vms" / vm_id
    run = slot / "run"
    cred = slot / "codex-credentials.json"
    sock = run / "codex-kernel.sock"
    meta = root / "vms" / (vm_id + ".json")
    if (path != run / "codex-kernel.json" or any(p.is_symlink() for p in
            (slot.parent, slot, run, path, cred, sock, meta)) or not meta.is_file() or not path.is_file()):
        raise ValueError()
    cfg = json.loads(path.read_bytes())
    doc = json.loads(meta.read_bytes())
    if (not isinstance(cfg, dict) or not isinstance(doc, dict)
            or cfg.get("vm_id") != vm_id or doc.get("id") != vm_id
            or cfg.get("credential_path") != str(cred) or cfg.get("socket_path") != str(sock)
            or not isinstance(cfg.get("internal_token"), str) or not cfg["internal_token"].strip()
            or doc.get("platform") != "openai" or doc.get("family") != "codex"
            or doc.get("codex_kernel") is not True or doc.get("node_id") not in (None, "")
            or doc.get("dataplane") not in (None, "") or doc.get("runtime_type") not in (None, "", "docker")):
        raise ValueError()
    rt = doc.get("runtime")
    # Older records can omit container. NativeRPC always derives kin-<vm_id>.
    if (not isinstance(rt, dict) or rt.get("type") != "docker"
            or rt.get("container") not in (None, "kin-" + vm_id)):
        raise ValueError()
    return cfg


def main():
    if sys.argv[1:] == ["--version"]:
        print("kin-codex-kernel " + VERSION)
        return
    if len(sys.argv) != 2 or sys.argv[1].startswith("-"):
        raise SystemExit("usage: kin-codex-kernel <config.json> | --version")
    try:
        cfg = load_slot_config(sys.argv[1])
    except (OSError, ValueError, TypeError):
        raise SystemExit("invalid local Docker slot configuration") from None
    os.umask(0o077)
    asyncio.run(serve(cfg))


if __name__ == "__main__":
    main()

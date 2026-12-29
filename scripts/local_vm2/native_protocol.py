"""Translate only public Responses items into the official App Server v2 protocol."""
import hashlib
import json
import re
import secrets
import math
import time
from aiohttp import web

NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
# App Server 0.179 reserves these names for built-in execution. The bridge
# only exposes caller-declared *client* functions, never a local executor.
RESERVED_LOCAL_TOOLS = frozenset(("exec_command","shell_command"))
CLIENT_PREFIX = "vm2_client_"
CUSTOM_PAYLOAD_KEYS = frozenset(("input","code","source","script","javascript","js","patch",
                                 "command","cmd","text","content","payload"))
CUSTOM_METADATA_KEYS = frozenset(("title","description"))


def wire_name(name,namespace=None):
    if namespace:
        return "bridge_"+hashlib.sha256(encode([namespace,name])).hexdigest()[:22]
    if name in RESERVED_LOCAL_TOOLS:
        return CLIENT_PREFIX+name
    if name.startswith(CLIENT_PREFIX):
        return CLIENT_PREFIX+"named_"+hashlib.sha256(encode(name)).hexdigest()[:24]
    return name


OVERLOAD = {"server_is_overloaded","overloaded","overloaded_error","provider_overloaded",
            "capacity","insufficient_capacity","model_capacity_exceeded","at_capacity"}
CLIENT_INPUT_CODES = frozenset((
    "invalid_image","image_too_large","unsupported_file",
    "invalid_prompt","content_policy_violation",
    "invalid_access_program","unsupported_access_program",
    "audio_too_large","audio_too_short","invalid_audio",
    "invalid_audio_data","invalid_audio_format","missing_audio_sample_rate",
))
SERVER_FAULT_CODES = frozenset((
    "server_error","servererror","internalservererror",
    "stream_timeout","stream_reset","upstream_stream_error",
))


def encode(value):
    return json.dumps(value,ensure_ascii=False,separators=(",",":"),allow_nan=False).encode()


def uid(prefix):
    return prefix+secrets.token_hex(16)


class Problem(Exception):
    def __init__(self,code,status=400,retry=0,detail=None):
        super().__init__(code)
        self.code,self.status,self.retry,self.detail=code,status,retry,detail

    def error(self):
        kind=("invalid_request_error" if self.status in (400,409,413,422) else
              "rate_limit_error" if self.status==429 else "server_error")
        return {"type":kind,"message":self.code,"code":self.code}

    def response(self,sent=False,*,validation=False):
        headers=transport_headers(sent)
        if validation and not sent and self.status==400 and re.fullmatch(r"[a-z][a-z0-9_]{0,79}",self.code):
            # Set only by the local Plan parser, before contacting the App Server.
            headers["x-vm2-native-validation"]=self.code
        if self.retry:
            headers["Retry-After"]=str(self.retry)
        if sent and self.status==429 and self.code=="native_rate_limited":
            # The App Server has already accepted work. Do not repeat it on
            # another slot, including a turn that submitted a tool result.
            headers["x-should-failover"]="false"
        return web.json_response({"error":self.error()},status=self.status,headers=headers)


def transport_headers(sent=True):
    return {"x-kin-upstream-sent":str(int(sent)),"x-codex-transport":"app-server",
            "cache-control":"no-store"}


def classify_error(err):
    """Only inspect errors from the RPC protocol. Never include prompt text in an error or log."""
    if not isinstance(err,dict):
        return Problem("native_turn_failed",502,detail="native_turn_failed:non_dict")
    codes=set()
    text_parts=[]
    retry_hints=[]
    status=None
    def collect(d,depth=0,advice=True):
        nonlocal status
        if not isinstance(d,dict) or depth>5:
            return
        for k,v in d.items():
            if k in ("code","type","providerErrorCode","provider_error_code","codexErrorInfo") and isinstance(v,str):
                codes.add(v.lower())
            if k in ("message","additionalDetails","additional_details") and isinstance(v,str):
                text_parts.append(v.lower()[:400])
            if k in ("httpStatusCode","http_status_code","status") and type(v) is int:
                status=v
            # Use structured provider advice only. No duration parsing from
            # model output, localized messages or unrelated account windows.
            if advice and k in ("retryAfterSeconds","retry_after_seconds","retry_after","retryAfterMs",
                     "retry_after_ms","resetsAt","resets_at","resetsAtMs","resets_at_ms") and type(v) in (int,float) and 0<v<10**13:
                if k in ("resetsAt","resets_at","resetsAtMs","resets_at_ms"):
                    delay=(v/1000 if k in ("resetsAtMs","resets_at_ms") else v)-time.time()
                elif k in ("retryAfterMs","retry_after_ms"):
                    delay=v/1000
                else:
                    delay=v
                if 0<delay<=7*86400+300:
                    retry_hints.append(math.ceil(delay))
            if isinstance(v,dict):
                if isinstance(k,str):
                    codes.add(k.lower())
                collect(v,depth+1,advice and k in ("codexErrorInfo","upstream","error","data",
                                                  "usageLimitExceeded","rateLimitExceeded","usage_limit_reached"))
    collect(err)
    blob=" ".join(text_parts)
    # Official 0.179.0 can turn an upstream 503 into a typed unit variant,
    # dropping the HTTP status and provider code on its JSON-RPC event.
    # Do not infer a two-hour backoff from free text or a generic 503.
    if err.get('codexErrorInfo')=='serverOverloaded' or codes & OVERLOAD:
        return Problem("server_is_overloaded",503,7200)
    if status==429 or codes & {"rate_limit_exceeded","usagelimitexceeded","ratelimitexceeded",
                                "usage_limit_exceeded","usage_limit_reached"}:
        return Problem("native_rate_limited",429,max(retry_hints,default=60))
    if status in (401,403) or "unauthorized" in codes:
        return Problem("native_unauthorized",status or 401)
    # A malformed WAV or a local JSON-RPC validation error says nothing about
    # model capability. Forward an audio rejection only with specific evidence.
    audio_reject=(err.get("code")!=-32602 and status in (None,400,422) and (
        bool(codes & {"unsupported_input_audio","audio_input_not_supported"})
        or any(not re.search(r"\b(?:encoding|format|codec|size|length|source|url)s?\b", part) and re.search(
            r"\b(?:does not support audio(?: input)?|audio input is (?:not supported|unsupported)|"
            r"unsupported value: ['\x22]?input_audio|input_audio['\x22]? (?:is )?(?:not supported|unsupported))\b", part)
               for part in text_parts)))
    bad_req=(
        err.get("code")==-32602
        or status==400
        or "badrequest" in codes
        or "invalid_request_error" in codes
        or "bad request" in blob
        or "400 bad request" in blob
        or "invalid_request_error" in blob
        or "invalid_value" in blob
        or "unsupported_value" in blob
        or audio_reject
    )
    if codes & {"contextwindowexceeded","context_length_exceeded"}:
        return Problem("context_length_exceeded",400)
    if (err.get("code")!=-32602 and (status is None or 400<=status<500)
            and not (codes & SERVER_FAULT_CODES)):
        matched_input=sorted(codes & CLIENT_INPUT_CODES)
        if matched_input:
            return Problem(matched_input[0],400)
    if bad_req:
        if audio_reject:
            return Problem("upstream_audio_rejected",400)
        return Problem("native_invalid_params",400)
    # 0.179.0 reports receive timeouts as 'other'. Recognize only its two
    # exact public messages. Never infer an idle timeout from arbitrary text,
    # a provider error, or a status-bearing response.
    if (status is None and codes=={"other"} and err.get("codexErrorInfo")=="other"
            and err.get("message") in (
                "stream disconnected before completion: idle timeout waiting for SSE",
                "stream disconnected before completion: idle timeout waiting for websocket")):
        return Problem("native_upstream_idle_timeout",504)
    # Provider codes and nested field names can contain private or untrusted values.
    public={"streamdisconnected","responsefailed","connectionfailed","other","servererror","internalservererror"}
    detail=",".join(sorted(codes & public)[:3]) or (str(status) if status and 400<=status<=599 else "unknown")
    return Problem("native_turn_failed",502,detail="native_turn_failed:"+detail)


def text_content(value):
    if isinstance(value,str):
        return value
    if isinstance(value,list) and all(isinstance(x,dict) and x.get("type") in
            ("text","input_text","output_text") and isinstance(x.get("text"),str) for x in value):
        return "\n".join(x["text"] for x in value)
    raise Problem("unsupported_text_content")


def user_input(content):
    if isinstance(content,str):
        content=[{"type":"input_text","text":content}]
    if not isinstance(content,list) or not content:
        raise Problem("empty_user_input")
    result=[]
    for part in content:
        if not isinstance(part,dict):
            raise Problem("invalid_content_part")
        kind=part.get("type")
        if kind in ("text","input_text") and isinstance(part.get("text"),str):
            result.append(dict(type="text",text=part["text"],text_elements=[]))
        elif kind=="input_image":
            image=part.get("image_url")
            file=part.get("file_id")
            if isinstance(image,str) and image.startswith(("data:image/","https://")):
                obj=dict(type="image",url=image)
            elif isinstance(file,str) and file:
                obj=dict(type="image",fileId=file)
            else:
                raise Problem("unsupported_image_source")
            if part.get("detail") in ("auto","low","high","original"):
                obj["detail"]=part["detail"]
            result.append(obj)
        elif kind=="input_audio":
            audio=part.get("audio_url")
            nested=part.get("input_audio")
            file=part.get("file_id")
            if isinstance(audio,str) and audio.startswith(("data:audio/","https://")):
                obj=dict(type="audio",url=audio)
            elif isinstance(nested,dict) and isinstance(nested.get("data"),str) and nested["data"]:
                raw_data=nested["data"]
                if raw_data.startswith("data:audio/"):
                    obj=dict(type="audio",url=raw_data)
                else:
                    fmt=nested.get("format") or "wav"
                    if not isinstance(fmt,str) or not re.fullmatch(r"[a-zA-Z0-9.+-]{1,16}",fmt):
                        raise Problem("unsupported_audio_source")
                    obj=dict(type="audio",url=f"data:audio/{fmt.lower()};base64,{raw_data}")
            elif isinstance(file,str) and file:
                obj=dict(type="audio",fileId=file)
            else:
                raise Problem("unsupported_audio_source")
            result.append(obj)
        else:
            raise Problem("unsupported_native_content")
    return result


def agent_message(item):
    """Keep agent mail as unprivileged history, never a user prompt or an RPC request."""
    def valid_address(v):
        return isinstance(v,str) and 0<len(v)<=512 and v.isprintable() and v.strip()
    if not all(valid_address(item.get(k)) for k in ("author","recipient")):
        raise Problem("invalid_agent_message")
    parts=item.get("content")
    if not isinstance(parts,list) or not parts:
        raise Problem("invalid_agent_message")
    clean=[]
    for part in parts:
        if not isinstance(part,dict):
            raise Problem("invalid_agent_message")
        kind=part.get("type")
        if kind=="input_text" and isinstance(part.get("text"),str):
            clean.append(dict(type=kind,text=part["text"]))
        elif kind=="encrypted_content" and isinstance(part.get("encrypted_content"),str) and part["encrypted_content"]:
            clean.append(dict(type=kind,encrypted_content=part["encrypted_content"]))
        else:
            raise Problem("invalid_agent_message")
    return dict(type="agent_message",author=item["author"],recipient=item["recipient"],content=clean)


def custom_input(args):
    if isinstance(args,str):
        return args
    if isinstance(args,dict):
        # Never guess between competing scripts, ignore execution options, or log argument keys.
        payload=None
        for key,value in args.items():
            if key in CUSTOM_METADATA_KEYS and isinstance(value,str):
                continue
            if key not in CUSTOM_PAYLOAD_KEYS or not isinstance(value,str) or (payload is not None and payload!=value):
                break
            payload=value
        else:
            if payload is not None:
                return payload
        raise Problem("missing_custom_input",502,detail=f"missing_custom_input:fields={len(args)}")
    raise Problem("invalid_tool_args",502)


def tool_result(val):
    if isinstance(val,dict):
        if isinstance(val.get("content"),list) and set(val)<={"content","success"}:
            val=val["content"]
        elif isinstance(val.get("body"),list) and set(val)<={"body","success"}:
            val=val["body"]
    if isinstance(val,str):
        items=[{"type":"inputText","text":val}]
    elif isinstance(val,list):
        if not val:
            items=[{"type":"inputText","text":""}]
        else:
            items=[]
            for raw_part in val:
                if not isinstance(raw_part,dict):
                    raise Problem("invalid_content_part")
                rkind=raw_part.get("type")
                if rkind=="output_text" and isinstance(raw_part.get("text"),str):
                    items.append({"type":"inputText","text":raw_part["text"]})
                    continue
                if rkind=="input_file":
                    fid=raw_part.get("file_id")
                    fname=raw_part.get("filename")
                    if isinstance(fname,str) and fname and fname.isprintable() and len(fname)<=256:
                        items.append({"type":"inputText","text":f"[file attachment omitted: filename={fname}]"})
                    elif isinstance(fid,str) and fid and fid.isprintable() and len(fid)<=256:
                        items.append({"type":"inputText","text":f"[file attachment omitted: file_id={fid}]"})
                    else:
                        items.append({"type":"inputText","text":"[file attachment omitted]"})
                    continue
                for item in user_input([raw_part]):
                    if item["type"]=="text":
                        items.append({"type":"inputText","text":item["text"]})
                    elif item["type"]=="image" and "url" in item and item["url"].startswith(("data:image/","https://")):
                        items.append({"type":"inputImage","imageUrl":item["url"]})
                    elif item["type"]=="audio" and "url" in item and item["url"].startswith(("data:audio/","https://")):
                        items.append({"type":"inputAudio","audioUrl":item["url"]})
                    else:
                        fid = item.get("fileId")
                        kind = item.get("type", "unknown")
                        if isinstance(fid, str) and fid and fid.isprintable() and len(fid) <= 256:
                            items.append({"type": "inputText", "text": f"[{kind} attachment omitted: file_id={fid}]"})
                        else:
                            items.append({"type": "inputText", "text": f"[{kind} attachment omitted]"})
    else:
        raise Problem("invalid_tool_output")
    return {"success":True,"contentItems":items}


def apply_custom_format(schema,fmt):
    """Dynamic functions accept JSON Schema. Never execute caller-provided grammars."""
    if fmt.get("type")!="grammar":
        return
    source=fmt["definition"]
    if not source.strip() or len(source.encode("utf-8"))>65536:
        raise Problem("unsupported_custom_tool_grammar")
    field=schema["properties"]["input"]
    syntax=fmt.get("syntax") or "lark"
    # Keep the full specification visible even for productions without a JSON
    # Schema equivalent. Such productions still require client-side validation.
    field["description"]+="\nInput grammar ("+syntax+"):\n"+source
    if syntax=="regex":
        field["pattern"]="^(?:"+source+")$"
        return
    head,sep,expr=source.partition(":")
    if sep and head.strip()=="start":
        expr=expr.strip()
        if expr==r"/[\s\S]+/":
            field["minLength"]=1
        elif expr.startswith('"') and len(expr)<4096:
            try:
                parsed=json.loads(expr)
            except ValueError:
                return
            if isinstance(parsed,str):
                field["enum"]=[parsed]


def tool_defs(items,choice):
    if not isinstance(items,list):
        raise Problem("invalid_tools")
    # Accept either a flat list of tool dicts or a list of snapshot batches (top-level + additional_tools).
    if items and all(isinstance(x,list) for x in items):
        batches=items
    else:
        batches=[items]
    if choice=="none":
        return [],{},False
    target=None
    if isinstance(choice,dict):
        nested=choice.get("function") or {}
        target=choice.get("name") or (nested.get("name") if isinstance(nested,dict) else None)
        if not isinstance(target,str) or not target:
            raise Problem("unsupported_tool_choice")
    elif choice not in (None,"auto","required"):
        raise Problem("unsupported_tool_choice")
    specs=[]
    spec_index={}
    aliases={}
    batch_seen=set()
    def one(item,namespace=None):
        if not isinstance(item,dict):
            raise Problem("invalid_tool")
        kind=item.get("type","function")
        if kind=="namespace" and not namespace:
            ns=item.get("name")
            if not isinstance(ns,str) or not NAME.fullmatch(ns) or not isinstance(item.get("tools"),list):
                raise Problem("invalid_tool_namespace")
            for nested in item["tools"]:
                one(nested,ns)
            return
        if kind not in ("function","custom"):
            raise Problem("unsupported_hosted_tool")
        raw=item.get("function",item)
        if not isinstance(raw,dict):
            raise Problem("invalid_tool")
        name=raw.get("name")
        if not isinstance(name,str) or not NAME.fullmatch(name):
            raise Problem("invalid_tool_name")
        if target and target!=name:
            return
        wire=wire_name(name,namespace)
        if wire in batch_seen:
            raise Problem("duplicate_tool_name")
        batch_seen.add(wire)
        desc=raw.get("description") or ""
        if not isinstance(desc,str):
            raise Problem("invalid_tool_description")
        if namespace:
            desc=f"{namespace}.{name} "+desc
        elif wire!=name:
            desc=f"Client-provided tool {name}. Executed only by the requesting client. "+desc
        schema=raw.get("parameters") or {"type":"object","properties":{}}
        if kind=="custom":
            fmt=raw.get("format") or {}
            if not isinstance(fmt,dict):
                raise Problem("unsupported_custom_tool_grammar")
            fmt_type=fmt.get("type","text")
            if fmt_type=="grammar":
                if not isinstance(fmt.get("definition"),str) or fmt.get("syntax") not in (None,"lark","regex"):
                    raise Problem("unsupported_custom_tool_grammar")
            elif fmt_type!="text":
                raise Problem("unsupported_custom_tool_grammar")
            schema={"type":"object","properties":{"input":{"type":"string","description":"Exact raw tool input string. Pass the complete payload as this single JSON string field."}},
                    "required":["input"],"additionalProperties":False}
            apply_custom_format(schema,fmt)
        if not isinstance(schema,dict) or schema.get("type","object")!="object":
            raise Problem("unsupported_tool_schema")
        spec=dict(name=wire,description=desc,inputSchema=schema,deferLoading=False)
        aliases[wire]=(kind,name,namespace)
        if wire in spec_index:
            specs[spec_index[wire]]=spec
        else:
            spec_index[wire]=len(specs)
            specs.append(spec)
        if len(specs)>256:
            raise Problem("too_many_tools")
    for batch in batches:
        if not isinstance(batch,list) or len(batch)>256:
            raise Problem("invalid_tools")
        batch_seen=set()
        for item in batch:
            one(item)
    required=choice=="required" or bool(target)
    if required and not specs or target and len(specs)!=1:
        raise Problem("tool_choice_not_in_tools")
    return specs,aliases,required


class Plan:
    def __init__(self,envelope):
        body=envelope.get("body")
        if not isinstance(body,dict):
            raise Problem("missing_body")
        model=body.get("model")
        if not isinstance(model,str) or not re.fullmatch(r"[a-zA-Z0-9._/-]{1,120}",model):
            raise Problem("invalid_model")
        self.model=model
        self.stream=envelope.get("stream",True)
        if not isinstance(self.stream,bool):
            raise Problem("invalid_stream")
        headers=envelope.get("headers") or {}
        if not isinstance(headers,dict):
            raise Problem("invalid_headers")
        session=envelope.get("session") or {}
        if not isinstance(session,dict):
            raise Problem("invalid_session")
        native_sid=headers.get("x-vm2-native-session")
        if native_sid is not None:
            if not isinstance(native_sid,str) or len(native_sid)>512:
                raise Problem("invalid_session")
            self.sid=native_sid
        else:
            self.sid=session.get("session_id") or ""
        # The authenticated kernel envelope is separate from the client body.
        expected=headers.get("x-vm2-quota-owner")
        self.quota_owner=expected if isinstance(expected,str) and re.fullmatch(r"openai:[0-9a-f]{64}",expected) else None
        grant=headers.get("x-vm2-native-grant")
        self.review_grant=grant if self.quota_owner and isinstance(grant,str) and re.fullmatch(r"unversioned|[0-9]{1,20}",grant) else None
        self.owner=headers.get("x-vm2-native-owner") or self.sid
        if not isinstance(self.owner,str) or len(self.owner)>512:
            raise Problem("invalid_native_owner")
        self.prev=body.get("previous_response_id") or session.get("previous_response_id") or ""
        if not isinstance(self.sid,str) or len(self.sid)>512 or not isinstance(self.prev,str) or len(self.prev)>1024:
            raise Problem("invalid_session")
        # Gateway stamps both values on the authenticated UDS envelope. A legacy
        # local caller can still use the raw session ID before it is rewritten.
        marker=headers.get("x-vm2-native-probe")
        self.probe=(marker=="1" if marker is not None else
                    self.sid.strip().startswith(("audio-probe-","pelican-probe-","kin-test-")))
        self.instructions=body.get("instructions") or ""
        if not isinstance(self.instructions,str):
            raise Problem("invalid_instructions")
        for key in ("temperature","top_p","max_output_tokens","max_completion_tokens",
                    "truncation","logprobs","top_logprobs","frequency_penalty","presence_penalty","seed"):
            if body.get(key) is not None and not (key=="truncation" and body[key]=="disabled"):
                raise Problem("unsupported_native_"+key)
        if body.get("background") or body.get("store") or body.get("conversation"):
            raise Problem("native_ephemeral_threads_only")
        if body.get("generate") is False:
            # WebSocket warmups are acknowledged locally by the gateway. Never infer here.
            raise Problem("native_warmup_requires_gateway")
        items=body.get("input")
        if isinstance(items,str):
            items=[{"type":"message","role":"user","content":items}]
        if not isinstance(items,list) or not items or not all(isinstance(x,dict) for x in items):
            raise Problem("invalid_input")
        tools=body.get("tools") or []
        if not isinstance(tools,list):
            raise Problem("invalid_tools")
        tool_batches=[list(tools)]
        # Snapshots are declarations, not conversational turns. Extract even the last one.
        if any(item.get("type")=="additional_tools" for item in items):
            core=[]
            for item in items:
                if item.get("type")!="additional_tools":
                    core.append(item)
                    continue
                extra=item.get("tools")
                if extra is None and isinstance(item.get("tool"),dict):
                    extra=[item["tool"]]
                if not isinstance(extra,list):
                    raise Problem("invalid_additional_tools")
                tool_batches.append(list(extra))
            items=core
        self.parallel=body.get("parallel_tool_calls",True)
        if not isinstance(self.parallel,bool):
            raise Problem("invalid_parallel_tool_calls")
        self.history=[]
        self.outputs={}
        self.output_types={}
        self.input=None
        self.additional=len(tool_batches)>1
        self.developer=[]
        self.trailing_developer=[]
        self.raw_outputs=[]
        self.replay_tail=[]
        self.config={}
        def _norm_msg(m_role,m_content):
            if isinstance(m_content,str):
                m_content=[{"type":"output_text" if m_role=="assistant" else "input_text","text":m_content}]
            if not isinstance(m_content,list):
                raise Problem("invalid_message_history")
            for m_part in m_content:
                if not isinstance(m_part,dict) or m_part.get("type") not in ("input_text","output_text","input_image","input_audio"):
                    raise Problem("unsupported_history_content")
                if m_part["type"] in ("input_image","input_audio"):
                    user_input([m_part])
                elif not isinstance(m_part.get("text"),str):
                    raise Problem("invalid_message_history")
            return m_content
        output_types=("function_call_output","custom_tool_call_output")
        def note(x):
            return x.get("type","message")=="message" and x.get("role") in ("developer","system")
        # A reminder or agent notification may be interleaved with parallel tool results.
        # Retain the exact ordering for stateless recovery, and inject only the side messages
        # when the original App Server thread is still waiting on its RPC callbacks.
        tail=len(items)
        while tail and note(items[tail-1]):
            tail-=1
        scan=tail
        has_outputs=False
        while scan:
            x=items[scan-1]
            if x.get("type") in output_types:
                has_outputs=True
            elif x.get("type")!="agent_message" and not note(x):
                break
            scan-=1
        if has_outputs:
            tail=scan
        for x in items[tail:]:
            if x.get("type") in output_types:
                self.raw_outputs.append(x)
            else:
                x=(agent_message(x) if x.get("type")=="agent_message" else
                   dict(type="message",role=x["role"],content=_norm_msg(x["role"],x.get("content"))))
                self.trailing_developer.append(x)
            self.replay_tail.append(x)
        for item in self.raw_outputs:
            key=item.get("call_id")
            if not isinstance(key,str) or not key:
                raise Problem("invalid_tool_call_id")
            parsed=tool_result(item.get("output"))
            if key in self.outputs:
                if self.output_types[key]!=item["type"]:
                    raise Problem("invalid_tool_call_id")
                self.outputs[key]["contentItems"].extend(parsed["contentItems"])
            else:
                self.outputs[key]=parsed
                self.output_types[key]=item["type"]
        for i,item in enumerate(items[:tail]):
            t=item.get("type","message")
            role=item.get("role")
            if t=="message" and role in ("system","developer") and not self.history and not (self.prev and scan==0):
                self.developer.append(text_content(item.get("content")))
                continue
            if not self.outputs and i==tail-1:
                if t=="message" and role=="user":
                    self.input=user_input(item.get("content"))
                    continue
                if t=="agent_message" or (self.history and ((t=="message" and role=="assistant") or t in ("reasoning","web_search_call","image_generation_call","compaction","compaction_summary"))):
                    self.input=[]
                else:
                    raise Problem("last_item_must_be_user_or_tool_output")
            if t=="agent_message":
                self.history.append(agent_message(item))
            elif t=="message" and role in ("assistant","user","developer","system"):
                message=dict(type="message",role=role,content=_norm_msg(role,item.get("content")))
                if role=="assistant" and item.get("phase") in ("commentary","partial_answer","final_answer"):
                    message["phase"]=item["phase"]
                self.history.append(message)
            elif t in ("function_call","function_call_output","custom_tool_call","custom_tool_call_output","web_search_call","image_generation_call"):
                if t in ("function_call","custom_tool_call") and (
                    not isinstance(item.get("name"),str) or not item["name"] or
                    (item.get("namespace") is not None and not isinstance(item["namespace"],str))
                ):
                    raise Problem("invalid_tool_history")
                if t=="image_generation_call" and (
                    (item.get("status") is not None and not isinstance(item.get("status"),str)) or
                    (item.get("result") is not None and not isinstance(item.get("result"),str))
                ):
                    raise Problem("invalid_tool_history")
                self.history.append(item)
            elif t in ("reasoning","compaction","compaction_summary") and item.get("encrypted_content"):
                self.history.append(item)
            elif t=="reasoning":
                continue
            else:
                raise Problem("unsupported_history_item")
        if self.input is None and not self.outputs:
            raise Problem("empty_native_turn")
        if (self.prev and self.history and not self.outputs and
                all(x.get("type")=="agent_message" or note(x) for x in self.history)):
            self.trailing_developer=self.history+self.trailing_developer
            self.history=[]
        orig_has_tools=any(tool_batches)
        filtered_batches=[]
        ws_mode=None
        ig_hosted=False
        for batch in tool_batches:
            fb=[]
            for t_item in batch:
                if isinstance(t_item,dict) and t_item.get("type") in ("web_search","web_search_preview"):
                    if t_item.get("filters") not in (None,{}) and body.get("tool_choice")!="none":
                        # This adapter can set the search mode only. Never drop a caller's scope.
                        raise Problem("unsupported_web_search_filter")
                    ws_mode="cached" if t_item.get("external_web_access") is False else "live"
                elif isinstance(t_item,dict) and t_item.get("type")=="image_generation":
                    ig_hosted=True
                else:
                    fb.append(t_item)
            filtered_batches.append(fb)
        choice=body.get("tool_choice")
        # 0.179.0 isolates hosted tools too. Default Codex requests include
        # optional search. Keep their client functions, but never accept a
        # requirement for a hosted action that cannot be executed.
        if (isinstance(choice,dict) and choice.get("type") in ("web_search","web_search_preview")) or (
                ws_mode and choice=="required" and not any(filtered_batches)):
            raise Problem("hosted_web_search_unavailable_in_isolated_mode")
        if (isinstance(choice,dict) and choice.get("type")=="image_generation") or (
                ig_hosted and choice=="required" and not any(filtered_batches)):
            raise Problem("hosted_image_generation_unavailable_in_isolated_mode")
        self.optional_search=bool(ws_mode and choice!="none")
        if self.optional_search:
            self.config["web_search"]=ws_mode
        self.specs,self.aliases,self.required=tool_defs(filtered_batches,choice)
        self.custom_rules={}
        for spec in self.specs:
            wire=spec["name"]
            if self.aliases[wire][0]=="custom":
                field=spec["inputSchema"]["properties"]["input"]
                self.custom_rules[wire]=(field.get("enum"),field.get("minLength",0))
        self.provided_tools=orig_has_tools or body.get("tool_choice")=="none"
        self.signature=hashlib.sha256(encode([self.specs,self.aliases,self.config.get("web_search")])).digest()
        self.instruction_key=hashlib.sha256(encode(self.instructions)).digest()
        self.developer_key=hashlib.sha256(encode(self.developer)).digest()
        self.turn={}
        reason=body.get("reasoning") or {}
        if not isinstance(reason,dict):
            raise Problem("invalid_reasoning")
        for k in ("effort","summary"):
            if reason.get(k) is not None:
                if not isinstance(reason[k],str) or len(reason[k])>40:
                    raise Problem("invalid_reasoning")
                self.turn[k]=reason[k]
        text=body.get("text") or {}
        fmt=text.get("format",{})
        if fmt.get("type")=="json_schema" and isinstance(fmt.get("schema"),dict):
            self.turn["outputSchema"]=fmt["schema"]
        elif fmt.get("type") not in (None,"text"):
            raise Problem("unsupported_text_format")
        if text.get("verbosity"):
            self.config["model_verbosity"]=text["verbosity"]
        if body.get("service_tier") not in (None,"auto","default"):
            self.turn["serviceTier"]=body["service_tier"]
        self.turn_keys={k:hashlib.sha256(encode(v)).digest() for k,v in self.turn.items()}

    def release_payload(self):
        # App Server owns the conversation. Retain only validation and routing data.
        self.instructions=self.input=None
        self.developer,self.trailing_developer,self.raw_outputs,self.history,self.specs,self.replay_tail=[],[],[],[],[],[]
        self.outputs,self.output_types,self.turn,self.config={},{},{},{}

    def can_rehydrate_tool_outputs(self):
        if self.prev or not self.raw_outputs or not self.history:
            return False
        pairs={"function_call":"function_call_output","custom_tool_call":"custom_tool_call_output"}
        seen=set()
        outstanding={}
        answered={}
        for it in self.history:
            kind=it.get("type")
            if kind not in pairs and kind not in pairs.values():
                continue
            key=it.get("call_id")
            if not isinstance(key,str) or not key:
                return False
            if kind in pairs:
                if key in seen:
                    return False
                seen.add(key)
                outstanding[key]=pairs[kind]
            elif outstanding.get(key)==kind:
                outstanding.pop(key)
                answered[key]=kind
            elif answered.get(key)!=kind:
                return False
        # Only an exact, typed set of still outstanding results can close this turn.
        return outstanding==self.output_types

    def rehydrate_as_history(self):
        self.history.extend(self.replay_tail)
        self.replay_tail=[]
        self.trailing_developer=[]
        self.raw_outputs=[]
        self.outputs={}
        self.output_types={}
        self.input=[]

    def native_history(self):
        # Keep the same dynamic name in cold replay and tool declarations.
        # Never modify caller history or infer a tool that was not declared.
        names={(kind,name,namespace):wire for wire,(kind,name,namespace) in self.aliases.items()}
        result=[]
        for item in self.history:
            if item.get("type") in ("function_call","custom_tool_call"):
                kind="function" if item["type"]=="function_call" else "custom"
                expected_prefix="fc_" if kind=="function" else "ctc_"
                name=item.get("name")
                namespace=item.get("namespace")
                wire=names.get((kind,name,namespace))
                if not wire and namespace=="functions":
                    wire=names.get((kind,name,None))
                bad_id="id" in item and not (isinstance(item["id"],str) and item["id"].startswith(expected_prefix))
                if (wire and wire!=name) or bad_id:
                    item=dict(item)
                    if wire and wire!=name:
                        item["name"]=wire
                        item.pop("namespace",None)
                    if bad_id:
                        item.pop("id",None)
            result.append(item)
        return result

    def start(self):
        developer=list(self.developer)
        if self.required:
            developer.append("Use one of the supplied client functions before returning an answer.")
        return dict(model=self.model,ephemeral=True,isolatedDynamicTools=True,environments=[],
                    experimentalRawEvents=True,
                    approvalPolicy="never",sandbox="read-only",baseInstructions=self.instructions,
                    developerInstructions="\n".join(developer),dynamicTools=self.specs,config=self.config)

    def call(self,params):
        func=params.get("tool")
        if func not in self.aliases:
            raise Problem("unadvertised_tool",502)
        kind,name,namespace=self.aliases[func]
        args=params.get("arguments")
        obj={"id":uid("fc_" if kind=="function" else "ctc_"),"type":"function_call" if kind=="function" else "custom_tool_call","name":name,"call_id":uid("call_"),"status":"completed"}
        if namespace:
            obj["namespace"]=namespace
        if kind=="function":
            if not isinstance(args,dict):
                raise Problem("invalid_tool_args",502,detail=f"invalid_tool_args:{type(args).__name__}")
            obj["arguments"]=encode(args).decode()
        else:
            obj["input"]=custom_input(args)
            allowed,minimum=self.custom_rules[func]
            if len(obj["input"])<minimum or (allowed is not None and obj["input"] not in allowed):
                raise Problem("invalid_custom_input_format",502)
        return obj

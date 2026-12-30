"""Per-slot native App Server. No alternate upstream transport is available here."""
import asyncio
import contextlib
import hashlib
import math
import re
import time
from collections import Counter,OrderedDict,deque

from native_protocol import Problem,Plan,classify_error
from native_responses import Reply,usage_of
from native_rpc import NativeRPC,APP_SERVER_VERSION,OFFICIAL
import base64
import json

IDLE_THREAD_TTL_SEC = 900
PENDING_TOOL_TTL_SEC = 1800
MAX_SAVED_THREADS = 16
MAX_PENDING_TOOL_TURNS = 14
MAX_CUSTOM_CORRECTIONS_PER_TURN = 4
MAX_COMPLETED_RESULTS = 4096
MAX_QUEUED_ACTIVE = 6
SLOT_QUEUE_WAIT_SECONDS = 30.0
CONSECUTIVE_TURN_FAIL_THRESHOLD = 3
CONSECUTIVE_TURN_FAIL_COOLDOWN_SEC = 60
# Cap local in-memory rate-limit backoff so gateway revalidation or manual
# cooldown clear can immediately resume a slot if OpenAI resets quota early.
# The full Retry-After is still returned to the gateway for long scheduling cooldowns.
MAX_LOCAL_RATE_LIMIT_COOLDOWN_SEC = 180
# Heartbeats are only transport liveness. Progress comes from this turn's model events.
STREAM_IDLE_SECONDS = 900
TURN_LIMIT_SECONDS = 3300
ACCOUNT_OP_LIMIT_SECONDS = 270
KEEPALIVE_SECONDS = 15
# An accepted turn can still fail immediately with a typed 429. Keep the
# response status open briefly, without delaying any generated content.
INITIAL_ACK_SECONDS = 6
PROGRESS_METHODS = frozenset(("item/started","item/reasoning/summaryPartAdded",
    "item/reasoning/summaryTextDelta","item/reasoning/textDelta","rawResponseItem/completed",
    "item/agentMessage/delta","item/completed","item/tool/call","rawResponse/completed"))
CORRECTION = ("Tool was not executed. Return the entire raw tool input as a single non-ambiguous "
              'JSON string field named "input" matching the declared grammar. No other fields.')


def model_key(name):
    return name.lower().removeprefix("openai/").removesuffix("-fast") if isinstance(name,str) else ""


class Thread:
    def __init__(self,server,thread,plan,epoch):
        self.id=thread
        self.epoch=epoch
        self.plan=plan
        self.queue=server.channel(thread)
        self.turn=None
        self.prev=None
        self.pending={}
        self.expected_types={}
        self.pending_names={}
        self.held=deque()
        self.timer=None
        self.seen=False
        self.tokens={}
        self.reported={}
        self.model=plan.model
        self.initial_model=plan.model
        self.reroute=None
        self.inherited_route=False
        self.upstream_response_id=None
        self.observed_top_p=None
        self.response_model=None
        self.probe=plan.probe
        self.raw_seen=set()
        self.raw_total={}
        self.was_tool_continuation=False
        self.corrections=0
        self.correction_pending=False
        self.saved_at=None

    def record_raw_response_usage(self,rid,raw_u):
        if not isinstance(raw_u,dict):
            return
        clean_u={k:v for k,v in raw_u.items() if isinstance(v,int) and v>=0}
        if not clean_u:
            return
        if isinstance(rid,str) and rid:
            if rid in self.raw_seen:
                return
            self.raw_seen.add(rid)
        for k,v in clean_u.items():
            self.raw_total[k]=self.raw_total.get(k,0)+v

    def usage(self):
        raw_total=self.raw_total
        keys=set(raw_total)|set(self.tokens)
        if not keys:
            return None
        effective={k:max(raw_total.get(k,0),self.tokens.get(k,0)) for k in keys}
        delta={k:max(0,effective[k]-self.reported.get(k,0)) for k in keys}
        if not any(delta.values()):
            return None
        for k,v in effective.items():
            self.reported[k]=max(self.reported.get(k,0),v)
        return usage_of(delta)


class SlotPool:
    def __init__(self,vm_id,credentials=None,command=None,op_command=None,op_base_url=None):
        self.vm_id=vm_id
        self.rpc=NativeRPC(vm_id,credentials,command)
        if op_command is not None:
            self.op_command=list(op_command)
        elif "docker" in self.rpc.command[:3] and "exec" in self.rpc.command[:4] and "-w" in self.rpc.command:
            w_idx=self.rpc.command.index("-w")
            self.op_command=[*self.rpc.command[:w_idx+3],"/usr/bin/python3","-I","-B",OFFICIAL+"/start.py","--account-op"]
        else:
            self.op_command=["docker","exec","-i","--user","65534:65534","-w","/tmp",
                             "kin-"+vm_id,"/usr/bin/python3","-I","-B",OFFICIAL+"/start.py","--account-op"]
        self.op_base_url=op_base_url
        self.active={}
        self.active_ops={}
        self.max_active_ops=2
        self.sessions=set()
        self.history_claims=set()
        self.inflight_results=set()
        self.completed_results=OrderedDict()
        self.saved={}
        self.calls={}
        self.counters=Counter()
        self.max_active=2
        self.max_queued=MAX_QUEUED_ACTIVE
        self.queue_wait_seconds=SLOT_QUEUE_WAIT_SECONDS
        self.wait_queue=deque()
        self.waiters={}
        self.closed=False
        self.last_error=None
        self.last_first_event_ms=None
        self.last_duration_ms=None
        self.blocked_until=0
        self.block_reason=None
        self.consecutive_turn_failures=0
        self.background=set()
        self.observed_epoch=None
        self.observed_generation=None
        self.observed_grant=None
        self.observation=None
        self.last_reroute=None
        self.model_samples=deque(maxlen=20)
        self.sample_keys=deque(maxlen=128)

    def observe_model(self,ctx,completed=True):
        # Keep only bounded identifiers. A matching name cannot verify model quality.
        if ctx.epoch!=self.rpc.epoch or ctx.probe:
            return
        generation=getattr(self.rpc,"generation",None)
        if getattr(ctx,"review_generation",None)!=generation:
            return
        grant=getattr(ctx,"review_grant",None)
        if (self.observed_epoch!=ctx.epoch or self.observed_generation!=generation
                or self.observed_grant!=grant):
            self.observed_generation=generation
            self.observed_grant=grant
            self.last_reroute=None
            self.observed_epoch=ctx.epoch
            self.model_samples.clear()
            self.sample_keys.clear()
        # App Server can repeat a completion during tool replay. Do not let
        # one response refresh either the count or the age of an observation.
        if completed and ctx.upstream_response_id:
            key=hashlib.sha256(ctx.upstream_response_id.encode()).digest()
            if key in self.sample_keys:
                return
            self.sample_keys.append(key)
        def safe(v):
            return v if isinstance(v,str) and re.fullmatch(r"[A-Za-z0-9._/-]{1,120}",v) else None
        self.observation=dict(at_ms=int(time.time()*1000),requested=safe(ctx.plan.model),
                              reported=safe(ctx.model),response_model=safe(ctx.response_model),
                              rerouted=ctx.reroute is not None,
                              inherited_route=ctx.inherited_route and ctx.reroute is None)
        if ctx.observed_top_p is not None:
            self.observation["observed_top_p"]=ctx.observed_top_p
        if ctx.reroute is not None:
            self.observation.update(from_model=safe(ctx.reroute[0]),to_model=safe(ctx.reroute[1]))
            if not completed:
                self.last_reroute=self.observation.copy()
        # Count only distinct model responses. A serialized parallel callback is
        # not another upstream sample. Never store identifiers in the public view.
        if completed and ctx.upstream_response_id:
            self.model_samples.append(self.observation.copy())

    def sample_window(self,requested_model=None):
        if not self.observation or self.observed_generation!=getattr(self.rpc,"generation",None):
            return []
        now=int(time.time()*1000)
        requested=model_key(requested_model or self.observation["requested"])
        recent=[]
        for s in self.model_samples:
            if not requested or not now-30*60*1000<=s["at_ms"]<=now or model_key(s["requested"])!=requested:
                continue
            actual=model_key(s.get("response_model"))
            reported=model_key(s.get("reported"))
            recent.append(dict(at_ms=s["at_ms"],rerouted=s["rerouted"],observed_top_p=s.get("observed_top_p"),
                               changed_target=bool(s["rerouted"] and model_key(s.get("to_model")) not in ("",requested)),
                               inherited_route=s.get("inherited_route",False),
                               matched_response=actual==requested,
                different_model=any(name and name!=requested for name in (actual,reported))))
        return recent

    def task(self,coro):
        t=asyncio.create_task(coro)
        self.background.add(t)
        t.add_done_callback(self.background.discard)
        return t

    async def warm(self):
        # Only initialize the official binary. Do not log in, start a turn, or test an account.
        for delay in (0,1,3,8):
            if self.closed:
                return
            try:
                await asyncio.sleep(delay)
                await self.rpc.ensure()
                self.last_error=None
                return
            except (OSError,Problem,TimeoutError):
                self.last_error="app_server_unavailable"

    def cooldown(self):
        return max(0,math.ceil(self.blocked_until-time.monotonic()))

    def panel_view(self,account_key,include_route,review_model=None,grant=None):
        # A prewarmed process has no account until the first authenticated call.
        # It can report readiness only. A stale process must never report data for
        # another account, even before the next request notices a replacement.
        if self.closed or not self.rpc.ready:
            return None
        if not self.rpc.account and not self.rpc.authenticated:
            if review_model is not None:
                return dict(binding="cold",active=len(self.active)+len(self.active_ops),review_samples=[])
            return dict(binding="cold")
        if not self.rpc.account_matches(account_key):
            return None
        view=dict(binding="matched",quota_windows=self.rpc.quota_view())
        # Report counts and the earliest expiry, never RPC, tool or session IDs.
        now=time.monotonic()
        pending=[x for x in self.saved.values() if x.epoch==self.rpc.epoch and x.pending
                 and x.saved_at is not None and now-PENDING_TOOL_TTL_SEC<x.saved_at<=now]
        if pending:
            ttl=min(x.saved_at for x in pending)+PENDING_TOOL_TTL_SEC-now
            view.update(pending_tools=sum(len(x.pending) for x in pending),
                        tool_expires_in_sec=math.ceil(ttl))
        cooldown=self.cooldown()
        if cooldown and self.block_reason in ('native_rate_limited','server_is_overloaded'):
            view.update(cooldown_seconds=cooldown,cooldown_reason=self.block_reason)
        current=(self.observed_epoch==self.rpc.epoch and self.observed_generation==getattr(self.rpc,"generation",None)
                 and (grant is None or grant==self.observed_grant))
        if review_model is not None:
            view.update(active=len(self.active)+len(self.active_ops),review_samples=self.sample_window(review_model) if current and include_route and grant else [])
        if include_route and current:
            view.update(model_observation=self.observation,recent_model_samples=self.sample_window(),
                        last_model_reroute=self.last_reroute)
        return view

    def health(self):
        current=(self.observed_epoch==self.rpc.epoch and self.rpc.ready
                 and self.observed_generation==getattr(self.rpc,"generation",None))
        return dict(ready=self.rpc.ready and not self.closed,app_server_ready=self.rpc.ready,
                    model_observation=self.observation if current else None,
                    recent_model_samples=self.sample_window() if current else [],
                    last_model_reroute=self.last_reroute if current else None,
                    app_server_version=APP_SERVER_VERSION,app_server_restarts=self.rpc.restart_count,
                    event_overflows=getattr(self.rpc,"queue_overflows",0),
                    queue_peak_events=getattr(self.rpc,"queue_peak_events",0),
                    queue_peak_bytes=getattr(self.rpc,"queue_peak_bytes",0),
                    queue_coalesced_deltas=getattr(self.rpc,"queue_coalesced_deltas",0),
                    queue_max_lag_ms=getattr(self.rpc,"queue_max_lag_ms",0),
                    trace_lines_skipped=getattr(self.rpc,"trace_lines_skipped",0),
                    trace_reader_errors=getattr(self.rpc,"trace_reader_errors",0),
                    queue_overflow_reasons=dict(getattr(self.rpc,"queue_overflow_reasons",{})),
                    hosted_web_search_available=False,
                    native_login=self.rpc.authenticated,active=len(self.active)+len(self.active_ops),queued=len(self.wait_queue),max_active=self.max_active,
                    idle_connections=len(self.saved),pending_tools=len(self.calls),
                    oldest_pending_sec=max((int(time.monotonic()-x.saved_at) for x in self.saved.values()
                                            if x.pending and x.saved_at is not None),default=0),
                    idle_timeout_sec=STREAM_IDLE_SECONDS,turn_limit_sec=TURN_LIMIT_SECONDS,
                    cooldown_seconds=self.cooldown(),cooldown_reason=self.block_reason if self.cooldown() else None,
                    first_event_ms=self.last_first_event_ms,duration_ms=self.last_duration_ms,
                    transport_counts=dict(self.counters),last_error=self.last_error or self.rpc.last_fault,
                    transport_policy="official-app-server-only")

    def cancel(self,request_id):
        task=self.active.get(request_id) or self.waiters.get(request_id) or self.active_ops.get(request_id)
        if not task or task.done():
            return False
        task.cancel()
        return True

    def _wake_next_waiter(self):
        while not self.closed and len(self.active)<self.max_active and self.wait_queue:
            next_id,fut=self.wait_queue.popleft()
            if fut.done() or next_id not in self.waiters:
                continue
            self.active[next_id]=self.waiters.pop(next_id)
            fut.set_result(True)

    def unbind(self,ctx):
        if ctx.timer:
            ctx.timer.cancel()
            ctx.timer=None
        if self.saved.get(ctx.prev) is ctx:
            del self.saved[ctx.prev]
        for key in ctx.pending:
            if self.calls.get(key) is ctx:
                del self.calls[key]

    async def discard(self,ctx):
        self.unbind(ctx)
        if ctx.epoch!=self.rpc.epoch or not self.rpc.ready:
            return
        self.rpc.channels.pop(ctx.id,None)
        if ctx.turn:
            with contextlib.suppress(Problem,OSError):
                await self.rpc.request("turn/interrupt",{"threadId":ctx.id,"turnId":ctx.turn},timeout=3)
        with contextlib.suppress(Problem,OSError):
            await self.rpc.request("thread/unsubscribe",{"threadId":ctx.id},timeout=3)

    def save(self,ctx,resp):
        def expire():
            if self.saved.get(resp) is ctx:
                self.counters["pending_expired" if ctx.pending else "idle_expired"]+=1
                self.unbind(ctx)
                self.task(self.discard(ctx))
        ctx.plan.release_payload()
        ctx.prev=resp
        ctx.saved_at=time.monotonic()
        self.saved[resp]=ctx
        for key in ctx.pending:
            self.calls[key]=ctx
        ctx.timer=asyncio.get_running_loop().call_later(PENDING_TOOL_TTL_SEC if ctx.pending else IDLE_THREAD_TTL_SEC,expire)
        while len(self.saved)>MAX_SAVED_THREADS:
            stale=next((v for v in self.saved.values() if not v.pending),next(iter(self.saved.values())))
            self.counters["pending_evicted" if stale.pending else "idle_evicted"]+=1
            self.unbind(stale)
            self.task(self.discard(stale))

    @staticmethod
    def callback_keys(owner,ids):
        # Only our high-entropy public IDs. Do not retain a user's reusable
        # tool names, output, history, raw session ID or account identity.
        if not owner or not ids:
            return ()
        scope=hashlib.sha256(owner.encode()).digest()
        return tuple(hashlib.sha256(scope+key.encode('ascii')).digest() for key in ids
                     if re.fullmatch(r'call_[0-9a-f]{32}',key))

    def remember_results(self,keys):
        now=time.monotonic()
        for key in keys:
            self.completed_results[key]=now+PENDING_TOOL_TTL_SEC
            self.completed_results.move_to_end(key)
        while self.completed_results and (len(self.completed_results)>MAX_COMPLETED_RESULTS or
                next(iter(self.completed_results.values()))<=now):
            self.completed_results.popitem(last=False)

    def validate(self,plan,epoch):
        if not plan.prev and not plan.outputs:
            return None
        ctx=self.saved.get(plan.prev) if plan.prev else self.calls.get(next(iter(plan.outputs)))
        if not ctx or ctx.epoch!=epoch:
            if not plan.prev and not any(k in self.calls for k in plan.outputs) and plan.can_rehydrate_tool_outputs():
                plan.rehydrate_as_history()
                self.counters["history_recovered"]+=1
                return None
            raise Problem("native_continuation_expired_or_wrong_slot",409)
        if ctx.plan.owner!=plan.owner or ctx.plan.model!=plan.model:
            raise Problem("native_continuation_owner_mismatch",409)
        if ctx in self.history_claims:
            raise Problem("session_busy",409)
        if plan.provided_tools and ctx.plan.signature!=plan.signature:
            raise Problem("native_tools_changed_start_new_thread",409)
        # A required choice becomes part of thread/start's developer instructions.
        # It cannot be changed in place. Tool results are still part of the old turn.
        if not ctx.pending and ctx.plan.required!=plan.required:
            raise Problem("native_tool_choice_changed_start_new_thread",409)
        if plan.instructions and ctx.plan.instruction_key!=plan.instruction_key:
            raise Problem("native_instructions_changed_start_new_thread",409)
        if plan.developer and ctx.plan.developer_key!=plan.developer_key:
            raise Problem("native_instructions_changed_start_new_thread",409)
        if set(plan.outputs)!=set(ctx.pending):
            raise Problem("missing_or_unknown_tool_call_id",409)
        if not plan.outputs and plan.history:
            raise Problem("native_continuation_requires_incremental_input",400)
        if any(ctx.expected_types.get(k)!=v for k,v in plan.output_types.items()):
            raise Problem("native_tool_output_type_mismatch",409)
        if ctx.pending and any(k in ctx.plan.turn_keys and ctx.plan.turn_keys[k]!=v for k,v in plan.turn_keys.items()):
            raise Problem("native_tool_turn_settings_changed",409)
        if plan.outputs and not all(self.calls.get(key) is ctx for key in plan.outputs):
            raise Problem("native_continuation_owner_mismatch",409)
        self.counters["continuations"]+=1
        return ctx

    def answered_in_history(self,plan,epoch):
        # The Windows client's local compactor submits a full history followed
        # by a new user instruction. Its tool result is not the last input. Do
        # not drive the old turn as well: that would issue a second model call.
        if (not self.calls or not plan.history or not plan.input or plan.outputs
                or plan.prev or not plan.owner or plan.probe):
            return []
        matched={}
        for item in plan.history:
            key=item.get('call_id')
            if not isinstance(key,str):
                continue
            prior=self.calls.get(key)
            if not prior or prior.epoch!=epoch or prior.probe:
                continue
            if (prior.plan.owner!=plan.owner or prior.plan.sid!=plan.sid or prior.plan.model!=plan.model):
                continue
            kind=item.get('type')
            stage=matched.get(key)
            if stage is None and kind in ('function_call','custom_tool_call'):
                actual=(kind,item.get('name'),item.get('namespace') or 'functions')
                matched[key]=1 if actual==prior.pending_names.get(key) else -1
            elif stage in (1,2) and kind==prior.expected_types.get(key) and item.get('output') is not None and (stage==1 or kind=='custom_tool_call_output'):
                matched[key]=2
            else:
                matched[key]=-1
        complete={self.calls[key] for key,stage in matched.items() if stage==2}
        return [(ctx,ctx.prev) for ctx in complete if ctx.pending and
                all(matched.get(k)==2 and self.calls.get(k) is ctx for k in ctx.pending)]

    def retire_answered(self,answered):
        # Recheck identity after every await in the new request. Expiry, another
        # continuation, or a restarted process must win over this cleanup.
        for ctx,prev in answered:
            if (ctx.epoch!=self.rpc.epoch or not self.rpc.ready or self.saved.get(prev) is not ctx
                    or ctx.prev!=prev or not ctx.pending or any(self.calls.get(k) is not ctx for k in ctx.pending)):
                continue
            self.remember_results(self.callback_keys(ctx.plan.owner,ctx.pending))
            self.unbind(ctx)
            self.counters['tool_results_in_history']+=len(ctx.pending)
            self.task(self.discard(ctx))

    async def open_thread(self,plan,epoch,replacing=()):
        # Count the callbacks being replaced only once. Do not free them until
        # the new request succeeds, even if thread/start needs to be retried.
        if sum(bool(x.pending) for x in self.saved.values()
               if x.epoch==epoch and x not in replacing)>=MAX_PENDING_TOOL_TURNS:
            raise Problem("too_many_pending_tool_turns",503)
        result=await self.rpc.request("thread/start",plan.start(),timeout=30)
        thread=result.get("thread",{}).get("id")
        if not thread or result.get("isolatedDynamicTools") is not True or not result["thread"].get("ephemeral"):
            if thread:
                with contextlib.suppress(Problem):
                    await self.rpc.request("thread/unsubscribe",dict(threadId=thread),timeout=3)
            raise Problem("native_isolation_not_confirmed",503)
        try:
            if plan.history:
                await self.rpc.request("thread/inject_items",dict(threadId=thread,items=plan.native_history()))
        except BaseException:
            with contextlib.suppress(Problem):
                await self.rpc.request("thread/unsubscribe",dict(threadId=thread),timeout=3)
            raise
        ctx=Thread(self.rpc,thread,plan,epoch)
        ctx.model=ctx.initial_model=result.get("model") or plan.model
        return ctx

    async def start_turn(self,ctx,plan):
        ctx.probe=plan.probe or ctx.plan.probe
        ctx.review_generation=getattr(self.rpc,"generation",None)
        ctx.review_grant=plan.review_grant if (plan.quota_owner and self.rpc.account_matches(plan.quota_owner)) else None
        if plan.trailing_developer:
            await self.rpc.request("thread/inject_items",dict(threadId=ctx.id,items=plan.trailing_developer))
        ctx.was_tool_continuation=bool(plan.outputs)
        # Keep the effective model within a turn but count only notifications
        # that actually arrive during this response, not subsequent callbacks.
        ctx.inherited_route=bool(plan.outputs and (ctx.reroute or ctx.inherited_route))
        ctx.reroute=None
        if plan.outputs:
            for key,rpc_id in list(ctx.pending.items()):
                await self.rpc.reply(rpc_id,plan.outputs[key])
            ctx.pending.clear()
            ctx.expected_types.clear()
            ctx.pending_names.clear()
            # Only a completed client round trip earns a new correction opportunity.
            ctx.correction_pending=False
            self.counters["tool_results"]+=len(plan.outputs)
            return
        ctx.seen=False
        ctx.corrections=0
        ctx.correction_pending=False
        ctx.model=ctx.initial_model
        ctx.plan.turn_keys=plan.turn_keys
        values=dict(threadId=ctx.id,input=plan.input,model=plan.model,**plan.turn)
        result=await self.rpc.request("turn/start",values,timeout=24)
        ctx.turn=result.get("turn",{}).get("id")
        if not ctx.turn:
            raise Problem("native_turn_missing",502)

    async def run_turn(self,ctx,reply,started):
        first=True
        round_saw_output=False
        retrying_before_output=False
        # Public raw events delimit the model response. Dynamic callbacks can be
        # delivered in any order, with item/started notifications between them.
        announced=set()
        sealed=set()
        received=set()
        ctx.upstream_response_id=None
        ctx.observed_top_p=None
        ctx.response_model=None
        reply.model=ctx.model
        reply.accepted=True
        progress=time.monotonic()
        heartbeat=progress+min(INITIAL_ACK_SECONDS,KEEPALIVE_SECONDS)
        last_seq=reply.seq
        while True:
            now=time.monotonic()
            if reply.seq!=last_seq:
                heartbeat=now+KEEPALIVE_SECONDS
                last_seq=reply.seq
            remaining=progress+STREAM_IDLE_SECONDS-now
            if remaining<=0:
                raise Problem("native_turn_idle_timeout",504)
            if now>=heartbeat and not ctx.pending:
                if retrying_before_output and reply.response is None:
                    # Hold HTTP 200 uncommitted while upstream is actively retrying before
                    # producing any output, so an exhausted retry still fails over with 502.
                    heartbeat=time.monotonic()+KEEPALIVE_SECONDS
                else:
                    await reply.keepalive()
                    # Count this write now. Counting it again after queue.get() would
                    # postpone every second keepalive during a completely silent turn.
                    last_seq=reply.seq
                    heartbeat=time.monotonic()+KEEPALIVE_SECONDS
            if ctx.held:
                msg=ctx.held.popleft()
            elif ctx.pending:
                if sealed and received==sealed and ctx.queue.empty():
                    self.counters["complete_tool_batches"]+=1
                    break
                if not ctx.plan.parallel:
                    if ctx.upstream_response_id is not None:
                        break
                    try:
                        msg=await asyncio.wait_for(ctx.queue.get(),.03)
                    except TimeoutError:
                        break
                    if not isinstance(msg,Problem) and msg.get("method") not in (
                        "rawResponse/completed","thread/tokenUsage/updated","model/rerouted"):
                        ctx.held.appendleft(msg)
                        break
                else:
                    try:
                        msg=await asyncio.wait_for(ctx.queue.get(),.1)
                    except TimeoutError:
                        break
            else:
                try:
                    msg=await asyncio.wait_for(ctx.queue.get(),min(remaining, max(.001,heartbeat-time.monotonic())))
                except TimeoutError:
                    continue
            if isinstance(msg,Problem):
                raise msg
            method=msg.get("method")
            event=msg.get("params") or {}
            if event.get("threadId")!=ctx.id:
                raise Problem("native_thread_mismatch",502)
            if event.get("turnId") and event["turnId"]!=ctx.turn:
                continue
            if method in PROGRESS_METHODS:
                progress=time.monotonic()
                retrying_before_output=False
            if method=="error":
                if event.get("willRetry"):
                    self.counters["official_retry_notifications"]+=1
                    if not round_saw_output and reply.response is None:
                        retrying_before_output=True
                    continue
                raise classify_error(event.get("error"))
            if method=="thread/closed":
                raise Problem("native_thread_closed",502)
            if method=="model/rerouted":
                if isinstance(event.get("toModel"),str) and re.fullmatch(r"[A-Za-z0-9._/-]{1,120}",event["toModel"]):
                    ctx.reroute=(event.get("fromModel") or ctx.model,event["toModel"])
                    ctx.inherited_route=False
                    reply.model=ctx.model=event["toModel"]
                    self.counters["model_rerouted"]+=1
                    self.observe_model(ctx,completed=False)
                continue
            if method=="thread/tokenUsage/updated":
                total=(event.get("tokenUsage") or {}).get("total")
                if isinstance(total,dict):
                    ctx.tokens={k:v for k,v in total.items() if isinstance(v,int) and v>=0}
                continue
            if method=="rawResponse/completed":
                rid=event.get("responseId")
                ctx.record_raw_response_usage(rid,event.get("usage"))
                if announced:
                    sealed,announced=announced,set()
                    received.intersection_update(sealed)
                if isinstance(rid,str) and rid:
                    if round_saw_output or not ctx.was_tool_continuation:
                        ctx.upstream_response_id=rid
                    elif hasattr(self.rpc,"pop_observed_top_p"):
                        # Late completion from the prior tool round: drop its stale top_p
                        # so it cannot bleed into the new continuation round.
                        self.rpc.pop_observed_top_p(rid,epoch=ctx.epoch)
                continue
            if method in ("item/started","item/completed") and (event.get("item") or {}).get("type")=="dynamicToolCall":
                continue
            if method=="serverRequest/resolved":
                continue
            # Official callbacks may arrive while the model is still announcing the
            # remaining tools. A raw declaration has no side effects of its own.
            declaration=(method=="rawResponseItem/completed" and
                         (event.get("item") or {}).get("type") in ("function_call","custom_tool_call"))
            if ctx.pending and method!="item/tool/call" and not declaration:
                ctx.held.appendleft(msg)
                break
            if method in PROGRESS_METHODS:
                round_saw_output=True
            if first and method in ("item/started","item/reasoning/summaryTextDelta","item/tool/call","item/agentMessage/delta","turn/completed"):
                self.last_first_event_ms=round((time.monotonic()-started)*1000)
                first=False
            # Reply.event opens the stream when a validated item is emitted.
            # Empty status notifications and rejected tools must not force 200.
            if method=="item/tool/call":
                if "id" not in msg or len(ctx.pending)>=128:
                    raise Problem("invalid_native_tool_call",502)
                cid=event.get("callId")
                if isinstance(cid,str) and cid:
                    if cid in received:
                        raise Problem("native_duplicate_tool_callback",502)
                    received.add(cid)
                try:
                    call=ctx.plan.call(event)
                except Problem as exc:
                    tool=event.get("tool")
                    if (exc.code not in ("missing_custom_input","invalid_custom_input_format","invalid_tool_args")
                            or tool not in ctx.plan.custom_rules):
                        raise
                    if ctx.correction_pending or ctx.corrections>=MAX_CUSTOM_CORRECTIONS_PER_TURN:
                        if ctx.pending:
                            # Finish delivery of other valid parallel calls before closing this turn.
                            ctx.held.appendleft(msg)
                            break
                        self.counters["custom_correction_failed"]+=1
                        raise
                    ctx.correction_pending=True
                    ctx.corrections+=1
                    self.counters["custom_corrections"]+=1
                    await self.rpc.reply(msg["id"],dict(success=False,contentItems=[dict(type="inputText",text=CORRECTION)]))
                    continue
                ctx.pending[call["call_id"]]=msg["id"]
                ctx.expected_types[call["call_id"]]=call["type"]+"_output"
                ctx.pending_names[call['call_id']]=(call['type'],call['name'],call.get('namespace') or 'functions')
                ctx.seen=True
                self.counters["tool_calls"]+=1
                await reply.tool(call)
            elif method=="item/started":
                item=event.get("item") or {}
                if item.get("type")=="reasoning":
                    await reply.start_reasoning(item.get("id"))
                elif item.get("type")=="webSearch":
                    await reply.start_web_search(item.get("id"))
            elif method=="item/reasoning/summaryPartAdded":
                await reply.reasoning_part_added(event.get("itemId"),event.get("summaryIndex",0))
            elif method=="item/reasoning/summaryTextDelta":
                await reply.reasoning_summary_delta(event.get("itemId"),event.get("summaryIndex",0),event.get("delta"))
            elif method=="item/reasoning/textDelta":
                await reply.reasoning_text_delta(event.get("itemId"),event.get("contentIndex",0),event.get("delta"))
            elif method=="rawResponseItem/completed":
                item=event.get("item") or {}
                if item.get("type") in ("function_call","custom_tool_call"):
                    cid=item.get("call_id")
                    if isinstance(cid,str) and cid:
                        announced.add(cid)
                elif item.get("type")=="reasoning":
                    await reply.finish_reasoning(item)
                elif item.get("type")=="web_search_call":
                    await reply.finish_web_search(item)
                elif item.get("type") in ("compaction","compaction_summary"):
                    await reply.compaction_item(item)
            elif method=="item/agentMessage/delta":
                await reply.delta(event.get("itemId"),event.get("delta"))
            elif method=="item/completed":
                item=event.get("item") or {}
                if item.get("type")=="agentMessage":
                    await reply.message(item)
                elif item.get("type") in ("commandExecution","fileChange","mcpToolCall","collabAgentToolCall"):
                    raise Problem("unexpected_local_action",502)
            elif method=="turn/completed":
                turn=event["turn"]
                if turn.get("id")!=ctx.turn:
                    continue
                ctx.turn=None
                if turn.get("status")=="interrupted":
                    raise Problem("native_turn_cancelled",409)
                if turn.get("status")!="completed" or turn.get("error"):
                    raise classify_error(turn.get("error"))
                if ctx.plan.required and not ctx.seen:
                    raise Problem("required_tool_not_called",422)
                break
        lag=getattr(ctx.queue,"max_lag_ms",0)
        if lag>getattr(self.rpc,"queue_max_lag_ms",0):
            self.rpc.queue_max_lag_ms=lag
        obs=None
        if hasattr(self.rpc,"take_observation"):
            obs=await self.rpc.take_observation(ctx.upstream_response_id,ctx.epoch)
        elif hasattr(self.rpc,"pop_observed_top_p"):
            obs=self.rpc.pop_observed_top_p(ctx.upstream_response_id,epoch=ctx.epoch)
        if obs is not None:
            ctx.observed_top_p=obs[0]
            ctx.response_model=obs[1]
            # Retain the original metric in the account's read-only panel. Do
            # not attach a different raw model's metric to the requested model.
            # Explicit App Server reroutes already change reply.model and are
            # checked separately by the gateway against the original request.
            if obs[1] and model_key(obs[1])==model_key(ctx.plan.model):
                reply.observed_top_p=obs[0]
        return await reply.complete(ctx.usage())

    async def dispatch(self,request,req_id,envelope):
        try:
            plan=Plan(envelope)
            del envelope
        except Problem as bad:
            self.counters["local_validation"]+=1
            if bad.code=="hosted_web_search_unavailable_in_isolated_mode":
                self.counters["hosted_search_required_rejected"]+=1
            return bad.response(validation=True)
        except (ValueError,TypeError,KeyError,AttributeError):
            self.counters["local_validation"]+=1
            return Problem("invalid_request").response(validation=True)
        if plan.optional_search:
            self.counters["hosted_search_optional_declarations"]+=1
        if self.closed:
            self.counters["slot_busy"]+=1
            return Problem("slot_busy",503).response()
        if req_id in self.active or req_id in self.waiters:
            return Problem("duplicate_request_id",409).response()
        if plan.sid and plan.sid in self.sessions:
            return Problem("session_busy",409).response()
        if self.cooldown():
            self.counters["blocked"]+=1
            code=self.block_reason
            return Problem(code,429 if code=="native_rate_limited" else 503,self.cooldown()).response()
        wait_fut=None
        if len(self.active)>=self.max_active or self.wait_queue:
            if len(self.wait_queue)>=self.max_queued:
                self.counters["slot_busy"]+=1
                return Problem("slot_busy",503).response()
        if plan.sid:
            self.sessions.add(plan.sid)
        started=time.monotonic()
        reply=Reply(request,plan)
        ctx=None
        claimed=set()
        reserved=()
        sent=False
        async def watch():
            while True:
                await asyncio.sleep(.35)
                if request.transport is None or request.transport.is_closing():
                    self.cancel(req_id)
                    return
        monitor=asyncio.create_task(watch())
        try:
            if len(self.active)>=self.max_active or self.wait_queue:
                loop=asyncio.get_running_loop()
                wait_fut=loop.create_future()
                self.waiters[req_id]=asyncio.current_task()
                self.wait_queue.append((req_id,wait_fut))
                self.counters["slot_queued"]+=1
                try:
                    await asyncio.wait_for(asyncio.shield(wait_fut),timeout=self.queue_wait_seconds)
                except TimeoutError:
                    self.waiters.pop(req_id,None)
                    if not wait_fut.done():
                        wait_fut.cancel()
                    try:
                        self.wait_queue.remove((req_id,wait_fut))
                    except ValueError:
                        pass
                    self.counters["slot_busy"]+=1
                    return Problem("slot_busy",503).response()
                if self.closed:
                    self.counters["slot_busy"]+=1
                    return Problem("slot_busy",503).response()
                if self.cooldown():
                    self.counters["blocked"]+=1
                    code=self.block_reason
                    return Problem(code,429 if code=="native_rate_limited" else 503,self.cooldown()).response()
            else:
                self.active[req_id]=asyncio.current_task()
            self.last_first_event_ms=None
            async with asyncio.timeout(TURN_LIMIT_SECONDS):
                epoch=await self.rpc.ensure(auth=True)
                for stale in list(self.saved.values()):
                    if stale.epoch!=epoch:
                        self.unbind(stale)
                # A reconnect may resend complete history without a previous ID.
                # Reserve only typed results after validation and before unbind. No
                # await is allowed between this check and the claim. A failed turn
                # must still be recoverable from an exact, self-contained history.
                keys=self.callback_keys(plan.owner,plan.outputs)
                if keys and not plan.prev:
                    self.remember_results(())
                    if self.inflight_results.intersection(keys):
                        raise Problem("session_busy",409)
                    if any(k in self.completed_results for k in keys):
                        self.counters['duplicate_history_results']+=1
                        if any(k in self.calls for k in plan.outputs) or not plan.can_rehydrate_tool_outputs():
                            raise Problem("native_continuation_expired_or_wrong_slot",409)
                ctx=self.validate(plan,epoch)
                reserved=keys
                self.inflight_results.update(reserved)
                answered=[] if ctx else self.answered_in_history(plan,epoch)
                if answered:
                    if any(prior in self.history_claims for prior,_ in answered):
                        raise Problem("session_busy",409)
                    claimed.update(prior for prior,_ in answered)
                    self.history_claims.update(claimed)
                if ctx:
                    self.unbind(ctx)
                    if ctx.pending:
                        plan.parallel=ctx.plan.parallel
                    else:
                        ctx.plan.parallel=plan.parallel
                else:
                    try:
                        ctx=await self.open_thread(plan,epoch,claimed)
                    except Problem as exc:
                        if exc.status not in (502,504):
                            raise
                        await asyncio.sleep(0.6)
                        epoch=await self.rpc.ensure(auth=True)
                        ctx=await self.open_thread(plan,epoch,claimed)
                self.counters["app-server"]+=1
                reply.watch_quota(self.rpc,ctx.epoch)
                sent=True
                await self.start_turn(ctx,plan)
                plan.release_payload()
                result=await self.run_turn(ctx,reply,started)
                if reserved:
                    self.remember_results(reserved)
                self.retire_answered(answered)
                if ctx.upstream_response_id or not ctx.was_tool_continuation:
                    self.observe_model(ctx)
                if (ctx.pending or plan.owner) and ctx.epoch==self.rpc.epoch and self.rpc.ready:
                    self.save(ctx,reply.id)
                    ctx=None
                self.last_error=None
                self.consecutive_turn_failures=0
                return result
        except asyncio.CancelledError:
            self.counters["cancelled"]+=1
            raise
        except (OSError,ValueError,TypeError,AttributeError,KeyError,TimeoutError,RuntimeError,Problem) as exc:
            if isinstance(exc,Problem):
                problem=exc
            elif isinstance(exc,TimeoutError):
                problem=Problem("native_turn_timeout",504)
            else:
                problem=Problem("native_transport_failed",502)
            if problem.code=="native_turn_failed":
                self.consecutive_turn_failures+=1
                if self.consecutive_turn_failures>=CONSECUTIVE_TURN_FAIL_THRESHOLD:
                    problem.retry=max(problem.retry,CONSECUTIVE_TURN_FAIL_COOLDOWN_SEC)
                    self.consecutive_turn_failures=0
            if problem.status==429 and problem.code=="native_rate_limited" and self.rpc.ready:
                if problem.retry<=60 and hasattr(self.rpc,"read_rate_limits"):
                    await self.rpc.read_rate_limits(timeout=4.0)
                if hasattr(self.rpc,"exhausted_reset_delay"):
                    reset_delay=self.rpc.exhausted_reset_delay()
                    if reset_delay>problem.retry:
                        problem.retry=reset_delay
            local_retry=min(problem.retry,MAX_LOCAL_RATE_LIMIT_COOLDOWN_SEC) if problem.code=="native_rate_limited" else problem.retry
            if local_retry and time.monotonic()+local_retry>self.blocked_until:
                self.blocked_until=time.monotonic()+local_retry
                self.block_reason=problem.code
                self.counters["cooldown"]+=1
            self.counters["failures"]+=1
            if problem.status==409:
                self.counters["continuation_conflicts"]+=1
            if problem.code in ("native_turn_timeout","native_turn_idle_timeout","app_server_timeout",
                                "native_upstream_idle_timeout",
                                "app_server_disconnected","missing_custom_input","native_turn_failed",
                                "native_continuation_expired_or_wrong_slot","native_continuation_owner_mismatch",
                                "native_tools_changed_start_new_thread","missing_or_unknown_tool_call_id",
                                "native_tool_output_type_mismatch","native_transport_failed","native_invalid_params",
                                "native_rate_limited","server_is_overloaded","invalid_custom_input_format",
                                "invalid_tool_args","native_duplicate_tool_callback","context_length_exceeded",
                                "native_stream_write_timeout"):
                self.counters[problem.code]+=1
            self.last_error=problem.detail or problem.code
            if not sent and problem.code=="native_continuation_requires_incremental_input":
                self.counters["local_validation"]+=1
                return problem.response(validation=True)
            return await reply.fail(problem,sent)
        finally:
            monitor.cancel()
            self.waiters.pop(req_id,None)
            if wait_fut is not None:
                if not wait_fut.done():
                    wait_fut.cancel()
                try:
                    self.wait_queue.remove((req_id,wait_fut))
                except ValueError:
                    pass
            self.inflight_results.difference_update(reserved)
            self.history_claims.difference_update(claimed)
            was_active=self.active.pop(req_id,None) is not None
            if plan.sid:
                self.sessions.discard(plan.sid)
            if was_active:
                self._wake_next_waiter()
            self.last_duration_ms=round((time.monotonic()-started)*1000)
            if ctx:
                await asyncio.shield(self.discard(ctx))

    async def shutdown(self):
        self.closed=True
        while self.wait_queue:
            _,fut=self.wait_queue.popleft()
            if not fut.done():
                fut.cancel()
        tasks=[*self.active.values(),*self.active_ops.values(),*self.waiters.values(),*self.background]
        for task in tasks:
            task.cancel()
        for ctx in list(self.saved.values()):
            self.unbind(ctx)
        if tasks:
            await asyncio.gather(*tasks,return_exceptions=True)
        await self.rpc.stop()

    async def dispatch_account_op(self,request,req_id,op,account_id,access_token,body,headers):
        from aiohttp import web
        if self.closed or len(self.active_ops)>=self.max_active_ops:
            self.counters["slot_busy"]+=1
            return Problem("slot_busy",503).response(sent=False)
        if req_id in self.active or req_id in self.waiters or req_id in self.active_ops:
            return Problem("duplicate_request_id",409).response(sent=False)
        if self.cooldown():
            self.counters["blocked"]+=1
            code=self.block_reason
            return Problem(code,429 if code=="native_rate_limited" else 503,self.cooldown()).response(sent=False)
        self.active_ops[req_id]=asyncio.current_task()
        proc=None
        async def watch():
            while True:
                await asyncio.sleep(.35)
                if request.transport is None or request.transport.is_closing():
                    self.cancel(req_id)
                    return
        monitor=asyncio.create_task(watch())
        try:
            spec=dict(op=op,account_id=account_id,access_token=access_token,body=body,headers=headers,
                      user_agent=getattr(self.rpc,"user_agent",None),timeout_sec=ACCOUNT_OP_LIMIT_SECONDS-15)
            if self.op_base_url:
                spec["base_url"]=self.op_base_url
            payload=json.dumps(spec,ensure_ascii=False,separators=(",",":")).encode("utf-8")
            del spec
            async with asyncio.timeout(ACCOUNT_OP_LIMIT_SECONDS):
                proc=await asyncio.create_subprocess_exec(
                    *self.op_command,stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,limit=8*1024*1024)
                proc.stdin.write(payload)
                del payload
                await proc.stdin.drain()
                proc.stdin.close()
                out_chunks=bytearray()
                while chunk:=await proc.stdout.read(65536):
                    if len(out_chunks)+len(chunk)>48*1024*1024:
                        raise Problem("native_output_limit",502)
                    out_chunks.extend(chunk)
                await proc.wait()
            if proc.returncode!=0 or not out_chunks:
                raise Problem("native_transport_failed",502)
            result=json.loads(out_chunks)
            status=int(result["status"])
            sent=bool(result.get("sent",True))
            raw_body=base64.b64decode(result.get("body_b64") or "")
            out_headers={"x-kin-upstream-sent":str(int(sent)),"cache-control":"no-store"}
            ct="application/json"
            for hk,hv in (result.get("headers") or {}).items():
                if not isinstance(hk,str) or not isinstance(hv,str) or not hk.isascii() or not hv.isascii() or not hv.isprintable():
                    continue
                low=hk.strip().lower()
                if low=="content-type":
                    ct=hv
                elif low=="retry-after" or low.startswith(("x-codex-","x-image-gen-","x-imagegen-","oai-imagegen-","x-ratelimit-")):
                    out_headers[hk]=hv
            self.counters["op_"+op]+=1
            return web.Response(status=status,body=raw_body,headers={**out_headers,"Content-Type":ct})
        except asyncio.CancelledError:
            self.counters["cancelled"]+=1
            raise
        except TimeoutError:
            self.counters["failures"]+=1
            return Problem("native_turn_timeout",504).response(sent=True)
        except Problem as exc:
            self.counters["failures"]+=1
            return exc.response(sent=True)
        except (OSError,ValueError,TypeError,KeyError):
            self.counters["failures"]+=1
            return Problem("native_transport_failed",502).response(sent=True)
        finally:
            monitor.cancel()
            self.active_ops.pop(req_id,None)
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(OSError):
                    await proc.wait()

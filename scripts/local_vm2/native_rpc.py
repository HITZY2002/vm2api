"""Private JSON-RPC connection to the official App Server of exactly one Docker slot."""
import asyncio
from collections import deque
import contextlib
import hashlib
import hmac
import json
import math
import time

from native_protocol import Problem, encode, classify_error

OFFICIAL = "/usr/local/bin/vm2-codex-0.179.0"
APP_SERVER_VERSION = "0.179.0"

COALESCE_METHODS = frozenset((
    "item/agentMessage/delta",
    "item/reasoning/summaryTextDelta",
    "item/reasoning/textDelta",
))
COALESCE_MAX_BYTES = 65536
MAX_TRACE_LINE_BYTES = 1024 * 1024
CONTROL_METHODS = frozenset((
    "item/tool/call",
    "turn/completed",
    "error",
    "thread/closed",
    "rawResponse/completed",
    "rawResponseItem/completed",
    "item/completed",
    "item/started",
    "item/reasoning/summaryPartAdded",
    "thread/tokenUsage/updated",
    "serverRequest/resolved",
    "model/rerouted",
))
IGNORED_ITEM_TYPES = frozenset(("dynamicToolCall", "userMessage"))
RAW_RESPONSE_ITEM_TYPES = frozenset((
    "function_call",
    "custom_tool_call",
    "reasoning",
    "web_search_call",
    "compaction",
    "compaction_summary",
))


def estimate_event_bytes(event):
    if isinstance(event, dict):
        try:
            return len(encode(event))
        except (TypeError, ValueError):
            return 256
    return 64


class ThreadChannel:
    """Bounded per-thread event buffer with delta coalescing and control-event headroom."""

    def __init__(
        self,
        maxsize=8192,
        max_bytes=16 * 1024 * 1024,
        control_reserve_events=1024,
        control_reserve_bytes=4 * 1024 * 1024,
    ):
        self.maxsize = maxsize
        self.max_bytes = max_bytes
        self.control_reserve_events = control_reserve_events
        self.control_reserve_bytes = control_reserve_bytes
        self._items = deque()
        self._waiters = deque()
        self.byte_size = 0
        self.peak_events = 0
        self.peak_bytes = 0
        self.coalesced_deltas = 0
        self.max_lag_ms = 0

    def qsize(self):
        return len(self._items)

    def empty(self):
        return not self._items

    def full(self):
        return len(self._items) >= self.maxsize or self.byte_size >= self.max_bytes

    def _wake_next(self):
        while self._waiters:
            fut = self._waiters.popleft()
            if not fut.done():
                fut.set_result(None)
                return

    def _pop_entry(self):
        item, ts, sz, chunks, _ = self._items.popleft()
        if chunks is not None:
            item = dict(item, params=dict(item["params"], delta="".join(chunks)))
        self.byte_size = max(0, self.byte_size - sz)
        lag_ms = round((time.monotonic() - ts) * 1000)
        if lag_ms > self.max_lag_ms:
            self.max_lag_ms = lag_ms
        return item

    def try_coalesce(self, event):
        if not self._items or not isinstance(event, dict):
            return False
        method = event.get("method")
        if method not in COALESCE_METHODS:
            return False
        entry = self._items[-1]
        tail_item, _, _, chunks, length = entry
        if not isinstance(tail_item, dict) or tail_item.get("method") != method:
            return False
        p_prev = tail_item.get("params")
        p_new = event.get("params")
        if not isinstance(p_prev, dict) or not isinstance(p_new, dict):
            return False
        if (
            p_prev.get("threadId") != p_new.get("threadId")
            or p_prev.get("turnId") != p_new.get("turnId")
            or p_prev.get("itemId") != p_new.get("itemId")
        ):
            return False
        if method == "item/reasoning/summaryTextDelta":
            if p_prev.get("summaryIndex", 0) != p_new.get("summaryIndex", 0):
                return False
        elif method == "item/reasoning/textDelta":
            if p_prev.get("contentIndex", 0) != p_new.get("contentIndex", 0):
                return False
        d_prev = p_prev.get("delta")
        d_new = p_new.get("delta")
        if not isinstance(d_prev, str) or not isinstance(d_new, str):
            return False
        prev_bytes = length if chunks is not None else len(d_prev.encode("utf-8", errors="replace"))
        add_bytes = len(d_new.encode("utf-8", errors="replace"))
        if prev_bytes + add_bytes > COALESCE_MAX_BYTES:
            return False
        if self.byte_size + add_bytes > self.max_bytes:
            return False
        # Materialize once on dequeue. Avoid repeatedly recoding the entire tail.
        if chunks is None:
            chunks = entry[3] = [d_prev]
        if d_new:
            chunks.append(d_new)
        entry[4] = prev_bytes + add_bytes
        entry[2] += add_bytes
        self.byte_size += add_bytes
        if self.byte_size > self.peak_bytes:
            self.peak_bytes = self.byte_size
        self.coalesced_deltas += 1
        return True

    def put_nowait(self, item, est_bytes=None):
        sz = estimate_event_bytes(item) if est_bytes is None else est_bytes
        self._items.append([item, time.monotonic(), sz, None, 0])
        self.byte_size += sz
        n = len(self._items)
        if n > self.peak_events:
            self.peak_events = n
        if self.byte_size > self.peak_bytes:
            self.peak_bytes = self.byte_size
        self._wake_next()

    def put_force(self, item):
        self.put_nowait(item, est_bytes=64)

    def get_nowait(self):
        if not self._items:
            raise asyncio.QueueEmpty()
        return self._pop_entry()

    async def get(self):
        while not self._items:
            fut = asyncio.get_running_loop().create_future()
            self._waiters.append(fut)
            try:
                await fut
            except BaseException:
                if fut in self._waiters:
                    self._waiters.remove(fut)
                if self._items and not fut.cancelled():
                    self._wake_next()
                raise
        return self._pop_entry()

    def clear(self):
        self._items.clear()
        self.byte_size = 0


class NativeRPC:
    def __init__(self, vm, credentials, command=None):
        self.command = command or ["docker","exec","-i","--user","65534:65534","-w","/tmp",
                                   "kin-"+vm,"/usr/bin/python3","-I","-B",OFFICIAL+"/start.py"]
        self.credentials = credentials
        self.process = None
        self.reader = None
        self.stderr_reader = None
        self.observed_responses = {}
        self.completed_traces = set()
        self.trace_waiters = {}
        self.trace_lines_skipped = 0
        self.trace_reader_errors = 0
        self.future = {}
        self.channels = {}
        self.next_id = 0
        self.ready = False
        self.authenticated = False
        self.account = None
        self.user_agent = None
        # Public numeric fields only, capped by the two standard durations.
        self.rate_windows = {}
        # The account notification has no thread id. Claim each fresh change
        # at most once on a live, authenticated request for this same process.
        # Only the two standard durations are retained, never the raw event.
        self.rate_serial = 0
        self.rate_changes = {}
        self._last_rate_limit_read = 0.0
        self.generation = None
        self.restart_count = 0
        self.started_at = 0
        self.start_lock = asyncio.Lock()
        self.write_lock = asyncio.Lock()
        self.closed = False
        self.epoch = 0
        self.last_fault = None
        self.queue_overflows = 0
        self.queue_overflow_reasons = {}
        self.queue_peak_events = 0
        self.queue_peak_bytes = 0
        self.queue_coalesced_deltas = 0
        self.queue_max_lag_ms = 0

    @staticmethod
    def identity(account,token):
        return hashlib.sha256(encode([account,token])).digest()

    def account_matches(self, expected):
        if not (self.ready and self.authenticated and self.account and self.account.strip()):
            return False
        key = 'openai:' + hashlib.sha256(self.account.strip().encode()).hexdigest()
        return isinstance(expected, str) and expected.isascii() and hmac.compare_digest(key, expected)

    def observe_rate_limits(self, limits):
        # App Server sends sparse snapshots on stdout for both WS and SSE.
        # Never infer a duration from primary/secondary or borrow a reset from
        # a prior period. Dedicated model/feature limits are a separate bucket.
        if not (self.ready and self.authenticated and self.account and isinstance(limits, dict)
                and limits.get('limitId') == 'codex'):
            return
        now = int(time.time()*1000)
        for role in ('primary','secondary'):
            w = limits.get(role)
            if not isinstance(w,dict):
                continue
            minutes,used,reset = w.get('windowDurationMins'),w.get('usedPercent'),w.get('resetsAt')
            if (type(minutes) is not int or minutes not in (300,10080)
                    or type(used) not in (int,float) or not 0 <= used <= 100
                    or type(reset) is not int or not now < reset*1000 <= now + (minutes+5)*60000):
                continue
            key = '5h' if minutes == 300 else '7d'
            old = self.rate_windows.get(key)
            # A pending tool may defer delivery for minutes. A lower same-period
            # reading needs a fresh snapshot or a new period to supersede this.
            if old:
                if old['at_ms'] > now:
                    continue
                if old['reset_at_ms'] > now:
                    # An unused 5h window may have a moving placeholder reset.
                    # A real first reading can move either way. Small clock
                    # differences must not hide a rising percentage either.
                    rolling = (key == '5h' and old['used_percent'] == 0 and used > 0 and
                               abs(old['reset_at_ms']-old['at_ms']-18000000) <= 15000)
                    if not rolling and (old['reset_at_ms'] - reset*1000 >= 60000 or
                                        old['used_percent'] > used):
                        continue
            self.rate_windows[key] = dict(at_ms=now, used_percent=used, reset_at_ms=reset*1000)
            self.rate_serial += 1
            self.rate_changes[key] = (self.rate_serial, self.generation)

    def quota_cursor(self, expected, epoch):
        if self.epoch == epoch and self.account_matches(expected):
            return (epoch, self.generation, self.rate_serial)
        return None

    def take_rate_delta(self, cursor, expected):
        # Synchronous: concurrent callbacks cannot consume the same sample or
        # advance its timestamp merely by opening another stream. Never replay
        # the panel's cache as fresh telemetry on a later request.
        if not cursor or not self.rate_changes:
            return {}
        epoch,generation,start = cursor
        if (epoch != self.epoch or generation != self.generation or
                not self.account_matches(expected)):
            return {}
        now = int(time.time()*1000)
        delta = {}
        for key,role,minutes in (('5h','primary',300),('7d','secondary',10080)):
            mark = self.rate_changes.get(key)
            if not mark or mark[0] <= start or mark[1] != generation:
                continue
            del self.rate_changes[key]
            w = self.rate_windows.get(key)
            if w and 0 <= now-w['at_ms'] <= 20000 and now < w['reset_at_ms']:
                delta[role] = dict(used_percent=w['used_percent'], window_minutes=minutes,
                                   reset_at=w['reset_at_ms']//1000)
        return delta


    def exhausted_reset_delay(self):
        now_ms = int(time.time() * 1000)
        best = 0
        for w in self.rate_windows.values():
            used = w.get("used_percent")
            reset_ms = w.get("reset_at_ms")
            if type(used) in (int, float) and used >= 100 and type(reset_ms) is int and reset_ms > now_ms:
                delay = math.ceil((reset_ms - now_ms) / 1000)
                if 0 < delay <= 7 * 86400 + 300 and delay > best:
                    best = delay
        return best

    async def read_rate_limits(self, timeout=4.0):
        if not (self.ready and self.authenticated and self.account):
            return False
        now_mono = time.monotonic()
        if self._last_rate_limit_read and now_mono - self._last_rate_limit_read < 10.0:
            return False
        self._last_rate_limit_read = now_mono
        try:
            res = await self.request("account/rateLimits/read", {}, timeout=timeout)
        except (Problem, TimeoutError, OSError, RuntimeError, ValueError):
            return False
        if not isinstance(res, dict):
            return False
        limits = None
        rl = res.get("rateLimits")
        if isinstance(rl, dict) and rl.get("limitId") == "codex":
            limits = rl
        else:
            by_id = res.get("rateLimitsByLimitId")
            cand = by_id.get("codex") if isinstance(by_id, dict) else None
            if isinstance(cand, dict):
                limits = cand if cand.get("limitId") == "codex" else dict(cand, limitId="codex")
            elif isinstance(rl, dict) and ("primary" in rl or "secondary" in rl) and not rl.get("limitId"):
                limits = dict(rl, limitId="codex")
        if not limits:
            return False
        self.observe_rate_limits(limits)
        return True

    def quota_view(self):
        now = int(time.time()*1000)
        return {k: w.copy() for k,w in self.rate_windows.items()
                if w['at_ms'] <= now+300000 and now < w['reset_at_ms']}

    async def send(self, message):
        packet = encode(message)+b"\n"
        if len(packet)>64*1024*1024:
            raise Problem("native_packet_too_large",413)
        async with self.write_lock:
            if self.process is None or self.process.returncode is not None:
                raise Problem("app_server_stopped",503)
            try:
                self.process.stdin.write(packet)
                await asyncio.wait_for(self.process.stdin.drain(),12)
            except (BrokenPipeError,ConnectionError,TimeoutError):
                raise Problem("app_server_write_failed",502) from None

    async def request(self,method,params,timeout=18):
        self.next_id += 1
        key = self.next_id
        job = asyncio.get_running_loop().create_future()
        self.future[key] = job
        try:
            await self.send(dict(id=key,method=method,params=params))
            return await asyncio.wait_for(job,timeout)
        except TimeoutError:
            raise Problem("app_server_timeout",504) from None
        finally:
            self.future.pop(key,None)

    async def reply(self,key,result):
        await self.send({"id":key,"result":result})

    async def decline(self,key,reason="Client capability unavailable"):
        await self.send({"id":key,"error":{"code":-32601,"message":reason}})

    def channel(self,thread):
        if thread in self.channels:
            raise Problem("thread_collision",409)
        q=ThreadChannel()
        self.channels[thread]=q
        return q

    async def refresh(self,key,params):
        # vm2api remains the only owner of rotating credentials.
        try:
            account,token=self.credentials()
            changed=self.identity(account,token)
            if (account!=self.account or params.get("previousAccountId") not in (None,account)
                    or changed==self.generation):
                raise ValueError()
        except Exception:
            self.last_fault="reauthorization_required"
            await self.decline(key,"Account owner must refresh this credential")
            return
        await self.reply(key,dict(accessToken=token,chatgptAccountId=account))
        self.generation=changed

    def deliver(self,thread,q,event):
        if isinstance(q, ThreadChannel):
            if q.try_coalesce(event):
                self.queue_coalesced_deltas += 1
                if q.peak_bytes > self.queue_peak_bytes:
                    self.queue_peak_bytes = q.peak_bytes
                return True
            est_bytes = estimate_event_bytes(event)
            is_control = isinstance(event, Problem) or (
                isinstance(event, dict) and event.get("method") in CONTROL_METHODS
            )
            ev_limit = q.maxsize + (q.control_reserve_events if is_control else 0)
            byte_limit = q.max_bytes + (q.control_reserve_bytes if is_control else 0)
            if q.qsize() < ev_limit and (q.byte_size + est_bytes <= byte_limit or q.qsize() == 0):
                q.put_nowait(event, est_bytes=est_bytes)
                if q.peak_events > self.queue_peak_events:
                    self.queue_peak_events = q.peak_events
                if q.peak_bytes > self.queue_peak_bytes:
                    self.queue_peak_bytes = q.peak_bytes
                return True
            reason = "byte_limit" if q.byte_size + est_bytes > byte_limit else "event_count"
            self.queue_overflow_reasons[reason] = self.queue_overflow_reasons.get(reason, 0) + 1
            if self.channels.get(thread) is q:
                del self.channels[thread]
            self.queue_overflows += 1
            q.clear()
            q.put_force(Problem("native_event_queue_overflow", 502))
            return False
        if not q.full():
            q.put_nowait(event)
            return True
        if self.channels.get(thread) is q:
            del self.channels[thread]
        self.queue_overflows+=1
        self.queue_overflow_reasons["event_count"]=self.queue_overflow_reasons.get("event_count",0)+1
        while not q.empty():
            q.get_nowait()
        q.put_nowait(Problem("native_event_queue_overflow",502))
        return False

    async def read(self,proc):
        burst = 0
        try:
            while line := await proc.stdout.readline():
                burst += 1
                msg=json.loads(line)
                if not isinstance(msg,dict):
                    raise ValueError()
                key=msg.get("id")
                method=msg.get("method")
                if not method:
                    job=self.future.get(key)
                    if job is not None and not job.done():
                        if msg.get("error") is not None:
                            job.set_exception(classify_error(msg.get("error")))
                        else:
                            job.set_result(msg.get("result") or {})
                    if burst >= 32:
                        burst = 0
                        await asyncio.sleep(0)
                    continue
                params=msg.get("params") or {}
                if not isinstance(params,dict):
                    continue
                if method=="account/chatgptAuthTokens/refresh" and key is not None:
                    await self.refresh(key,params)
                    continue
                if (method=="account/rateLimits/updated" and "id" not in msg
                        and proc is self.process):
                    self.observe_rate_limits(params.get("rateLimits"))
                    if burst >= 32:
                        burst = 0
                        await asyncio.sleep(0)
                    continue
                q=self.channels.get(params.get("threadId"))
                if key is not None and (method!="item/tool/call" or q is None):
                    # Never auto-approve permissions, file access, commands, MCP, or input requests.
                    await self.decline(key)
                    if q is not None:
                        self.deliver(params.get("threadId"),q,Problem("native_client_capability_required",422))
                    continue
                if q is not None and method in (
                    "item/tool/call","turn/completed","item/agentMessage/delta",
                    "item/started","item/completed","thread/tokenUsage/updated",
                    "item/reasoning/summaryPartAdded","item/reasoning/summaryTextDelta",
                    "item/reasoning/textDelta","rawResponseItem/completed","rawResponse/completed",
                    "error","thread/closed","serverRequest/resolved","model/rerouted"):
                    item_type = (params.get("item") or {}).get("type") if isinstance(params.get("item"), dict) else None
                    skip_unused = (
                        (method in ("item/started", "item/completed") and item_type in IGNORED_ITEM_TYPES)
                        or (method == "rawResponseItem/completed" and item_type not in RAW_RESPONSE_ITEM_TYPES)
                    )
                    if not skip_unused and not self.deliver(params.get("threadId"),q,msg) and key is not None:
                        await self.decline(key,"Client event queue unavailable")
                if burst >= 32 or (
                    q is not None
                    and (q.qsize() >= 256 or getattr(q, "byte_size", 0) >= 524288)
                ):
                    burst = 0
                    await asyncio.sleep(0)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.last_fault="app_server_stream_invalid"
        finally:
            if proc is self.process:
                self.ready=False
                self.authenticated=False
                self.rate_windows.clear()
                self.rate_changes.clear()
                if not self.closed:
                    self.last_fault=self.last_fault or "app_server_stopped"
                for job in list(self.future.values()):
                    if not job.done():
                        job.set_exception(Problem("app_server_disconnected",502))
                for q in list(self.channels.values()):
                    if isinstance(q, ThreadChannel):
                        q.put_force(Problem("app_server_disconnected",502))
                    else:
                        if q.full():
                            q.get_nowait()
                        q.put_nowait(Problem("app_server_disconnected",502))
                self.channels.clear()

    def pop_observed_top_p(self, response_id=None, epoch=None, *, include_model=False, **_):
        if not isinstance(response_id, str) or not response_id:
            return None
        obs = self.observed_responses.get(response_id)
        if obs is None:
            return None
        obs_epoch, tp, rmodel = obs
        if epoch is not None and obs_epoch != epoch:
            return None
        self.observed_responses.pop(response_id, None)
        self.completed_traces.discard(response_id)
        return (tp, rmodel) if tp is not None or (include_model and rmodel) else None

    async def take_observation(self, rid, epoch):
        # stdout and stderr are independent. Only wait if this exact response is outstanding.
        if not rid or epoch != self.epoch:
            return None
        key = (epoch, rid)
        # Prefer response.completed over the preliminary response.created.
        # Keep the same short ceiling even when the trace is incomplete.
        if rid not in self.completed_traces:
            done = self.trace_waiters[key] = asyncio.Event()
            try:
                async with asyncio.timeout(.015):
                    await done.wait()
            except TimeoutError:
                pass
            finally:
                self.trace_waiters.pop(key, None)
        return self.pop_observed_top_p(rid, epoch=epoch, include_model=True)

    def observe_trace_line(self, raw):
        if b'"response.created"' not in raw and b'"response.completed"' not in raw:
            return
        idx = raw.find(b"{")
        if idx < 0:
            return
        try:
            obj = json.loads(raw[idx:])
        except (ValueError, RecursionError):
            return
        if not isinstance(obj, dict) or obj.get("type") not in ("response.created", "response.completed"):
            return
        resp = obj.get("response")
        if not isinstance(resp, dict):
            return
        rid = resp.get("id")
        if not isinstance(rid, str) or not 0 < len(rid) <= 512:
            return
        tp = resp.get("top_p")
        old = self.observed_responses.get(rid)
        if type(tp) not in (float, int) or not 0 <= tp <= 1:
            tp = old[1] if old and old[0] == self.epoch else None
        rmodel = resp.get("model")
        if not isinstance(rmodel, str) or len(rmodel) > 120:
            rmodel = old[2] if old and old[0] == self.epoch else None
        self.observed_responses[rid] = (self.epoch, float(tp) if tp is not None else None, rmodel)
        if obj["type"] == "response.completed":
            self.completed_traces.add(rid)
        while len(self.observed_responses) > 512:
            oldest = next(iter(self.observed_responses))
            self.observed_responses.pop(oldest)
            self.completed_traces.discard(oldest)
        waiter = self.trace_waiters.get((self.epoch, rid))
        if waiter and obj["type"] == "response.completed":
            waiter.set()

    async def read_stderr(self, proc):
        # Drain large trace frames even if they exceed the asyncio readline limit.
        # Never forward trace payloads or interpret the tail of a truncated record.
        buf = bytearray()
        drop = False
        try:
            while chunk := await proc.stderr.read(65536):
                parts = chunk.split(b"\n")
                for i, piece in enumerate(parts):
                    if not drop:
                        if len(buf) + len(piece) <= MAX_TRACE_LINE_BYTES:
                            buf.extend(piece)
                        else:
                            self.trace_lines_skipped += 1
                            drop = True
                            buf.clear()
                    if i + 1 < len(parts):
                        if not drop:
                            self.observe_trace_line(buf)
                        buf.clear()
                        drop = False
            if buf and not drop:
                self.observe_trace_line(buf)
        except asyncio.CancelledError:
            raise
        except (OSError, RuntimeError):
            self.trace_reader_errors += 1

    async def stop_process(self):
        proc=self.process
        if proc is not None:
            if proc.stdin:
                proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(),5)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
        if self.reader:
            self.reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.reader
        if self.stderr_reader:
            self.stderr_reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.stderr_reader
        self.process=self.reader=self.stderr_reader=None
        self.rate_windows.clear()
        self.rate_changes.clear()
        self.observed_responses.clear()
        self.completed_traces.clear()
        for waiter in self.trace_waiters.values():
            waiter.set()
        self.trace_waiters.clear()
        self.authenticated=self.ready=False
        self.account=self.generation=self.user_agent=None

    async def ensure(self,auth=False):
        async with self.start_lock:
            if self.closed:
                raise Problem("app_server_shutdown",503)
            if auth and self.credentials is not None:
                account,token=self.credentials()
                current=self.identity(account,token)
                if self.account and self.account!=account:
                    # No continuation may survive an account replacement.
                    await self.stop_process()
            if not self.ready:
                await self.stop_process()
                self.epoch+=1
                self.restart_count=self.epoch-1
                self.last_fault=None
                try:
                    self.process=await asyncio.create_subprocess_exec(
                        *self.command,stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,limit=128*1024*1024)
                    self.reader=asyncio.create_task(self.read(self.process))
                    self.stderr_reader=asyncio.create_task(self.read_stderr(self.process))
                    client={"name":"codex_cli_rs","version":APP_SERVER_VERSION,"title":"Codex"}
                    result=await self.request("initialize",{"clientInfo":client,
                                              "capabilities":{"experimentalApi":True}},timeout=15)
                    if not result.get("userAgent") or not result.get("codexHome"):
                        raise Problem("native_init_invalid",503)
                    self.user_agent=result["userAgent"]
                    await self.send({"method":"initialized","params":{}})
                    self.ready=True
                    self.started_at=time.monotonic()
                except BaseException:
                    self.last_fault="app_server_init_failed"
                    await self.stop_process()
                    raise
            if not auth:
                return self.epoch
            if self.credentials is not None and (not self.authenticated or current!=self.generation):
                try:
                    result=await self.request("account/login/start",
                        dict(type="chatgptAuthTokens",accessToken=token,chatgptAccountId=account))
                    if result.get("type")!="chatgptAuthTokens":
                        raise Problem("native_login_rejected",401)
                except Problem:
                    self.authenticated=False
                    self.last_fault="native_login_rejected"
                    raise Problem("native_login_rejected",401) from None
                self.account=account
                self.generation=current
                self.authenticated=True
                self.last_fault=None
            return self.epoch

    async def stop(self):
        self.closed=True
        async with self.start_lock:
            await self.stop_process()

"""Render the App Server's public turn events as a Responses reply for the gateway."""
import asyncio
import time
from aiohttp import web

from native_protocol import Problem, encode, uid, transport_headers

# A stalled local UDS reader must not occupy both worker slots for an hour.
STREAM_WRITE_SECONDS = 60


def usage_of(snapshot):
    if not snapshot:
        return None
    return dict(input_tokens=snapshot.get("inputTokens",0),output_tokens=snapshot.get("outputTokens",0),
                total_tokens=snapshot.get("totalTokens",0),
                input_tokens_details={"cached_tokens":snapshot.get("cachedInputTokens",0)},
                output_tokens_details={"reasoning_tokens":snapshot.get("reasoningOutputTokens",0)})


def _summary_list(raw_summary):
    out=[]
    if isinstance(raw_summary,list):
        for part in raw_summary:
            if isinstance(part,dict) and isinstance(part.get("text"),str):
                out.append({"type":"summary_text","text":part["text"]})
            elif isinstance(part,str):
                out.append({"type":"summary_text","text":part})
    return out


class Reply:
    def __init__(self,request,plan):
        self.request=request
        self.stream=plan.stream
        self.plan=plan
        self.id=uid("resp_vm2_")
        self.started=int(time.time())
        self.response=None
        self.seq=0
        self.outputs=[]
        self.msg=None
        self._chunks=[]
        self.item=None
        self.rsn=None
        self.done_rsn=set()
        self.ws=None
        self.done_ws=set()
        self.model=plan.model
        self.chars=0
        self.observed_top_p=None
        self.write_stalled=False
        self.accepted=False
        self._quota_source=None
        self._quota_cursor=None

    def watch_quota(self,rpc,epoch):
        if self.plan.quota_owner and hasattr(rpc,"quota_cursor"):
            self._quota_cursor=rpc.quota_cursor(self.plan.quota_owner,epoch)
            self._quota_source=rpc

    def take_quota(self):
        rpc=self._quota_source
        if rpc is None or not self._quota_cursor or not rpc.rate_changes:
            return {}
        return rpc.take_rate_delta(self._quota_cursor,self.plan.quota_owner)

    def attach_quota_headers(self,response):
        # Non-stream and pre-commit errors have no SSE body. The local gateway
        # uses the same grant-bound window parser for headers and frames.
        for role,w in self.take_quota().items():
            for field,value in w.items():
                response.headers["x-codex-"+role+"-"+field.replace("_","-")]=str(value)
        return response

    def summary(self,status,error=None,usage=None):
        obj=dict(id=self.id,object="response",created_at=self.started,model=self.model,status=status,
                 output=self.outputs,parallel_tool_calls=self.plan.parallel,store=False,
                 usage=usage,error=error,incomplete_details=None)
        if self.observed_top_p is not None:
            obj["top_p"]=self.observed_top_p
        if self.plan.prev:
            obj["previous_response_id"]=self.plan.prev
        if status in ("completed","failed"):
            obj["completed_at"]=int(time.time())
        return obj

    async def event(self,kind,**fields):
        if self.response is None and self.stream and self.accepted:
            await self.begin()
        if self.response is None:
            return
        # Private UDS only. The gateway's existing Codex tap consumes this
        # metadata before decoding public Responses events. No user content,
        # identifiers, credits or other limit families are ever copied.
        if self.seq>=2 and kind!="codex.rate_limits":
            delta=self.take_quota()
            if delta:
                await self.event("codex.rate_limits",limit_id="codex",rate_limits=delta)
        data=dict(type=kind,sequence_number=self.seq,**fields)
        self.seq+=1
        try:
            async with asyncio.timeout(STREAM_WRITE_SECONDS):
                await self.response.write(b"event: "+kind.encode()+b"\ndata: "+encode(data)+b"\n\n")
        except TimeoutError:
            self.write_stalled=True
            if self.request.transport is not None:
                self.request.transport.close()
            raise Problem("native_stream_write_timeout",504) from None

    async def keepalive(self):
        if self.stream and self.accepted:
            await self.event("response.keepalive")

    async def begin(self):
        if self.stream and self.response is None:
            hdr=transport_headers()
            hdr.update({"Content-Type":"text/event-stream; charset=utf-8","X-Accel-Buffering":"no"})
            self.response=web.StreamResponse(status=200,headers=hdr)
            await self.response.prepare(self.request)
            await self.event("response.created",response=self.summary("in_progress"))
            await self.event("response.in_progress",response=self.summary("in_progress"))
            await self.event("response.progress")

    async def start_reasoning(self,item_id):
        rid=item_id if isinstance(item_id,str) and item_id else uid("rs_")
        if rid in self.done_rsn:
            return
        if self.rsn is not None:
            if self.rsn["id"]==rid:
                return
            await self.finish_reasoning()
        await self.finish_web_search()
        await self.finish_message()
        self.rsn={"id":rid,"parts":{},"added":set()}
        await self.event("response.output_item.added",output_index=len(self.outputs),
                         item={"id":rid,"type":"reasoning","summary":[]})

    async def reasoning_part_added(self,item_id,summary_index):
        if isinstance(item_id,str) and item_id in self.done_rsn:
            return
        if not isinstance(summary_index,int) or summary_index<0:
            summary_index=0
        await self.start_reasoning(item_id)
        if self.rsn is None:
            return
        if summary_index not in self.rsn["added"]:
            self.rsn["added"].add(summary_index)
            self.rsn["parts"].setdefault(summary_index,[])
            await self.event("response.reasoning_summary_part.added",item_id=self.rsn["id"],
                             output_index=len(self.outputs),summary_index=summary_index,
                             part={"type":"summary_text","text":""})

    async def reasoning_summary_delta(self,item_id,summary_index,delta):
        if isinstance(item_id,str) and item_id in self.done_rsn:
            return
        if not isinstance(delta,str) or not delta:
            return
        if not isinstance(summary_index,int) or summary_index<0:
            summary_index=0
        await self.reasoning_part_added(item_id,summary_index)
        if self.rsn is None:
            return
        self.rsn["parts"].setdefault(summary_index,[]).append(delta)
        await self.event("response.reasoning_summary_text.delta",item_id=self.rsn["id"],
                         output_index=len(self.outputs),summary_index=summary_index,delta=delta)

    async def reasoning_text_delta(self,item_id,content_index,delta):
        if isinstance(item_id,str) and item_id in self.done_rsn:
            return
        if not isinstance(delta,str) or not delta:
            return
        if not isinstance(content_index,int) or content_index<0:
            content_index=0
        await self.start_reasoning(item_id)
        if self.rsn is None:
            return
        await self.event("response.reasoning_text.delta",item_id=self.rsn["id"],
                         output_index=len(self.outputs),content_index=content_index,delta=delta)

    async def finish_reasoning(self,raw_item=None):
        if raw_item is not None and isinstance(raw_item,dict):
            rid=raw_item.get("id") if isinstance(raw_item.get("id"),str) and raw_item.get("id") else (
                self.rsn["id"] if self.rsn is not None else uid("rs_"))
            if rid in self.done_rsn:
                return
            if self.rsn is None or self.rsn["id"]!=rid:
                await self.start_reasoning(rid)
        elif self.rsn is None:
            return
        else:
            rid=self.rsn["id"]
        idx=len(self.outputs)
        for sidx in sorted(self.rsn["added"]):
            full_txt="".join(self.rsn["parts"].get(sidx,[]))
            await self.event("response.reasoning_summary_text.done",item_id=rid,
                             output_index=idx,summary_index=sidx,text=full_txt)
            await self.event("response.reasoning_summary_part.done",item_id=rid,
                             output_index=idx,summary_index=sidx,
                             part={"type":"summary_text","text":full_txt})
        done_item=dict(raw_item or {},id=rid,type="reasoning")
        if done_item.get("summary") is None:
            done_item["summary"]=[{"type":"summary_text","text":"".join(self.rsn["parts"][i])}
                                  for i in sorted(self.rsn["parts"]) if any(self.rsn["parts"][i])]
        else:
            done_item["summary"]=_summary_list(done_item["summary"])
        if done_item.get("content") is None:
            done_item.pop("content",None)
        await self.event("response.output_item.done",output_index=idx,item=done_item)
        self.outputs.append(done_item)
        self.done_rsn.add(rid)
        self.rsn=None

    async def start_web_search(self,item_id):
        wid=item_id if isinstance(item_id,str) and item_id else uid("ws_")
        if wid in self.done_ws:
            return
        if self.ws is not None:
            if self.ws["id"]==wid:
                return
            await self.finish_web_search()
        await self.finish_reasoning()
        await self.finish_message()
        self.ws={"id":wid}
        idx=len(self.outputs)
        await self.event("response.output_item.added",output_index=idx,
                         item={"id":wid,"type":"web_search_call","status":"in_progress"})
        await self.event("response.web_search_call.in_progress",output_index=idx,item_id=wid)

    async def finish_web_search(self,raw_item=None):
        if raw_item is not None and isinstance(raw_item,dict):
            wid=raw_item.get("id") if isinstance(raw_item.get("id"),str) and raw_item.get("id") else (
                self.ws["id"] if self.ws is not None else uid("ws_"))
            if wid in self.done_ws:
                return
            if self.ws is None or self.ws["id"]!=wid:
                await self.start_web_search(wid)
        elif self.ws is None:
            return
        else:
            wid=self.ws["id"]
        idx=len(self.outputs)
        done_item=dict(raw_item or {},id=wid,type="web_search_call")
        if done_item.get("status") not in ("completed","failed","incomplete"):
            done_item["status"]="incomplete"
        if done_item["status"]=="completed":
            await self.event("response.web_search_call.completed",output_index=idx,item_id=wid)
        await self.event("response.output_item.done",output_index=idx,item=done_item)
        self.outputs.append(done_item)
        self.done_ws.add(wid)
        self.ws=None

    async def compaction_item(self,raw_item):
        if not isinstance(raw_item,dict):
            return
        await self.finish_aux()
        await self.finish_message()
        idx=len(self.outputs)
        await self.event("response.output_item.added",output_index=idx,item=raw_item)
        await self.event("response.output_item.done",output_index=idx,item=raw_item)
        self.outputs.append(raw_item)

    async def finish_aux(self):
        await self.finish_reasoning()
        await self.finish_web_search()

    async def delta(self,item_id,value):
        if not isinstance(value,str):
            raise Problem("invalid_native_text",502)
        await self.finish_aux()
        if self.msg and self.item!=item_id:
            await self.finish_message()
        if not self.msg:
            self.item=item_id
            self.msg={"type":"message","id":uid("msg_"),"role":"assistant","status":"in_progress","content":[]}
            await self.event("response.output_item.added",output_index=len(self.outputs),item=self.msg)
            await self.event("response.content_part.added",output_index=len(self.outputs),content_index=0,
                             item_id=self.msg["id"],part={"type":"output_text","text":"","annotations":[]})
        if value:
            self.chars+=len(value)
            if self.chars>16*1024*1024:
                raise Problem("native_output_limit",502)
            self._chunks.append(value)
            await self.event("response.output_text.delta",output_index=len(self.outputs),content_index=0,
                             item_id=self.msg["id"],delta=value,logprobs=[])

    @property
    def text(self):
        return "".join(self._chunks)

    async def message(self,item):
        text=item.get("text")
        if not isinstance(text,str):
            raise Problem("missing_native_text",502)
        await self.finish_aux()
        if self.msg and self.item==item.get("id"):
            prefix=self.text
            if not text.startswith(prefix):
                raise Problem("native_delta_mismatch",502)
            extra=text[len(prefix):]
        else:
            extra=text
        await self.delta(item.get("id"),extra)
        if item.get("phase") in ("commentary","partial_answer","final_answer"):
            self.msg["phase"]=item["phase"]
        await self.finish_message(text)

    async def finish_message(self,full_text=None):
        if not self.msg:
            return
        i=len(self.outputs)
        args=dict(item_id=self.msg["id"],output_index=i,content_index=0)
        text=self.text if full_text is None else full_text
        part={"type":"output_text","text":text,"annotations":[],"logprobs":[]}
        await self.event("response.output_text.done",**args,text=text,logprobs=[])
        await self.event("response.content_part.done",**args,part=part)
        self.msg.update(content=[part],status="completed")
        await self.event("response.output_item.done",output_index=i,item=self.msg)
        self.outputs.append(self.msg)
        self.item=self.msg=None
        self._chunks.clear()

    async def tool(self,call):
        await self.finish_aux()
        await self.finish_message()
        index=len(self.outputs)
        custom=call["type"]=="custom_tool_call"
        field="input" if custom else "arguments"
        name="response.custom_tool_call_input" if custom else "response.function_call_arguments"
        args=dict(output_index=index,item_id=call["id"])
        await self.event("response.output_item.added",output_index=index,item={**call,field:"","status":"in_progress"})
        await self.event(name+".delta",**args,delta=call[field])
        await self.event(name+".done",**args,**{field:call[field],"name":call["name"]})
        await self.event("response.output_item.done",output_index=index,item=call)
        self.outputs.append(call)

    async def complete(self,usage):
        await self.finish_aux()
        await self.finish_message()
        if not self.outputs:
            raise Problem("empty_native_result",502)
        final=self.summary("completed",usage=usage)
        if self.response is None:
            return self.attach_quota_headers(web.Response(body=encode(final),content_type="application/json",
                                                          headers=transport_headers()))
        await self.event("response.completed",response=final)
        await self.response.write_eof()
        return self.response

    async def fail(self,problem,sent):
        if self.write_stalled:
            return self.response
        # Keep the established in-stream error contract for other accepted
        # turns. A typed limit before any output can still be an HTTP 429.
        if (self.response is None and self.stream and self.accepted
                and problem.code not in ("native_rate_limited","native_turn_failed")):
            await self.begin()
        if self.response is None or not self.response.prepared:
            return self.attach_quota_headers(problem.response(sent))
        try:
            error=problem.error()
            # Private UDS metadata. Only the gateway converts a validated
            # terminal into a public Responses error with a numeric backoff.
            if (problem.status==429 and problem.code=="native_rate_limited"
                    and type(problem.retry) is int and 1<=problem.retry<=605100):
                error["retry_after_seconds"]=problem.retry
            await self.event("response.failed",response=self.summary("failed",error))
            await self.response.write_eof()
        except (ConnectionError,RuntimeError,Problem):
            pass
        return self.response

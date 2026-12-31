"""Offline contract review. Synthetic events only. No accounts, subprocesses or model calls.

python -B tests/review_native.py [--adapter PATH] [--json]
Known deviations are assertions, so an affected build returns 1.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import deque
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = ROOT if (ROOT/"native_protocol.py").is_file() else ROOT / "_evidence" / "fix5_52fa9b3c"
MODULES = ("native_protocol", "native_rpc", "native_responses", "slot_pool")
TOOL = {"type": "function", "name": "lookup", "parameters": {"type": "object", "properties": {}}}
CUSTOM = {"type": "custom", "name": "note"}
USER = {"role": "user", "content": "sample"}
DEV = {"role": "developer", "content": "sample note"}
ASSISTANT = {"role": "assistant", "content": "sample reply"}
MAIL = {"type":"agent_message", "author":"/root/worker", "recipient":"/root",
        "content":[{"type":"input_text", "text":"report ready"}]}


def envelope(items="sample", **options):
    return {"body": {"input": items, "model": "fixture-model", "store": False, **options},
            "stream": True, "session": {"session_id": "offline"}}


def make_plan(items="sample", **options):
    return proto.Plan(envelope(items, **options))


def fn_call(cid):
    return {"type": "function_call", "name": "lookup", "arguments": "{}", "call_id": cid}


def output(cid):
    return {"type": "function_call_output", "call_id": cid, "output": "sample result"}


def event(method, **fields):
    return {"method": method, "params": fields}


def message(value="sample reply"):
    return event("item/completed", item={"type": "agentMessage", "id": "msg", "text": value})


def finished():
    return event("turn/completed", turn={"status": "completed"})


def call(name="lookup", args=None, index=1):
    return dict(event("item/tool/call", tool=name, arguments={} if args is None else args), id=index)


def tokens(n):
    return event("thread/tokenUsage/updated", tokenUsage={"total": {
        "inputTokens": n * 4, "outputTokens": n, "totalTokens": n * 5}})


class MemoryStream:
    """Capture SSE frames in memory, as serialized on the wire."""
    def __init__(self, status, headers):
        self.status, self.headers = status, headers
        self.prepared = self.ended = False
        self.events = []

    async def prepare(self, request):
        self.prepared = True

    async def write(self, packet):
        assert self.prepared and not self.ended
        self.events.append(json.loads(next(line[6:] for line in packet.splitlines() if line.startswith(b"data: "))))

    async def write_eof(self):
        assert not self.ended
        self.ended = True

    def terminal(self):
        return self.events[-1]["response"]


class FakeApp:
    """A deterministic single-thread event source for public turn notifications."""
    def __init__(self, pool):
        self.pool = pool
        self.channels = {}
        self.epoch, self.ready = 1, True
        self.responses, self.requests, self.batches = [], [], deque()
        self.thread, self.turn = 0, 0

    def channel(self, thread):
        self.channels[thread] = asyncio.Queue()
        return self.channels[thread]

    async def ensure(self, auth=False):
        return self.epoch

    def publish(self):
        batch = self.batches.popleft()
        for raw in batch:
            fields = dict(raw["params"], threadId=str(self.thread), turnId=str(self.turn))
            if "turn" in fields:
                fields["turn"] = dict(fields["turn"], id=str(self.turn))
            self.channels[str(self.thread)].put_nowait(dict(raw, params=fields))

    async def request(self, method, params, **kwargs):
        self.requests.append((method, params))
        if method == "thread/start":
            self.thread += 1
            return {"thread": {"id": str(self.thread), "ephemeral": True},
                    "model": "fixture-model", "isolatedDynamicTools": True}
        if method == "turn/start":
            self.turn += 1
            self.publish()
            return {"turn": {"id": str(self.turn)}}
        if method not in ("thread/unsubscribe", "turn/interrupt", "thread/inject_items"):
            raise AssertionError("unexpected method " + method)
        return {}

    async def reply(self, key, body):
        self.responses.append((key, body))
        if self.batches:
            self.publish()

    async def stop(self):
        self.ready = False


class Inputs(unittest.TestCase):
    def test_agent_message_is_not_a_user_or_assistant_message(self):
        crypt = dict(MAIL, content=[{"type":"encrypted_content", "encrypted_content":"opaque"}])
        for items in ([MAIL], [USER,MAIL,DEV], [USER,MAIL,crypt,USER], [USER,crypt,MAIL]):
            p = make_plan(items)
            injected = p.native_history() + p.trailing_developer
            self.assertEqual([x for x in injected if x["type"] == "agent_message"],
                             [x for x in items if x.get("type") == "agent_message"])
            if items[-1] != USER:
                self.assertEqual(p.input, [])

    def test_agent_message_invalid_content_is_a_local_error(self):
        for change in ({"author":""}, {"recipient":1}, {"content":[]}, {"content":"no"},
                       {"content":[{"type":"input_image", "image_url":"bogus"}]},
                       {"content":[{"type":"encrypted_content", "encrypted_content":None}]},
                       {"content":[{"type":"input_text", "text":3}]}):
            with self.assertRaises(proto.Problem) as err:
                make_plan([USER, dict(MAIL, **change)])
            self.assertEqual(err.exception.code, "invalid_agent_message")

    def test_interleaved_mail_and_tools_can_replay_in_original_order(self):
        seq = [USER, fn_call("a"), fn_call("b"), output("b"), MAIL, DEV, output("a"), DEV]
        p = make_plan(seq, tools=[TOOL])
        self.assertTrue(p.can_rehydrate_tool_outputs())
        p.rehydrate_as_history()
        self.assertEqual([x.get("call_id",x.get("role", x["type"])) for x in p.native_history()],
                         ["user", "a", "b", "b", "agent_message", "developer", "a", "developer"])

    def test_unique_custom_value_with_descriptive_metadata(self):
        p=make_plan(tools=[CUSTOM])
        for d in ({"input":"raw", "title":"info"}, {"code":"raw", "input":"raw"}):
            self.assertEqual(p.call({"tool":"note","arguments":d})["input"], "raw")
        for d in ({"input":"raw", "patch":"different"}, {"input":"x","unknownOption":True},
                  {"cmd":"x", "code":{}}, {"title":"only metadata"}):
            with self.assertRaises(proto.Problem):
                p.call({"tool":"note", "arguments":d})

    def test_valid_custom_inputs_remain_verbatim(self):
        plan = make_plan(tools=[CUSTOM])
        for arg in ["sample", {"input": "sample"}, {"code": "sample"}]:
            self.assertEqual(plan.call({"tool": "note", "arguments": arg})["input"], "sample")

    def test_arbitrary_single_field_must_not_become_tool_input(self):
        plan = make_plan(tools=[CUSTOM])
        with self.assertRaises(proto.Problem):
            plan.call({"tool": "note", "arguments": {"description": "metadata only"}})

    def test_conflicting_custom_arguments_are_rejected(self):
        plan = make_plan(tools=[CUSTOM])
        with self.assertRaises(proto.Problem):
            plan.call({"tool": "note", "arguments": {"text": "one", "content": "two"}})

    def test_grammar_is_preserved_or_explicitly_rejected(self):
        # Two disjoint constraints must not silently produce identical native requests.
        def tool(rule):
            return dict(CUSTOM, format={"type": "grammar", "syntax": "lark", "definition": rule})
        try:
            first = make_plan(tools=[tool('start: "a"')])
            second = make_plan(tools=[tool('start: "b"')])
            if first.start() == second.start() and first.turn == second.turn:
                first.call({"tool": "note", "arguments": {"input": "b"}})
                self.fail("incompatible input accepted after losing the grammar")
        except proto.Problem as exc:
            self.assertIn(exc.status, (400, 422, 502))

    def test_domain_filter_preserved_or_rejected(self):
        try:
            filtered = make_plan(tools=[{"type": "web_search", "filters": {
                "allowed_domains": ["docs.example.org"]}}])
        except proto.Problem as exc:
            self.assertIn(exc.status, (400, 422))
            return
        self.assertIn("docs.example.org", json.dumps([filtered.start(), filtered.turn]))

    def test_cached_web_search_stays_cached(self):
        p = make_plan(tools=[{"type": "web_search", "external_web_access": False}])
        self.assertEqual(p.config.get("web_search"), "cached")

    def test_hosted_search_required_is_explicit_and_optional_declaration_keeps_local_tools(self):
        search={"type":"web_search"}
        for choice,tools in [("required",[search]), (search,[search,TOOL]),
                             ({"type":"web_search_preview"},[TOOL])]:
            with self.assertRaises(proto.Problem) as err:
                make_plan(tools=tools,tool_choice=choice)
            self.assertEqual(err.exception.code,"hosted_web_search_unavailable_in_isolated_mode")
        for choice in ("auto", "required"):
            p=make_plan(tools=[search,TOOL],tool_choice=choice)
            self.assertTrue(p.optional_search and p.start()["isolatedDynamicTools"])
            self.assertEqual(list(p.aliases),["lookup"])
        self.assertFalse(make_plan(tools=[search],tool_choice="none").optional_search)

    def test_resume_assistant_with_trailing_note(self):
        p = make_plan([USER, ASSISTANT, DEV])
        self.assertEqual([it["role"] for it in p.history], ["user", "assistant"])
        self.assertEqual([it["role"] for it in p.trailing_developer], ["developer"])
        self.assertEqual(p.input, [])

    def test_complete_history_can_recover_outputs(self):
        p = make_plan([USER, fn_call("a"), output("a"), DEV], tools=[TOOL])
        self.assertTrue(p.can_rehydrate_tool_outputs())
        p.rehydrate_as_history()
        self.assertEqual([it["type"] for it in p.history],
                         ["message", "function_call", "function_call_output", "message"])
        self.assertFalse(p.outputs)

    def test_mixed_tool_rounds_are_not_flattened(self):
        p = make_plan([USER,fn_call('a'),output('a'),MAIL,fn_call('b'),output('b'),DEV], tools=[TOOL])
        self.assertEqual(set(p.outputs),{'b'})
        self.assertTrue(p.can_rehydrate_tool_outputs())
        p.rehydrate_as_history()
        self.assertEqual([x.get('call_id') for x in p.history], [None,'a','a',None,'b','b',None])
        self.assertFalse(make_plan([output('a'),MAIL,output('b')]).can_rehydrate_tool_outputs())

    def test_private_field_names_and_provider_codes_are_not_exposed(self):
        issue=proto.classify_error({'private-field':{'providerErrorCode':'private-content','message':'private-text'}})
        self.assertNotIn('private',str(issue.detail))
        self.assertEqual(proto.classify_error({'status':400,'code':'context_length_exceeded'}).code,
                         'context_length_exceeded')

    def test_official_server_overload_is_typed_and_does_not_match_plain_text(self):
        observed={'message':'Selected model is at capacity. Please try a different model.',
                  'codexErrorInfo':'serverOverloaded','additionalDetails':None,'misalignment':None}
        failure=proto.classify_error(observed)
        self.assertEqual((failure.code,failure.status,failure.retry),('server_is_overloaded',503,7200))
        for other in ({'status':503},{'message':'serverOverloaded'},dict(observed,codexErrorInfo='other'),
                      {'unrelated':{'serverOverloaded':{'note':'other'}}}):
            issue=proto.classify_error(other)
            self.assertEqual((issue.code,issue.retry),('native_turn_failed',0))

    def test_exact_app_server_receive_timeouts_are_distinct_from_upstream_errors(self):
        for transport in ("SSE","websocket"):
            message="stream disconnected before completion: idle timeout waiting for "+transport
            event=dict(message=message,codexErrorInfo="other",additionalDetails=None,misalignment=None)
            issue=proto.classify_error(event)
            self.assertEqual((issue.code,issue.status,issue.retry),("native_upstream_idle_timeout",504,0))
            self.assertNotIn(message,str(issue.error()))
            for updates,expected in [
                ({"status":429},"native_rate_limited"),
                ({"status":403},"native_unauthorized"),
                ({"status":502},"native_turn_failed"),
                ({"providerErrorCode":"server_is_overloaded"},"server_is_overloaded"),
                ({"message":message+" private"},"native_turn_failed"),
                ({"message":"unrelated","additionalDetails":message},"native_turn_failed"),
                ({"codexErrorInfo":"upstream"},"native_turn_failed"),
            ]:
                self.assertEqual(proto.classify_error(dict(event,**updates)).code,expected)

    def test_recovery_rejects_already_answered_tool(self):
        p = make_plan([USER, fn_call("a"), output("a"), ASSISTANT, output("a")], tools=[TOOL])
        self.assertFalse(p.can_rehydrate_tool_outputs())

    def test_recovery_rejects_missing_parallel_result(self):
        p = make_plan([USER, fn_call("a"), fn_call("b"), output("a")], tools=[TOOL])
        self.assertFalse(p.can_rehydrate_tool_outputs())

    def test_recovery_rejects_type_mismatch(self):
        p = make_plan([USER, fn_call("a"), dict(output("a"), type="custom_tool_call_output")])
        self.assertFalse(p.can_rehydrate_tool_outputs())

    def test_previous_id_does_not_silently_create_new_thread(self):
        p = make_plan([USER, fn_call("a"), output("a")], previous_response_id="old")
        self.assertFalse(p.can_rehydrate_tool_outputs())

    def test_completed_and_outstanding_pairs_are_distinct(self):
        history = [USER, fn_call("a"), fn_call("b"), output("b"), DEV, output("a")]
        self.assertTrue(make_plan(history).can_rehydrate_tool_outputs())
        self.assertFalse(make_plan([USER, fn_call("a"), fn_call("a"), output("a")]).can_rehydrate_tool_outputs())
        self.assertFalse(make_plan([USER, output("b"), fn_call("a"), output("a")]).can_rehydrate_tool_outputs())

    def test_phase_survives_resume_with_trailing_developer(self):
        for phase in ("commentary","partial_answer","final_answer"):
            p = make_plan([USER, dict(ASSISTANT, phase=phase), DEV])
            self.assertEqual(p.history[-1].get("phase"), phase)
            self.assertEqual(p.input, [])

    def test_input_audio_mapping_and_validation(self):
        p_uri = make_plan([{"role":"user","content":[{"type":"input_audio","audio_url":"data:audio/wav;base64,UklGRg=="}]}])
        self.assertEqual(p_uri.input, [{"type":"audio","url":"data:audio/wav;base64,UklGRg=="}])
        p_nested = make_plan([{"role":"user","content":[{"type":"input_audio","input_audio":{"data":"UklGRg==","format":"wav"}}]}])
        self.assertEqual(p_nested.input, [{"type":"audio","url":"data:audio/wav;base64,UklGRg=="}])
        with self.assertRaises(proto.Problem) as ctx:
            make_plan([{"role":"user","content":[{"type":"input_audio","input_audio":{}}]}])
        self.assertEqual(ctx.exception.code, "unsupported_audio_source")
        self.assertEqual(ctx.exception.status, 400)
        p_hist = make_plan([{"role":"user","content":[{"type":"input_audio","input_audio":{"data":"UklGRg==","format":"wav"}}]}, ASSISTANT, USER])
        self.assertEqual(p_hist.history[0]["content"][0]["type"], "input_audio")


    def test_multi_output_custom_tool_results_merge_and_rehydrate(self):
        c1, c2 = "call_old_multi", "call_new_multi"
        old_call = {"type": "custom_tool_call", "name": "exec", "input": "x", "call_id": c1}
        new_call = {"type": "custom_tool_call", "name": "exec", "input": "y", "call_id": c2}
        out_list = lambda cid: {"type": "custom_tool_call_output", "call_id": cid, "output": [{"type": "input_text", "text": "part1"}]}
        out_str = lambda cid, s: {"type": "custom_tool_call_output", "call_id": cid, "name": "exec", "output": s}
        history = [
            USER,
            old_call, out_list(c1), out_str(c1, "part2"), out_str(c1, "part3"),
            ASSISTANT,
            new_call, out_list(c2), out_str(c2, "chunkA"), out_str(c2, "chunkB"),
        ]
        p = make_plan(history)
        self.assertEqual(set(p.outputs), {c2})
        self.assertEqual(p.outputs[c2]["contentItems"], [
            {"type": "inputText", "text": "part1"},
            {"type": "inputText", "text": "chunkA"},
            {"type": "inputText", "text": "chunkB"},
        ])
        self.assertEqual(len(p.replay_tail), 3)
        self.assertTrue(p.can_rehydrate_tool_outputs())
        p.rehydrate_as_history()
        self.assertFalse(p.outputs)
        self.assertEqual(sum(1 for x in p.history if x.get("call_id") == c2 and x.get("type") == "custom_tool_call_output"), 3)
        for bad in (
            [{"type": "custom_tool_call_output", "call_id": "", "output": "x"}],
            [{"type": "custom_tool_call_output", "call_id": None, "output": "x"}],
            [{"type": "function_call_output", "call_id": c2, "output": "a"}, out_str(c2, "b")],
        ):
            with self.assertRaises(proto.Problem) as ctx:
                make_plan([USER] + bad)
            self.assertEqual(ctx.exception.code, "invalid_tool_call_id")

    def test_tool_result_input_audio_mapping_and_validation(self):
        wav_uri = "data:audio/wav;base64,UklGRg=="
        https_uri = "https://example.invalid/clip.wav"
        p_mixed = make_plan([
            USER,
            {"type": "custom_tool_call", "name": "note", "input": "read audio", "call_id": "call_a1"},
            {"type": "custom_tool_call_output", "call_id": "call_a1", "output": [
                {"type": "input_text", "text": "2 audio clips"},
                {"type": "input_audio", "audio_url": wav_uri},
                {"type": "input_audio", "audio_url": https_uri},
            ]},
        ], tools=[CUSTOM])
        self.assertEqual(p_mixed.outputs["call_a1"], {
            "success": True,
            "contentItems": [
                {"type": "inputText", "text": "2 audio clips"},
                {"type": "inputAudio", "audioUrl": wav_uri},
                {"type": "inputAudio", "audioUrl": https_uri},
            ],
        })
        p_nested = make_plan([
            USER,
            fn_call("call_a2"),
            {"type": "function_call_output", "call_id": "call_a2", "output": {
                "success": True,
                "content": [{"type": "input_audio", "input_audio": {"data": "UklGRg==", "format": "wav"}}],
            }},
        ], tools=[TOOL])
        self.assertEqual(p_nested.outputs["call_a2"], {
            "success": True,
            "contentItems": [{"type": "inputAudio", "audioUrl": wav_uri}],
        })
        self.assertEqual(
            proto.tool_result([{"type": "input_audio", "file_id": "file_123"}]),
            {"success": True, "contentItems": [{"type": "inputText", "text": "[audio attachment omitted: file_id=file_123]"}]},
        )
        with self.assertRaises(proto.Problem) as ctx:
            proto.tool_result([{"type": "input_audio", "audio_url": "http://example.invalid/clip.wav"}])
        self.assertEqual((ctx.exception.code, ctx.exception.status), ("unsupported_audio_source", 400))


    def test_tool_result_empty_output_text_and_input_file_placeholders(self):
        self.assertEqual(proto.tool_result([]), {"success": True, "contentItems": [{"type": "inputText", "text": ""}]})
        self.assertEqual(
            proto.tool_result([{"type": "output_text", "text": "ok"}]),
            {"success": True, "contentItems": [{"type": "inputText", "text": "ok"}]},
        )
        self.assertEqual(
            proto.tool_result([{"type": "input_file", "filename": "sheet.xlsx"}]),
            {"success": True, "contentItems": [{"type": "inputText", "text": "[file attachment omitted: filename=sheet.xlsx]"}]},
        )
        self.assertEqual(
            proto.tool_result([{"type": "input_file", "file_id": "file_abc"}]),
            {"success": True, "contentItems": [{"type": "inputText", "text": "[file attachment omitted: file_id=file_abc]"}]},
        )
        self.assertEqual(
            proto.tool_result([{"type": "input_file"}]),
            {"success": True, "contentItems": [{"type": "inputText", "text": "[file attachment omitted]"}]},
        )

    def test_lark_literal_and_nonempty_rules_are_enforced(self):
        for rule, allowed, wrong in [('start: "a"', "a", "b"), (r"start: /[\s\S]+/", "a\nb", "")]:
            p = make_plan(tools=[dict(CUSTOM, format={"type":"grammar", "syntax":"lark", "definition":rule})])
            self.assertEqual(p.call({"tool":"note","arguments":{"code":allowed}})["input"], allowed)
            with self.assertRaises(proto.Problem):
                p.call({"tool":"note","arguments":{"input":wrong}})

    def test_grammar_description_and_regex_schema_reach_dynamic_tools(self):
        rule = "[a-z]{2,9}"
        p = make_plan(tools=[dict(CUSTOM, format={"type":"grammar", "syntax":"regex", "definition":rule})])
        field = p.start()["dynamicTools"][0]["inputSchema"]["properties"]["input"]
        self.assertIn(rule, field["description"])
        self.assertIn(rule, field["pattern"])

    def test_large_custom_payload_is_lossless(self):
        p = make_plan(tools=[CUSTOM])
        sample = "fixture\n" * 16000
        for key in ("input","code","source","patch","script","content"):
            self.assertEqual(p.call({"tool":"note","arguments":{key: sample}})["input"],sample)
        with self.assertRaises(proto.Problem):
            p.call({"tool":"note","arguments":{"input":sample,"code":"other"}})

    def test_client_function_names_do_not_shadow_builtin_tools(self):
        for name in ("exec_command","shell_command"):
            p=make_plan(tools=[dict(TOOL,name=name)])
            spec=p.start()["dynamicTools"][0]
            self.assertNotIn(spec["name"],("exec_command","shell_command"))
            self.assertEqual(p.call({"tool":spec["name"],"arguments":{}})["name"],name)
            with self.assertRaises(proto.Problem):
                p.call({"tool":name,"arguments":{}})
            self.assertTrue(p.start()["isolatedDynamicTools"])
            self.assertEqual(p.start()["environments"],[])

    def test_client_alias_collision_and_selection(self):
        names=["exec_command","vm2_client_exec_command","vm2_client_named_sample","shell_command"]
        tools=[dict(TOOL,name=n) for n in names]
        p=make_plan(tools=tools)
        exposed=[s["name"] for s in p.start()["dynamicTools"]]
        self.assertEqual(len(set(exposed)),len(names))
        self.assertEqual([p.call({"tool":t,"arguments":{}})["name"] for t in exposed],names)
        only=make_plan(tools=tools,tool_choice={"type":"function","name":"shell_command"})
        self.assertEqual(len(only.start()["dynamicTools"]),1)
        self.assertEqual(only.start()["dynamicTools"][0]["name"],exposed[-1])

    def test_native_history_uses_the_declared_alias_without_mutation(self):
        for namespace in (None,"functions"):
            prior=dict(fn_call("a"),name="exec_command")
            if namespace:
                prior.update(namespace=namespace)
            p=make_plan([USER,prior,output("a")],tools=[dict(TOOL,name="exec_command")])
            self.assertTrue(p.can_rehydrate_tool_outputs())
            p.rehydrate_as_history()
            sent=p.native_history()
            self.assertEqual(sent[1]["name"],p.start()["dynamicTools"][0]["name"])
            self.assertNotIn("namespace",sent[1])
            self.assertEqual(sent[2]["call_id"],sent[1]["call_id"])
            self.assertEqual(prior["name"],"exec_command")

    def test_desktop_namespaced_custom_tool_when_reconstructing_history(self):
        tools={"role":"developer","type":"additional_tools","tools":[
            {"type":"namespace","name":"functions","tools":[dict(CUSTOM,name="exec",format={
                "type":"grammar","syntax":"lark","definition":r"start: /[\s\S]+/"})]}]}
        prior={"type":"custom_tool_call","namespace":"functions","name":"exec","call_id":"ct","input":"example"}
        out={"type":"custom_tool_call_output","call_id":"ct","output":"result"}
        p=make_plan([tools,USER,prior,out,DEV])
        self.assertTrue(p.can_rehydrate_tool_outputs())
        wire=p.start()["dynamicTools"][0]["name"]
        item=p.call({"tool":wire,"arguments":{"code":"example"}})
        self.assertEqual((item["namespace"],item["name"],item["input"]),("functions","exec","example"))
        p.rehydrate_as_history()
        self.assertEqual(p.native_history()[1]["name"],wire)
        self.assertEqual(p.native_history()[-1]["role"],"developer")

    def test_invalid_cold_history_is_rejected_during_parse(self):
        with self.assertRaises(proto.Problem):
            make_plan([USER,dict(fn_call("a"),namespace={}),output("a")],tools=[TOOL])

    def test_additional_tools_snapshots_override_across_batches(self):
        t_v1 = dict(TOOL, name="lookup", description="v1", parameters={"type":"object","properties":{"a":{"type":"string"}}})
        t_v2 = dict(TOOL, name="lookup", description="v2", parameters={"type":"object","properties":{"b":{"type":"string"}}})
        p = make_plan([
            {"role":"developer","type":"additional_tools","tools":[t_v1]},
            {"role":"developer","type":"additional_tools","tools":[t_v2]},
            USER,
        ], tools=[t_v1])
        dyn = p.start()["dynamicTools"]
        self.assertEqual(len(dyn), 1)
        self.assertEqual(dyn[0]["description"], "v2")
        self.assertIn("b", dyn[0]["inputSchema"]["properties"])

    def test_duplicate_tool_in_single_batch_still_rejected(self):
        with self.assertRaises(proto.Problem) as ctx:
            make_plan([USER], tools=[TOOL, TOOL])
        self.assertEqual(ctx.exception.code, "duplicate_tool_name")

    def test_plan_call_uses_expected_id_prefix_per_tool_kind(self):
        p=make_plan(tools=[TOOL, dict(CUSTOM, name="exec")])
        fn_item=p.call({"tool":TOOL["name"],"arguments":{}})
        self.assertEqual(fn_item["type"],"function_call")
        self.assertTrue(fn_item["id"].startswith("fc_"))
        ct_item=p.call({"tool":"exec","arguments":{"input":"echo ok"}})
        self.assertEqual(ct_item["type"],"custom_tool_call")
        self.assertTrue(ct_item["id"].startswith("ctc_"))

    def test_native_history_strips_mismatched_tool_call_ids_without_mutation(self):
        bad_custom={"type":"custom_tool_call","id":"fc_legacy","name":"exec","call_id":"call_c1","input":"echo 1"}
        good_custom={"type":"custom_tool_call","id":"ctc_ok","name":"exec","call_id":"call_c2","input":"echo 2"}
        bad_fn={"type":"function_call","id":"ctc_legacy","name":"exec_command","call_id":"call_f1","arguments":"{}"}
        none_fn={"type":"function_call","id":None,"name":TOOL["name"],"call_id":"call_f2","arguments":"{}"}
        good_fn={"type":"function_call","id":"fc_ok","name":TOOL["name"],"call_id":"call_f3","arguments":"{}"}
        items=[
            USER,
            bad_custom, {"type":"custom_tool_call_output","call_id":"call_c1","output":"1"},
            good_custom, {"type":"custom_tool_call_output","call_id":"call_c2","output":"2"},
            bad_fn, {"type":"function_call_output","call_id":"call_f1","output":"3"},
            none_fn, {"type":"function_call_output","call_id":"call_f2","output":"4"},
            good_fn, {"type":"function_call_output","call_id":"call_f3","output":"5"},
            {"type":"message","role":"user","content":"continue"},
        ]
        p=make_plan(items, tools=[dict(CUSTOM, name="exec"), dict(TOOL, name="exec_command"), TOOL])
        sent=p.native_history()
        sent_by_call={x["call_id"]:x for x in sent if x.get("type") in ("custom_tool_call","function_call")}
        self.assertNotIn("id", sent_by_call["call_c1"])
        self.assertEqual(sent_by_call["call_c2"]["id"], "ctc_ok")
        self.assertNotIn("id", sent_by_call["call_f1"])
        self.assertEqual(sent_by_call["call_f1"]["name"], p.start()["dynamicTools"][1]["name"])
        self.assertNotIn("id", sent_by_call["call_f2"])
        self.assertEqual(sent_by_call["call_f3"]["id"], "fc_ok")
        # Caller dicts must remain untouched.
        self.assertEqual(bad_custom["id"], "fc_legacy")
        self.assertEqual(bad_fn["id"], "ctc_legacy")
        self.assertEqual(bad_fn["name"], "exec_command")
        self.assertIsNone(none_fn["id"])


class Streaming(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = slots.SlotPool("offline-fixture")
        self.app = self.pool.rpc = FakeApp(self.pool)
        self.req = SimpleNamespace(transport=SimpleNamespace(is_closing=lambda: False))
        self.number = 0
        capture = patch.object(responses.web, "StreamResponse", MemoryStream)
        capture.start()
        self.addCleanup(capture.stop)
        self.addAsyncCleanup(self.pool.shutdown)

    async def run_request(self, batch, items="sample", **options):
        self.number += 1
        self.app.batches.append(batch)
        packet = envelope(items, **options)
        return await asyncio.wait_for(self.pool.dispatch(self.req, str(self.number), packet), 2.0)

    async def test_spent_result_rejects_delta_replay_but_recovers_self_contained_history(self):
        first=await self.run_request([call(),event('rawResponse/completed',responseId='r1')],tools=[TOOL])
        item,=first.terminal()['output']
        key=item['call_id']
        history=[USER,item,output(key)]
        good=await self.run_request([message(),finished()],[output(key)],
                                    previous_response_id=first.terminal()['id'])
        self.assertEqual(good.terminal()['status'],'completed')
        self.assertEqual(len(self.app.responses),1)
        for bad_replay in ([output(key)], [USER, dict(item, type='custom_tool_call'), output(key)]):
            dup=await self.pool.dispatch(self.req,'bad-retry',envelope(bad_replay,tools=[TOOL]))
            self.assertEqual(dup.status,409)
            self.assertIn(b'native_continuation_expired_or_wrong_slot',dup.body)
        self.assertEqual(self.app.thread,1)
        self.assertFalse(self.pool.counters['history_recovered'])
        self.assertEqual(self.pool.counters['duplicate_history_results'],2)
        for idx, replay in enumerate((history,history+[DEV],[USER,item,dict(output(key),output='changed')]), 1):
            rec=await self.run_request([message(),finished()],replay,tools=[TOOL])
            self.assertEqual(rec.terminal()['status'],'completed')
            self.assertEqual(self.pool.counters['history_recovered'],idx)
        self.assertEqual(self.app.thread,4)
        self.assertEqual(len(self.app.responses),1)
        self.assertEqual(self.pool.counters['duplicate_history_results'],5)
        self.assertFalse(self.pool.inflight_results)
        self.assertTrue(all(isinstance(k,bytes) and len(k)==32 for k in self.pool.completed_results))
        new=await self.run_request([message(),finished()],history+[USER])
        self.assertEqual(new.terminal()['status'],'completed')

    async def test_completed_history_and_compaction_rehydrate_without_driving_retired_callback(self):
        cid=proto.uid('call_')
        history=[USER,fn_call(cid),output(cid)]
        good=await self.run_request([message(),finished()],history,tools=[TOOL])
        self.assertEqual(good.terminal()['status'],'completed')
        rec=await self.run_request([message(),finished()],history,tools=[TOOL])
        self.assertEqual(rec.terminal()['status'],'completed')
        self.assertEqual(self.pool.counters['history_recovered'],2)
        delta_dup=await self.pool.dispatch(self.req,'delta-again',envelope([output(cid)]))
        self.assertEqual(delta_dup.status,409)
        first=await self.run_request([call(),event('rawResponse/completed',responseId='r2')],tools=[TOOL])
        item,=first.terminal()['output']
        history=[USER,item,output(item['call_id'])]
        await self.run_request([message(),finished()],history+[USER])
        delta_after_compact=await self.pool.dispatch(self.req,'delta-replay',envelope([output(item['call_id'])]))
        self.assertEqual(delta_after_compact.status,409)
        rec_after_compact=await self.run_request([message(),finished()],history,tools=[TOOL])
        self.assertEqual(rec_after_compact.terminal()['status'],'completed')
        self.assertFalse(self.app.responses)
        self.assertFalse(self.pool.calls)
        self.assertEqual(self.pool.counters['tool_results_in_history'],1)

    async def test_inflight_history_is_reserved_but_cancelled_history_can_recover(self):
        key=proto.uid('call_')
        history=[USER,fn_call(key),output(key)]
        payload=envelope(history,tools=[TOOL])
        payload['session']={}
        payload['headers']={'x-vm2-native-owner':'fixture-owner'}
        gate=asyncio.Event()
        async def wait_for_reply(*args):
            gate.set()
            await asyncio.Future()
        self.app.batches.append([])
        with patch.object(self.pool,'run_turn',wait_for_reply):
            task=asyncio.create_task(self.pool.dispatch(self.req,'cold',payload))
            try:
                await asyncio.wait_for(gate.wait(),1)
                self.assertEqual(len(self.pool.inflight_results),1)
                other=await self.pool.dispatch(self.req,'second',payload)
                self.assertEqual(other.status,409)
                self.assertIn(b'session_busy',other.body)
                self.assertEqual(self.app.thread,1)
            finally:
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
        self.assertFalse(self.pool.inflight_results or self.pool.completed_results)
        self.app.batches.append([message(),finished()])
        restored=await self.pool.dispatch(self.req,'restore',payload)
        self.assertEqual(restored.terminal()['status'],'completed')
        self.assertEqual(self.app.thread,2)

    async def test_completed_result_cache_is_scoped_bounded_and_expires(self):
        public=[proto.uid('call_') for _ in range(3)]
        keys=self.pool.callback_keys('owner-a',public)
        self.assertEqual(len(keys),3)
        self.assertFalse(set(keys)&set(self.pool.callback_keys('owner-b',public)))
        self.assertFalse(self.pool.callback_keys('owner-a',['lookup','user-assigned']))
        with patch.object(slots,'MAX_COMPLETED_RESULTS',2),patch.object(slots,'PENDING_TOOL_TTL_SEC',0.1):
            self.pool.remember_results(keys)
            self.assertEqual(list(self.pool.completed_results),list(keys[1:]))
            await asyncio.sleep(.13)
            self.pool.remember_results(())
            self.assertFalse(self.pool.completed_results)

    async def test_successful_stream_has_exactly_one_terminal(self):
        stream = await self.run_request([message(), tokens(1), finished()])
        self.assertTrue(stream.ended)
        self.assertEqual(stream.terminal()["status"], "completed")
        self.assertEqual(stream.terminal()["usage"]["total_tokens"], 5)
        self.assertEqual([e["sequence_number"] for e in stream.events], list(range(len(stream.events))))
        self.assertEqual(sum(e["type"] in ("response.completed", "response.failed") for e in stream.events), 1)

    async def test_inline_tool_result_before_new_user_retires_waiting_callback(self):
        first=await self.run_request([call(),event('rawResponse/completed',responseId='a')],tools=[TOOL])
        item,=first.terminal()['output']
        cid=item['call_id']
        self.assertIn(cid,self.pool.calls)
        summary=await self.run_request([message(),finished()],[USER,item,output(cid),USER],tools=[])
        self.assertEqual(summary.terminal()['status'],'completed')
        self.assertEqual(self.app.thread,2)
        self.assertFalse(self.app.responses,'an injected history must not trigger another upstream turn')
        self.assertEqual(len(self.pool.calls),0,'the answered callback still consumes a pending slot')
        self.assertEqual(self.pool.counters['tool_results_in_history'],1)
        self.assertEqual(self.pool.counters['tool_results'],0)


    async def test_inline_multi_output_custom_tool_retires_waiting_callback(self):
        first = await self.run_request([call("note", {"input": "x"}, 100), event("rawResponse/completed", responseId="mc1")], tools=[CUSTOM])
        item, = first.terminal()["output"]
        cid = item["call_id"]
        self.assertIn(cid, self.pool.calls)
        history = [
            USER,
            item,
            {"type": "custom_tool_call_output", "call_id": cid, "output": [{"type": "input_text", "text": "p1"}]},
            {"type": "custom_tool_call_output", "call_id": cid, "name": "note", "output": "p2"},
            USER,
        ]
        summary = await self.run_request([message(), finished()], history, tools=[])
        self.assertEqual(summary.terminal()["status"], "completed")
        self.assertEqual(len(self.pool.calls), 0)
        self.assertEqual(self.pool.counters["tool_results_in_history"], 1)

    async def test_inline_history_cleanup_is_bound_typed_and_requires_success(self):
        first=await self.run_request([call(),event('rawResponse/completed',responseId='a')],tools=[TOOL])
        r=first.terminal()
        item,=r['output']
        cid=item['call_id']
        ctx=self.pool.calls[cid]
        valid=[USER,item,output(cid),USER]
        def matches(history,**fields):
            p=make_plan(history)
            for k,v in fields.items():
                setattr(p,k,v)
            return self.pool.answered_in_history(p,self.app.epoch)
        self.assertEqual(matches(valid),[(ctx,r['id'])])
        for changes in [dict(sid='other'),dict(owner='other'),dict(owner=''),dict(model='other'),
                        dict(prev='other'),dict(probe=True)]:
            self.assertEqual(matches(valid,**changes),[])
        for seq in [[item],[output(cid)],[output(cid),item],[item,item,output(cid)],
                    [item,output(cid),output(cid)], [item,dict(output(cid),output=None)],
                    [dict(item,name='other'),output(cid)],[dict(item,namespace='other'),output(cid)],
                    [item,dict(output(cid),type='custom_tool_call_output')]]:
            self.assertEqual(matches([USER,*seq,USER]),[])
        self.assertFalse(self.pool.answered_in_history(make_plan(valid),self.app.epoch+1))
        failed=await self.run_request([event('turn/completed',turn={'status':'failed'})],valid)
        self.assertEqual(failed.status,502)
        self.assertIn(b'native_turn_failed',failed.body)
        self.assertIn(cid,self.pool.calls)
        self.assertFalse(self.pool.counters['tool_results_in_history'])
        old=matches(valid)
        self.pool.unbind(ctx)
        self.pool.save(ctx,'next-response')
        self.pool.retire_answered(old)
        self.assertIs(self.pool.calls[cid],ctx)
        self.assertIs(self.pool.saved['next-response'],ctx)

    async def test_compaction_can_replace_an_answered_turn_at_the_pending_limit(self):
        with patch.object(slots,'MAX_PENDING_TOOL_TURNS',1):
            first=await self.run_request([call(),event('rawResponse/completed',responseId='a')],tools=[TOOL])
            item,=first.terminal()['output']
            valid=[USER,item,output(item['call_id']),USER]
            blocked=await self.pool.dispatch(self.req,'unrelated',envelope('other'))
            self.assertEqual(blocked.status,503)
            self.assertEqual(self.app.thread,1)
            failed=await self.run_request([event('turn/completed',turn={'status':'failed'})],valid)
            self.assertEqual(failed.status,502)
            self.assertIn(b'native_turn_failed',failed.body)
            self.assertIn(item['call_id'],self.pool.calls)
            result=await self.run_request([message(),finished()],valid)
            self.assertEqual(result.terminal()['status'],'completed')
            self.assertEqual(self.pool.counters['tool_results_in_history'],1)
            self.assertFalse(self.pool.calls)
            self.assertEqual(self.app.thread,3)

    async def test_compaction_reserves_only_matching_callbacks_and_releases_on_cancel(self):
        first=await self.run_request([call(),event('rawResponse/completed',responseId='a')],tools=[TOOL])
        item,=first.terminal()['output']
        cid=item['call_id']
        ctx=self.pool.calls[cid]
        ctx.plan.sid=''
        def packet(seq):
            payload=envelope(seq)
            payload['session']={}
            payload['headers']={'x-vm2-native-owner':ctx.plan.owner}
            return payload
        full=packet([USER,item,output(cid),USER])
        started=asyncio.Event()
        async def wait_for_reply(*args):
            started.set()
            await asyncio.Future()
        self.app.batches.append([])
        with patch.object(self.pool,'run_turn',wait_for_reply):
            task=asyncio.create_task(self.pool.dispatch(self.req,'summary',full))
            try:
                await asyncio.wait_for(started.wait(),1)
                for packet2 in (packet([output(cid)]),packet([USER,item,output(cid),USER])):
                    other=await asyncio.wait_for(self.pool.dispatch(self.req,'other',packet2),.3)
                    self.assertEqual(other.status,409)
                self.assertIn(cid,self.pool.calls)
            finally:
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
        self.assertIs(self.pool.calls[cid],ctx)
        self.assertFalse(self.pool.counters['tool_results_in_history'])
        self.assertFalse(self.app.responses)
        self.app.thread,self.app.turn=int(ctx.id),int(ctx.turn)
        self.app.batches.append([message(),finished()])
        done=await self.pool.dispatch(self.req,'resume',packet([output(cid)]))
        self.assertEqual(done.terminal()['status'],'completed')
        self.assertEqual(len(self.app.responses),1)

    async def test_compaction_does_not_close_other_turns_or_partial_parallel_sets(self):
        one=await self.run_request([call(index=21),call(index=22),event('rawResponse/completed',responseId='one')],
                                    tools=[TOOL],parallel_tool_calls=True)
        a,b=one.terminal()['output']
        two=await self.run_request([call('note',{'input':'ok'},23),event('rawResponse/completed',responseId='two')],
                                    tools=[CUSTOM])
        c,=two.terminal()['output']
        self.assertEqual(len(self.pool.calls),3)
        part=[USER,a,b,output(b['call_id'])]
        self.assertFalse(self.pool.answered_in_history(make_plan(part+[USER]),self.app.epoch))
        await self.run_request([message(),finished()],part+[output(a['call_id']),USER])
        self.assertEqual(list(self.pool.calls),[c['call_id']])
        self.assertEqual(self.pool.counters['tool_results_in_history'],2)
        # FakeApp publishes into one selected channel. Resume the surviving
        # thread, not the newer, independently injected summary thread.
        other=self.pool.calls[c['call_id']]
        self.assertIn(other.id,self.app.channels)
        self.app.thread,self.app.turn=int(other.id),int(other.turn)
        complete=await self.run_request([message(),finished()],[dict(type='custom_tool_call_output',
            call_id=c['call_id'],output='ok')],previous_response_id=two.terminal()['id'],tools=[CUSTOM])
        self.assertEqual(complete.terminal()['status'],'completed')
        self.assertEqual(self.pool.counters['tool_results'],1)
        self.assertEqual(len(self.app.responses),1)
        self.assertFalse(self.pool.calls)

    async def test_custom_tool_output_forwards_input_audio_content_items(self):
        wav_uri = "data:audio/wav;base64,UklGRg=="
        first = await self.run_request([call("note", {"input": "listen"}, 81)], tools=[CUSTOM])
        tool_item = next(o for o in first.terminal()["output"] if o["type"] == "custom_tool_call")
        complete = await self.run_request(
            [message(), finished()],
            [{"type": "custom_tool_call_output", "call_id": tool_item["call_id"], "output": [
                {"type": "input_text", "text": "clip ready"},
                {"type": "input_audio", "audio_url": wav_uri},
            ]}],
            previous_response_id=first.terminal()["id"],
            tools=[CUSTOM],
        )
        self.assertEqual(complete.terminal()["status"], "completed")
        self.assertEqual(len(self.app.responses), 1)
        _, reply_body = self.app.responses[0]
        self.assertEqual(reply_body, {
            "success": True,
            "contentItems": [
                {"type": "inputText", "text": "clip ready"},
                {"type": "inputAudio", "audioUrl": wav_uri},
            ],
        })

    async def test_agent_incremental_previous_response_without_fake_user(self):
        first = await self.run_request([message(),finished()])
        second = await self.run_request([message(),finished()], [MAIL,DEV],
                                        previous_response_id=first.terminal()["id"])
        self.assertEqual(second.terminal()["status"],"completed")
        self.assertEqual(self.app.thread,1)
        injections=[p["items"] for k,p in self.app.requests if k=="thread/inject_items"]
        self.assertEqual(injections[0][0],MAIL)
        self.assertEqual(self.app.requests[-1][1]["input"],[])

    async def test_open_thread_injects_history_before_registering_channel(self):
        seen_during_inject = []
        orig_request = self.app.request
        async def spy_request(method, params, **kwargs):
            if method == "thread/inject_items":
                seen_during_inject.append(params["threadId"] in self.app.channels)
            return await orig_request(method, params, **kwargs)
        self.app.request = spy_request
        stream = await self.run_request([message(), finished()], [USER, ASSISTANT, USER])
        self.assertEqual(stream.terminal()["status"], "completed")
        self.assertEqual(seen_during_inject, [False])

        # If history injection fails, unsubscribe is sent and no channel leaks.
        async def fail_inject(method, params, **kwargs):
            if method == "thread/inject_items":
                raise proto.Problem("inject_failed", 502)
            return await orig_request(method, params, **kwargs)
        self.app.request = fail_inject
        before_channels = set(self.app.channels)
        before_req = len(self.app.requests)
        with self.assertRaises(proto.Problem) as ctx:
            await self.pool.open_thread(make_plan([USER, ASSISTANT, USER]), self.app.epoch)
        self.assertEqual(ctx.exception.code, "inject_failed")
        self.assertEqual(set(self.app.channels), before_channels)
        self.assertTrue(any(m == "thread/unsubscribe" for m, _ in self.app.requests[before_req:]))

    async def test_rpc_reader_drops_unused_large_echoed_items_without_overflow(self):
        import json as _json
        import native_rpc as nr
        rpc = nr.NativeRPC("vm-test", lambda: ("acct", "tok"), ["true"])
        q = rpc.channel("t1")
        big = "A" * (6 * 1024 * 1024)
        lines = [
            {"method": "rawResponseItem/completed", "params": {"threadId": "t1", "item": {"type": "function_call_output", "call_id": "c1", "output": big}}},
            {"method": "rawResponseItem/completed", "params": {"threadId": "t1", "item": {"type": "custom_tool_call_output", "call_id": "c2", "output": big}}},
            {"method": "rawResponseItem/completed", "params": {"threadId": "t1", "item": {"type": "message", "role": "user", "content": big}}},
            {"method": "item/started", "params": {"threadId": "t1", "item": {"type": "userMessage", "id": "u1", "content": big}}},
            {"method": "item/completed", "params": {"threadId": "t1", "item": {"type": "userMessage", "id": "u1", "content": big}}},
            {"method": "item/started", "params": {"threadId": "t1", "item": {"type": "dynamicToolCall", "id": "d1", "content": big}}},
            {"method": "item/completed", "params": {"threadId": "t1", "item": {"type": "dynamicToolCall", "id": "d1", "content": big}}},
            {"method": "rawResponseItem/completed", "params": {"threadId": "t1", "item": {"type": "reasoning", "id": "r1"}}},
            {"method": "rawResponseItem/completed", "params": {"threadId": "t1", "item": {"type": "function_call", "call_id": "c3", "name": "f", "arguments": "{}"}}},
            {"method": "item/completed", "params": {"threadId": "t1", "item": {"type": "commandExecution", "id": "cmd1"}}},
            {"method": "item/completed", "params": {"threadId": "t1", "item": {"type": "agentMessage", "id": "m1", "text": "ok"}}},
            {"method": "turn/completed", "params": {"threadId": "t1", "turn": {"id": "turn1", "status": "completed"}}},
        ]
        reader = asyncio.StreamReader(limit=128 * 1024 * 1024)
        for obj in lines:
            reader.feed_data((_json.dumps(obj) + "\n").encode("utf-8"))
        reader.feed_eof()
        class FakeProc:
            stdout = reader
        rpc.process = FakeProc()
        await rpc.read(rpc.process)
        self.assertEqual(rpc.queue_overflows, 0)
        delivered = []
        while not q.empty():
            ev = q.get_nowait()
            if isinstance(ev, proto.Problem):
                break
            delivered.append((ev.get("method"), ((ev.get("params") or {}).get("item") or {}).get("type")))
        self.assertEqual(delivered, [
            ("rawResponseItem/completed", "reasoning"),
            ("rawResponseItem/completed", "function_call"),
            ("item/completed", "commandExecution"),
            ("item/completed", "agentMessage"),
            ("turn/completed", None),
        ])

    async def test_custom_correction_within_one_native_turn(self):
        invalid = call("note", {"input":"secret1", "code":"secret2"}, 71)
        self.app.batches.append([invalid])
        stream = await self.run_request([call("note",{"input":"correct"},72)],tools=[CUSTOM],tool_choice="required")
        self.assertEqual(stream.terminal()["status"], "completed")
        self.assertEqual(len(self.app.responses),1)
        self.assertFalse(self.app.responses[0][1]["success"])
        self.assertNotIn("secret",str(self.app.responses)+str(stream.events)+str(self.pool.last_error))
        obj, = stream.terminal()["output"]
        self.assertEqual(obj["input"], "correct")
        final=await self.run_request([message(),finished()],
            [{"type":"custom_tool_call_output","call_id":obj["call_id"],"output":"ok"}])
        self.assertEqual(final.terminal()["status"],"completed")
        self.assertEqual([k for k,_ in self.app.responses],[71,72])
        self.assertEqual((self.app.thread,self.app.turn),(1,1))
        self.assertEqual(self.pool.counters["tool_calls"],1)

    async def test_custom_correction_recovers_after_client_result_but_is_bounded(self):
        self.assertEqual(slots.MAX_CUSTOM_CORRECTIONS_PER_TURN,4)
        items = "sample"
        for i in range(4):
            self.app.batches.append([call("note", {"x":"bad"}, 100+i*2)])
            stream = await self.run_request([call("note", {"input":str(i)}, 101+i*2)],items,tools=[CUSTOM])
            obj, = stream.terminal()["output"]
            self.assertEqual(obj["input"],str(i))
            items = [{"type":"custom_tool_call_output","call_id":obj["call_id"],"output":"ok"}]
        last = await self.run_request([call("note", {"x":"bad"},108)],items,tools=[CUSTOM])
        self.assertEqual(last.terminal()["status"],"failed")
        self.assertEqual(last.terminal()["error"]["code"],"missing_custom_input")
        self.assertEqual([key for key,_ in self.app.responses],list(range(100,108)))
        self.assertEqual(self.pool.counters["custom_corrections"],4)
        self.assertEqual(self.pool.counters["tool_results"],4)
        self.assertEqual((self.app.thread,self.app.turn),(1,1))
        self.assertFalse(self.pool.calls)

    async def test_custom_correction_has_one_retry_and_no_fabricated_success(self):
        self.app.batches.append([call("note", {"x":"wrong"}, 30)])
        stream=await self.run_request([call("note", {"x":"again"},31)],tools=[CUSTOM])
        self.assertEqual([k for k,_ in self.app.responses],[30])
        self.assertEqual(stream.terminal()["status"],"failed")
        self.assertEqual(stream.terminal()["output"],[])
        self.assertFalse(self.pool.calls)

    async def test_idle_watchdog_is_not_reset_by_heartbeats(self):
        with patch.object(slots,"STREAM_IDLE_SECONDS",.48), patch.object(slots,"KEEPALIVE_SECONDS",.08):
            stream=await self.run_request([])
        self.assertGreaterEqual(sum(e["type"]=="response.keepalive" for e in stream.events),4)
        self.assertEqual(stream.terminal()["error"]["code"],"native_turn_idle_timeout")
        self.assertFalse(self.pool.active or self.pool.calls)
        self.assertIn("turn/interrupt",[k for k,_ in self.app.requests])

    async def test_stalled_local_reader_frees_worker_and_interrupts_turn(self):
        async def stall(stream,data):
            await asyncio.Event().wait()
        closed=[]
        self.req.transport.close=lambda:closed.append(True)
        with patch.object(responses,'STREAM_WRITE_SECONDS',.025), patch.object(MemoryStream,'write',stall):
            await self.run_request([message(),finished()])
        self.assertEqual(closed,[True])
        self.assertEqual(self.pool.counters['native_stream_write_timeout'],1)
        self.assertFalse(self.pool.active or self.pool.calls)
        self.assertIn('turn/interrupt',[k for k,_ in self.app.requests])
        self.assertEqual((await self.run_request([message(),finished()])).terminal()['status'],'completed')

    async def test_real_progress_extends_idle_but_not_absolute_limit(self):
        async def trial(absolute):
            with patch.object(slots,"STREAM_IDLE_SECONDS",.17), patch.object(slots,"TURN_LIMIT_SECONDS",absolute):
                task=asyncio.create_task(self.run_request([]))
                for i in range(4):
                    await asyncio.sleep(.065)
                    if task.done():
                        break
                    self.app.batches.append([event("item/agentMessage/delta",itemId="msg",delta="a")])
                    self.app.publish()
                if not task.done():
                    self.app.batches.append([message("aaaa"),finished()])
                    self.app.publish()
                return (await task).terminal()
        self.assertEqual((await trial(1))["status"], "completed")
        self.assertEqual((await trial(.21))["error"]["code"], "native_turn_timeout")
        self.assertFalse(self.pool.active)


    async def test_stream_error_has_no_success_terminal(self):
        stream = await self.run_request([event("error", error={"code": "fixture_failure"})])
        self.assertEqual(stream.status, 502)
        self.assertIn(b"native_turn_failed", stream.body)
        self.assertFalse(self.pool.active)

    async def test_new_turn_honors_new_required_choice(self):
        first = await self.run_request([message(), finished()], tools=[TOOL], tool_choice="auto")
        second = await self.run_request([message(), finished()], tools=[TOOL], tool_choice="required",
                                        previous_response_id=first.terminal()["id"])
        if not isinstance(second, MemoryStream):
            self.assertIn(second.status, (400, 409, 422))
        else:
            self.assertEqual(second.terminal()["status"], "failed", "no tool was called in required turn")

    async def test_new_turn_releases_previous_required_choice(self):
        first = await self.run_request([call()], tools=[TOOL], tool_choice="required", parallel_tool_calls=False)
        cid = first.terminal()["output"][0]["call_id"]
        reply = await self.run_request([message(), finished()], [output(cid)], tools=[TOOL])
        self.assertEqual(reply.terminal()["status"], "completed")
        second = await self.run_request([message(), finished()], tools=[TOOL], tool_choice="auto",
                                        previous_response_id=reply.terminal()["id"])
        if isinstance(second, MemoryStream):
            self.assertEqual(second.terminal()["status"], "completed")
        else:
            self.assertEqual(second.status, 409)

    async def test_new_turn_honors_serial_tool_setting(self):
        first = await self.run_request([message(), finished()], tools=[TOOL], parallel_tool_calls=True)
        second = await self.run_request([call(index=1), call(index=2)], tools=[TOOL],
                                        previous_response_id=first.terminal()["id"], parallel_tool_calls=False)
        if not isinstance(second, MemoryStream):
            self.assertIn(second.status, (400, 409, 422))
            return
        self.assertFalse(second.terminal()["parallel_tool_calls"])
        self.assertEqual(len(second.terminal()["output"]), 1)

    async def test_failed_search_cannot_be_reported_completed(self):
        stream = await self.run_request([
            event("item/started", item={"type": "webSearch", "id": "w"}),
            event("rawResponseItem/completed", item={"type": "web_search_call", "id": "w", "status": "failed"}),
            message(), finished()], tools=[{"type": "web_search"}])
        searches = [o for o in stream.terminal()["output"] if o["type"] == "web_search_call"]
        self.assertFalse(any(o.get("status") == "completed" for o in searches))
        self.assertNotIn("response.web_search_call.completed", [e["type"] for e in stream.events])

    async def test_search_without_end_event_is_not_success(self):
        stream = await self.run_request([event("item/started", item={"type": "webSearch", "id": "w"}),
                                         message(), finished()], tools=[{"type": "web_search"}])
        self.assertNotIn("response.web_search_call.completed", [e["type"] for e in stream.events])

    async def test_summary_delta_survives_missing_final_summary(self):
        stream = await self.run_request([
            event("item/started", item={"type": "reasoning", "id": "r"}),
            event("item/reasoning/summaryTextDelta", itemId="r", summaryIndex=0, delta="example"),
            event("rawResponseItem/completed", item={"type": "reasoning", "id": "r", "content": None}),
            message(), finished()])
        summary = next(x for x in stream.terminal()["output"] if x["type"] == "reasoning")
        self.assertNotIn("content", summary)
        self.assertEqual(summary["summary"], [{"type": "summary_text", "text": "example"}])

    async def test_late_usage_is_counted_once_when_thread_continues(self):
        first = await self.run_request([call(), tokens(1)], tools=[TOOL], parallel_tool_calls=False)
        cid = first.terminal()["output"][0]["call_id"]
        last = await self.run_request([message(), tokens(2), finished()], [output(cid)], tools=[TOOL])
        self.assertEqual(sum((x.terminal()["usage"] or {}).get("total_tokens", 0) for x in [first, last]), 10)
        self.assertEqual(len(self.app.responses), 1)
        self.assertFalse(self.pool.calls)

    async def test_final_turn_usage_before_completion(self):
        result = await self.run_request([message(), tokens(3), finished()])
        self.assertEqual(result.terminal()["usage"]["total_tokens"], 15)
        self.assertFalse(self.pool.active)

    async def test_disconnected_generation_does_not_hold_all_tool_capacity(self):
        # Only stale, previously interrupted work is present. All inputs are synthetic.
        for i in range(7):
            plan = make_plan(tools=[TOOL])
            ctx = slots.Thread(self.app, "old-thread-" + str(i), plan, 1)
            ctx.pending["old-tool-" + str(i)] = i
            self.pool.save(ctx, "old-response-" + str(i))
        self.app.epoch = 2
        self.app.channels.clear()
        result = await self.run_request([message(), finished()])
        self.assertEqual(result.status, 200, "stale pending turns consumed the new generation's capacity")

    async def test_validation_marker_only_for_local_parse_errors(self):
        bad = await self.pool.dispatch(self.req, "bad", envelope([USER, fn_call("a")], tools=[TOOL]))
        self.assertEqual(bad.status, 400)
        self.assertEqual(bad.headers.get("x-vm2-native-validation"), "last_item_must_be_user_or_tool_output")
        self.assertEqual(bad.headers["x-kin-upstream-sent"], "0")
        self.assertFalse(self.app.requests)
        for sent in (False, True):
            self.assertNotIn("x-vm2-native-validation", proto.Problem("invalid_tools").response(sent).headers)
        self.assertNotIn("x-vm2-native-validation", proto.Problem("invalid_tools").response(True, validation=True).headers)
        good = await self.run_request([message(),finished()])
        self.assertEqual(good.terminal()["status"], "completed")

    async def test_model_change_is_separate_from_health_and_next_turn(self):
        self.assertTrue(hasattr(self.pool,"last_reroute"),"explicit route observation is unavailable")
        first = await self.run_request([event("model/rerouted", fromModel="fixture-model",toModel="model-b",
                                         reason="sample-field-not-for-public-view"), message(), finished()])
        self.assertEqual(first.terminal()["model"], "model-b")
        self.assertEqual(self.pool.last_reroute["to_model"],"model-b")
        self.assertNotIn("sample-field", json.dumps(self.pool.observation))
        second = await self.run_request([message(), finished()], previous_response_id=first.terminal()["id"])
        self.assertEqual(second.terminal()["model"], "fixture-model")
        self.assertFalse(self.pool.observation["rerouted"])
        self.assertEqual(self.pool.last_reroute["to_model"], "model-b")
        self.app.epoch += 1
        await self.run_request([message(), finished()])
        self.assertIsNone(self.pool.last_reroute)

    async def test_callback_inherits_model_but_does_not_repeat_reroute(self):
        r=await self.run_request([event('model/rerouted',toModel='model-b'),call(),
                                  event('rawResponse/completed',responseId='r1')],
                                 tools=[TOOL],parallel_tool_calls=False)
        seen=self.pool.last_reroute.copy()
        self.assertTrue(self.pool.observation['rerouted'])
        follow=await self.run_request([message(),event('rawResponse/completed',responseId='r2'),finished()],
                                      [output(r.terminal()['output'][0]['call_id'])],tools=[TOOL])
        self.assertEqual(follow.terminal()['model'],'model-b')
        self.assertFalse(self.pool.observation['rerouted'])
        self.assertTrue(self.pool.observation['inherited_route'])
        self.assertEqual(self.pool.last_reroute,seen)
        self.assertEqual(self.pool.counters['model_rerouted'],1)
        self.assertTrue(self.pool.sample_window()[-1]['inherited_route'])
        await self.run_request([message(),finished()],previous_response_id=follow.terminal()['id'])
        self.assertFalse(self.pool.observation['inherited_route'])

    def bound_rpc(self):
        rpc=slots.SlotPool('offline').rpc
        rpc.epoch=1
        rpc.ready=rpc.authenticated=True
        rpc.account='fixture'
        rpc.generation=b'g1'
        owner='openai:'+hashlib.sha256(b'fixture').hexdigest()
        packet=dict(envelope(),headers={'x-vm2-quota-owner':owner})
        return rpc,packet

    async def test_quota_change_is_claimed_once_and_windows_are_independent(self):
        rpc,packet=self.bound_rpc()
        now=1_800_000_000
        short=dict(windowDurationMins=300,usedPercent=12.5,resetsAt=now+350,extra='secret')
        long=dict(windowDurationMins=10080,usedPercent=72,resetsAt=now+12000)
        with patch.object(slots.time,'time',return_value=now) as clock:
            rpc.observe_rate_limits(dict(limitId='codex',primary=long))
            a,b=(responses.Reply(self.req,proto.Plan(packet)) for _ in range(2))
            for handle in (a,b):
                handle.watch_quota(rpc,1)
                handle.accepted=True
                self.assertFalse(handle.take_quota())
            rpc.observe_rate_limits(dict(limitId='codex',secondary=short))
            await asyncio.gather(a.keepalive(),b.keepalive())
            data=[v for r in (a,b) for v in r.response.events if v['type']=='codex.rate_limits']
            self.assertEqual(data,[dict(type='codex.rate_limits',sequence_number=2,limit_id='codex',
                                        rate_limits=dict(primary=dict(used_percent=12.5,window_minutes=300,reset_at=now+350)))])
            self.assertNotIn('secret',json.dumps(data))
            clock.return_value+=10
            rpc.observe_rate_limits(dict(limitId='codex',primary=long))
            await b.keepalive()
            self.assertEqual(b.response.events[-2]['rate_limits'],dict(secondary=dict(used_percent=72,window_minutes=10080,reset_at=now+12000)))
            self.assertEqual(rpc.quota_view()['5h']['at_ms'],now*1000)
            for handle in (a,b):
                self.assertEqual([e['sequence_number'] for e in handle.response.events],list(range(handle.seq)))
                self.assertFalse(handle.take_quota())

    async def test_quota_owner_epoch_credential_and_freshness_must_match(self):
        rpc,packet=self.bound_rpc()
        now=1_800_000_000
        w=dict(windowDurationMins=300,usedPercent=15,resetsAt=now+200)
        def handle(p=packet,epoch=1):
            r=responses.Reply(self.req,proto.Plan(p))
            r.watch_quota(rpc,epoch)
            return r
        def offer():
            rpc.observe_rate_limits(dict(limitId='codex',primary=w))
        with patch.object(slots.time,'time',return_value=now) as clock:
            wrong=[handle(dict(packet,headers={'x-vm2-quota-owner':key})) for key in (None,'bad','openai:'+'a'*64)]
            wrong.extend([handle(epoch=2),handle(envelope(headers=packet['headers']))])
            old=handle()
            offer()
            for r in wrong:
                self.assertFalse(r.take_quota())
            rpc.epoch+=1
            self.assertFalse(old.take_quota())
            rpc.epoch=1
            rpc.generation=b'g2'
            self.assertFalse(old.take_quota())
            fresh=handle()
            self.assertFalse(fresh.take_quota())
            offer()
            self.assertFalse(old.take_quota())
            rpc.account='other'
            self.assertFalse(fresh.take_quota())
            rpc.account='fixture'
            self.assertTrue(fresh.take_quota())
            offer()
            clock.return_value+=21
            self.assertFalse(fresh.take_quota())
            offer()
            clock.return_value+=20
            self.assertTrue(fresh.take_quota())
            clock.return_value=now+199
            offer()
            clock.return_value+=1
            self.assertFalse(fresh.take_quota())

    async def test_real_usage_can_replace_rolling_zero_with_earlier_reset(self):
        rpc,packet=self.bound_rpc()
        now=1_800_000_000
        w=dict(windowDurationMins=300,usedPercent=0,resetsAt=now+18000)
        with patch.object(slots.time,'time',return_value=now) as clock:
            rpc.observe_rate_limits(dict(limitId='codex',primary=w))
            r=responses.Reply(self.req,proto.Plan(dict(packet,stream=False)))
            r.watch_quota(rpc,1)
            clock.return_value+=1
            rpc.observe_rate_limits(dict(limitId='codex',primary=dict(w,usedPercent=13,resetsAt=now+420)))
            await r.message(dict(type='agentMessage',text='ok',id='id'))
            done=await r.complete(None)
            self.assertEqual(done.headers['x-codex-primary-used-percent'],'13')
            self.assertEqual(done.headers['x-codex-primary-reset-at'],str(now+420))
            self.assertNotIn('x-codex-secondary-reset-at',done.headers)
            self.assertNotIn(b'quota',done.body)
            rpc.observe_rate_limits(dict(limitId='codex',primary=dict(w,usedPercent=11,resetsAt=now+421)))
            self.assertFalse(r.take_quota())
            self.assertEqual(rpc.quota_view()['5h']['used_percent'],13)

    async def test_early_limit_propagates_429_retry_and_no_replay(self):
        error=dict(codexErrorInfo='usageLimitExceeded',retryAfterSeconds=97)
        reply=await self.run_request([event('thread/tokenUsage/updated'),event('error',willRetry=False,error=error)])
        self.assertEqual(reply.status,429)
        self.assertEqual(reply.headers['Retry-After'],'97')
        self.assertEqual(reply.headers['x-should-failover'],'false')
        self.assertEqual(reply.headers['x-kin-upstream-sent'],'1')
        self.assertEqual(json.loads(reply.body)['error']['type'],'rate_limit_error')
        blocked=await self.pool.dispatch(self.req,'blocked',envelope())
        self.assertEqual(blocked.status,429)
        self.assertEqual(blocked.headers['x-kin-upstream-sent'],'0')
        self.assertNotIn('x-should-failover',blocked.headers)
        self.assertEqual(self.app.turn,1)
        self.assertEqual(self.pool.block_reason,'native_rate_limited')
        self.assertGreaterEqual(self.pool.cooldown(),96)

    async def test_limit_after_text_stays_in_stream_with_single_terminal(self):
        issue=event('error',willRetry=False,error=dict(codexErrorInfo='rateLimitExceeded'))
        reply=await self.run_request([message(),issue])
        self.assertEqual(reply.status,200)
        self.assertTrue(reply.ended)
        self.assertEqual(reply.terminal()['error']['code'],'native_rate_limited')
        self.assertEqual(reply.terminal()['error']['retry_after_seconds'],60)
        self.assertEqual([v['type'] for v in reply.events if v['type'] in ('response.failed','response.completed')],['response.failed'])
        self.assertEqual(self.app.turn,1)
        self.assertGreaterEqual(self.pool.cooldown(),59)

    async def test_late_limit_preserves_only_structured_retry_advice(self):
        error=dict(codexErrorInfo='rateLimitExceeded',retryAfterMs=96400,
                   message='untrusted',headers={'retry-after':'3','x-private':'hidden'})
        reply=await self.run_request([message(),event('error',willRetry=False,error=error)])
        self.assertEqual(reply.terminal()['error'],dict(type='rate_limit_error',code='native_rate_limited',
                         message='native_rate_limited',retry_after_seconds=97))
        self.assertEqual(self.app.turn,1)
        self.assertGreaterEqual(self.pool.cooldown(),96)

    async def test_official_limit_retry_notice_does_not_end_turn(self):
        issue=event('error',willRetry=True,error=dict(codexErrorInfo='usageLimitExceeded'))
        reply=await self.run_request([issue,message(),finished()])
        self.assertEqual(reply.terminal()['status'],'completed')
        self.assertFalse(self.pool.cooldown())
        self.assertEqual(self.pool.counters['official_retry_notifications'],1)
        self.assertEqual(self.app.turn,1)

    async def test_precommit_failure_attaches_whitelisted_quota(self):
        rpc,packet=self.bound_rpc()
        now=int(slots.time.time())
        r=responses.Reply(self.req,proto.Plan(packet))
        r.accepted=True
        r.watch_quota(rpc,1)
        rpc.observe_rate_limits(dict(limitId='codex',primary=dict(windowDurationMins=10080,usedPercent=100,
                                                                 resetsAt=now+8000),credits='secret'))
        reply=await r.fail(proto.classify_error({'status':429}),True)
        self.assertEqual(reply.status,429)
        self.assertEqual(reply.headers['x-codex-secondary-used-percent'],'100')
        self.assertEqual(reply.headers['x-codex-secondary-window-minutes'],'10080')
        self.assertNotIn('secret',str(reply.headers))
        self.assertNotIn('x-codex-primary-reset-at',reply.headers)
        self.assertFalse(r.take_quota())

    def test_structured_retry_hints_are_bounded_and_specific(self):
        now=1_800_000_000
        with patch.object(slots.time,'time',return_value=now):
            for details,expected in [({'retryAfterSeconds':0.25},1),({'retry_after_seconds':9},9),
                    ({'retryAfterMs':1350},2),({'retry_after_ms':15001},16),({'retry_after':0},60),
                    ({'resetsAt':now+7210},7210),({'resets_at':now-1},60),({'resetsAtMs':now*1000+4250},5),
                    ({'retry_after':True},60),({'retry_after':'90'},60),({'resets_at':(now+100)*1000},60),
                    ({'data':{'retryAfterSeconds':31}},31),({'retryAfterSeconds':700000},60),
                    ({'message':'retry in 15s'},60),({'rateLimits':{'secondary':{'resetsAt':now+604800}}},60),
                    ({'data':{'untrusted':{'retry_after':5000}}},60)]:
                p=proto.classify_error(dict(details,status=429))
                self.assertEqual((p.code,p.status,p.retry),('native_rate_limited',429,expected),details)
            self.assertEqual(proto.classify_error({'retry_after':300,'code':'other'}).retry,0)

    async def test_sparse_account_windows_are_bound_and_not_public_health_data(self):
        pool=slots.SlotPool('test')
        rpc=pool.rpc
        now=1_800_000_000
        key='openai:'+hashlib.sha256(b'fixture').hexdigest()
        short=dict(usedPercent=32,windowDurationMins=300,resetsAt=now+8500,private='untrusted')
        week=dict(usedPercent=62,windowDurationMins=10080,resetsAt=now+86000)
        with patch.object(slots.time,'time',return_value=now) as clock:
            rpc.ready=True
            rpc.observe_rate_limits(dict(limitId='codex',primary=short))
            self.assertEqual(pool.panel_view(key,True),{'binding':'cold'})
            self.assertFalse(rpc.rate_windows)
            rpc.account='fixture'
            rpc.authenticated=True
            rpc.observe_rate_limits(dict(limitId='codex',secondary=short))
            clock.return_value+=28
            rpc.observe_rate_limits(dict(limitId='codex',primary=week,extra='untrusted'))
            view=pool.panel_view(key,False)
            self.assertEqual(set(view),{'binding','quota_windows'})
            self.assertNotIn('untrusted',json.dumps(view))
            self.assertNotIn('fixture',json.dumps(view))
            self.assertNotIn('quota_windows',pool.health())
            self.assertIsNone(pool.panel_view('openai:'+'a'*64,True))
            self.assertEqual(view['quota_windows']['5h'],dict(at_ms=now*1000,used_percent=32,reset_at_ms=(now+8500)*1000))
            self.assertEqual(view['quota_windows']['7d']['at_ms'],(now+28)*1000)
            pool.observed_epoch=rpc.epoch
            pool.observation=dict(requested='m',at_ms=now*1000)
            self.assertTrue(pool.panel_view(key,True)['model_observation'])
            self.assertNotIn('model_observation',pool.panel_view(key,False))
            for changes in [dict(usedPercent=12),dict(resetsAt=now+200,usedPercent=60)]:
                rpc.observe_rate_limits(dict(limitId='codex',primary=dict(short,**changes)))
            self.assertEqual(rpc.quota_view(),view['quota_windows'])
            clock.return_value=now+1000
            rpc.observe_rate_limits(dict(limitId='codex',primary=dict(short,usedPercent=27)))
            self.assertEqual(rpc.quota_view(),view['quota_windows'])
            clock.return_value=now+8501
            self.assertEqual(list(rpc.quota_view()),['7d'])
            rpc.observe_rate_limits(dict(limitId='codex',primary=dict(short,usedPercent=0,resetsAt=now+12000)))
            self.assertEqual(rpc.quota_view()['5h']['used_percent'],0)
            await rpc.stop_process()
            self.assertFalse(rpc.rate_windows)
            self.assertIsNone(pool.panel_view(key,True))

    async def test_review_samples_are_bound_to_the_slot_grant_and_login_generation(self):
        pool=slots.SlotPool('test')
        rpc=pool.rpc
        rpc.ready=rpc.authenticated=True
        rpc.account='fixture'
        key='openai:'+hashlib.sha256(b'fixture').hexdigest()
        rpc.generation=b'private-generation-1'
        ctx=SimpleNamespace(epoch=rpc.epoch,probe=False,review_grant='7',review_generation=rpc.generation,
            plan=SimpleNamespace(model='fixture-model'),model='fixture-model',response_model='fixture-model',
            reroute=None,inherited_route=False,observed_top_p=0.98,upstream_response_id='private-response')
        pool.observe_model(ctx)
        pool.observe_model(ctx)
        view=lambda grant:pool.panel_view(key,True,'fixture-model',grant)
        self.assertEqual(len(view('7')['review_samples']),1)
        self.assertEqual(view('8')['review_samples'],[])
        self.assertEqual(pool.panel_view(key,False,'fixture-model','7')['review_samples'],[])
        self.assertEqual(pool.panel_view(key,True,'other','7')['review_samples'],[])
        self.assertNotIn('private',json.dumps(view('7')))
        self.assertNotIn(key,json.dumps(view('7')))
        rpc.generation=b'private-generation-2'
        self.assertEqual(view('7')['review_samples'],[])
        self.assertIsNone(pool.health()['model_observation'])
        pool.observe_model(ctx)
        self.assertEqual(view('7')['review_samples'],[])
        ctx.review_generation=rpc.generation
        ctx.review_grant='8'
        ctx.upstream_response_id='response-b'
        ctx.reroute=('fixture-model','other')
        pool.observe_model(ctx)
        self.assertEqual(len(view('8')['review_samples']),1)
        self.assertTrue(view('8')['review_samples'][0]['changed_target'])
        self.assertEqual(view('7')['review_samples'],[])
        ctx.review_grant='9'
        ctx.upstream_response_id='response-c'
        ctx.reroute=('fixture-model','fixture-model-fast')
        pool.observe_model(ctx)
        self.assertFalse(view('9')['review_samples'][0]['changed_target'])
        self.assertEqual(len(view('9')['review_samples']),1)
        self.assertEqual(view('8')['review_samples'],[])

    async def test_panel_cooldown_and_pending_counts_ignore_expired_or_stale_tools(self):
        pool=slots.SlotPool('test')
        rpc=pool.rpc
        rpc.ready=rpc.authenticated=True
        rpc.account='fixture'
        key='openai:'+hashlib.sha256(b'fixture').hexdigest()
        def pending(age, epoch):
            return SimpleNamespace(epoch=epoch, saved_at=3000-age, pending={'private-id-1':1, 'private-id-2':1})
        pool.saved={'a':pending(60,rpc.epoch),'b':pending(5,rpc.epoch),
                    'c':pending(1800,rpc.epoch),'d':pending(600,rpc.epoch-1)}
        with patch.object(slots.time,'monotonic',return_value=3000):
            for reason, seconds in [('native_rate_limited',60), ('server_is_overloaded',7200)]:
                pool.blocked_until=3000+seconds
                pool.block_reason=reason
                view=pool.panel_view(key,False)
                self.assertEqual(view['cooldown_reason'],reason)
                self.assertEqual(view['cooldown_seconds'],seconds)
                self.assertEqual(view['pending_tools'],4)
                self.assertEqual(view['tool_expires_in_sec'],1740)
                self.assertNotIn('private-id',json.dumps(view))
            pool.block_reason='arbitrary text'
            self.assertNotIn('cooldown_reason',pool.panel_view(key,False))
            pool.block_reason='native_rate_limited'
            pool.blocked_until=3000
            self.assertNotIn('cooldown_seconds',pool.panel_view(key,False))

    async def test_quota_notifications_reject_invalid_and_non_default_buckets(self):
        rpc=slots.NativeRPC('test',None)
        rpc.account='test'
        rpc.ready=rpc.authenticated=True
        now=1_800_000_000
        w=dict(usedPercent=0,windowDurationMins=300,resetsAt=now+9000)
        with patch.object(slots.time,'time',return_value=now):
            for limit in ('review',None,False,'codex_extra',''):
                rpc.observe_rate_limits(dict(limitId=limit,primary=w))
            for overrides in [dict(usedPercent=v) for v in (True,None,-1,101,float('nan'),'5')]+[
                    dict(resetsAt=v) for v in (False,None,now,now+300000,now*1000)]+[
                    dict(windowDurationMins=v) for v in (True,1440,None,300.0,[])]:
                rpc.observe_rate_limits(dict(limitId='codex',primary=dict(w,**overrides)))
            self.assertEqual(rpc.quota_view(),{})
            rpc.observe_rate_limits(dict(limitId='codex',primary=w))
            self.assertEqual(rpc.quota_view()['5h']['used_percent'],0)

    async def test_rate_notification_never_completes_a_turn_or_survives_eof(self):
        rpc=slots.NativeRPC('test',None)
        rpc.account='test'
        rpc.ready=rpc.authenticated=True
        proc=rpc.process=SimpleNamespace(stdout=asyncio.StreamReader())
        q=rpc.channel('t')
        task=asyncio.create_task(rpc.read(proc))
        sample=event('account/rateLimits/updated',rateLimits=dict(limitId='codex',
                     primary=dict(usedPercent=55,windowDurationMins=300,resetsAt=int(slots.time.time())+1000)))
        proc.stdout.feed_data((json.dumps(dict(sample,id=None))+'\n').encode())
        await asyncio.sleep(0)
        self.assertFalse(rpc.quota_view())
        proc.stdout.feed_data((json.dumps(sample)+'\n').encode())
        await asyncio.sleep(0)
        self.assertEqual(rpc.quota_view()['5h']['used_percent'],55)
        self.assertTrue(q.empty())
        proc.stdout.feed_eof()
        await task
        self.assertFalse(rpc.quota_view())
        self.assertFalse(rpc.ready)

    async def test_invalid_model_metadata_is_discarded(self):
        stream = await self.run_request([event("model/rerouted", toModel="unexpected metadata"),
                                         message(), finished()])
        self.assertEqual(stream.terminal()["model"], "fixture-model")
        self.assertNotIn("unexpected metadata",json.dumps(self.pool.observation))

    async def test_probe_sessions_do_not_replace_live_samples(self):
        first = await self.run_request([message(),event('rawResponse/completed',responseId='live'),finished()])
        before = self.pool.observation.copy()
        self.assertEqual(first.terminal()['status'],'completed')
        for name in ['audio-probe-','pelican-probe-','kin-test-']:
            self.app.batches.append([event('model/rerouted',toModel='unrelated'),message(),finished()])
            req = envelope()
            req['session']['session_id']=name+'qa'
            await self.pool.dispatch(self.req,name,req)
        self.assertEqual(self.pool.observation,before)
        self.assertIsNone(self.pool.last_reroute)
        self.assertEqual(len(self.pool.sample_window()),1)

    async def test_sample_window_excludes_stale_future_and_different_models(self):
        with patch.object(slots.time,'time',return_value=1_800_000_000):
            self.pool.observation={'requested':'model-a'}
            for delta,model in [(0,'model-a'),(0,'other'),(-1800001,'model-a'),(1,'model-a')]:
                self.pool.model_samples.append(dict(requested=model,rerouted=False,at_ms=1_800_000_000_000+delta))
            self.assertEqual(len(self.pool.sample_window()),1)
            a=self.pool.model_samples[0]
            self.pool.model_samples.append(dict(a,requested="OPENAI/model-a-fast",response_model="model-a"))
            self.pool.model_samples.append(dict(a,response_model="model-b"))
            self.assertEqual([s['different_model'] for s in self.pool.sample_window()],[False,False,True])
            self.assertNotIn('model-b',json.dumps(self.pool.sample_window()))
            self.assertEqual([s['matched_response'] for s in self.pool.sample_window()],[False,True,False])
            self.pool.observation={'requested':None}
            self.assertEqual(self.pool.sample_window(),[])

    async def test_replayed_response_cannot_refresh_or_multiply_an_observation(self):
        self.app.pop_observed_top_p=lambda *a, **kw: (1, 'fixture-model')
        for i in range(2):
            await self.run_request([message(),event('rawResponse/completed',responseId='repeat-private-id'),finished()])
            if i==0:
                self.pool.observation['at_ms']-=3000
                seen=self.pool.observation.copy()
        self.assertEqual(self.pool.observation,seen)
        samples=self.pool.sample_window()
        self.assertEqual(len(samples),1)
        self.assertTrue(samples[0]['matched_response'])
        self.assertNotIn('repeat-private-id',json.dumps(samples))

    async def test_completed_trace_overrides_a_provisional_value(self):
        rpc = slots.NativeRPC('test',None)
        rpc.observe_trace_line(b'{"type":"response.created","response":{"id":"a","model":"model-a","top_p":1}}')
        task=asyncio.create_task(rpc.take_observation('a',0))
        await asyncio.sleep(0)
        rpc.observe_trace_line(b'{"type":"response.completed","response":{"id":"a","model":"model-b","top_p":0.98}}')
        self.assertEqual(await task,(.98,'model-b'))
        self.assertFalse(rpc.completed_traces or rpc.trace_waiters or rpc.observed_responses)

    async def test_large_trace_record_is_skipped_and_reader_recovers(self):
        rpc = slots.NativeRPC('test',None)
        data=asyncio.StreamReader(limit=64)
        data.feed_data(b'x'*(2*1024*1024) + b'{"type":"response.created","response":{"id":"bad","top_p":0.98}}\n')
        data.feed_data(b'trace {"type":"response.created","response":{"id":"a","top_p":1,"model":"model-a"}}\n')
        data.feed_data(b'trace {"type":"response.completed","response":{"id":"a"}}\n')
        data.feed_data(b'trace {"type":"response.completed","response":{"id":"b","top_p":true,"model":"model-b"}}\n')
        data.feed_eof()
        await rpc.read_stderr(SimpleNamespace(stderr=data))
        self.assertEqual(rpc.trace_lines_skipped,1)
        self.assertEqual(await rpc.take_observation('a',0),(1.,'model-a'))
        self.assertIsNone(rpc.pop_observed_top_p('bad',epoch=0))
        self.assertEqual(await rpc.take_observation('b',0),(None,'model-b'))
        self.assertFalse(rpc.completed_traces or rpc.trace_waiters or rpc.observed_responses)

    async def test_completed_trace_can_supply_delayed_top_p_without_crossing_epochs(self):
        rpc = slots.NativeRPC('test',None)
        rpc.observe_trace_line(b'{"type":"response.created","response":{"id":"a","model":"model-a"}}')
        task=asyncio.create_task(rpc.take_observation('a',0))
        await asyncio.sleep(0)
        rpc.observe_trace_line(b'{"type":"response.completed","response":{"id":"a","top_p":0.98}}')
        self.assertEqual(await task,(.98,'model-a'))
        self.assertFalse(rpc.trace_waiters or rpc.completed_traces)
        for i in range(600):
            rpc.observe_trace_line(json.dumps(dict(type='response.completed',response=dict(id=str(i),top_p=.98))).encode())
        self.assertEqual(len(rpc.observed_responses),512)
        self.assertEqual(len(rpc.completed_traces),512)
        self.assertIsNone(await rpc.take_observation('599',1))

    async def test_interleaved_raw_calls_preserve_callback_identity(self):
        def invoke(idx):
            raw=call(index=idx)
            raw['params'].update(callId='up'+str(idx),arguments={'index':idx})
            return raw
        first=await self.run_request([
            event('rawResponseItem/completed',item=fn_call('up1')),
            event('item/started',item={'type':'dynamicToolCall'}),invoke(1),
            event('rawResponseItem/completed',item=fn_call('up2')),
            event('rawResponse/completed',responseId='batch'),
            event('item/started',item={'type':'dynamicToolCall'}),invoke(2),
        ],tools=[TOOL])
        a,b=first.terminal()['output']
        self.assertEqual(self.pool.counters['complete_tool_batches'],1)
        incomplete=await self.pool.dispatch(self.req,'partial',envelope([output(a['call_id'])]))
        self.assertEqual(incomplete.status,409)
        self.assertFalse(self.app.responses)
        complete=await self.run_request([message(),finished()],[dict(output(b['call_id']),output='B'),MAIL,
                                                    dict(output(a['call_id']),output='A')])
        self.assertEqual(complete.terminal()['status'],'completed')
        self.assertEqual([(i,body['contentItems'][0]['text']) for i,body in self.app.responses],[(1,'A'),(2,'B')])

    async def test_pre_dispatch_non_incremental_input_is_marked_without_consuming_the_context(self):
        a=await self.run_request([message(),finished()])
        prev=a.terminal()['id']
        bad=await self.pool.dispatch(self.req,'invalid',envelope([USER,ASSISTANT,USER],previous_response_id=prev))
        self.assertEqual(bad.status,400)
        self.assertEqual(bad.headers.get('x-vm2-native-validation'),'native_continuation_requires_incremental_input')
        self.assertIn(prev,self.pool.saved)
        b=await self.run_request([message(),finished()],previous_response_id=prev)
        self.assertEqual(b.terminal()['status'],'completed')

    async def test_utf8_coalescing_bound_and_no_mutation(self):
        rpc=slots.NativeRPC('test',None)
        q=rpc.channel('t')
        frame=event('item/agentMessage/delta',threadId='t',itemId='x',turnId='a',delta='汉'*100)
        for _ in range(450):
            self.assertTrue(rpc.deliver('t',q,frame))
        self.assertEqual(frame['params']['delta'],'汉'*100)
        parts=[q.get_nowait()['params']['delta'] for _ in range(q.qsize())]
        self.assertTrue(all(len(s.encode())<=65536 for s in parts))
        self.assertEqual(''.join(parts),'汉'*45000)
        self.assertEqual(q.byte_size,0)

    async def test_slow_consumer_does_not_close_peer_stream(self):
        rpc = slots.NativeRPC("offline", None)
        self.assertTrue(hasattr(rpc,"deliver"),"queue overflow is not isolated per consumer")
        q1, q2 = rpc.channel("a"), rpc.channel("b")
        for i in range(q1.maxsize):
            q1.put_nowait(i)
        self.assertFalse(rpc.deliver("a",q1,{}))
        self.assertTrue(rpc.deliver("b",q2,{"ok":True}))
        self.assertTrue(q2.get_nowait()["ok"])
        self.assertEqual(q1.get_nowait().code,"native_event_queue_overflow")
        self.assertNotIn("a",rpc.channels)
        self.assertEqual(rpc.queue_overflows,1)

    async def test_stale_summary_delta_does_not_cross_items(self):
        stream = await self.run_request([
            event("item/started", item={"type":"reasoning","id":"r1"}),
            event("item/reasoning/summaryTextDelta", itemId="r1", delta="first"),
            event("rawResponseItem/completed", item={"type":"reasoning","id":"r1"}),
            event("item/started", item={"type":"reasoning","id":"r2"}),
            event("item/reasoning/summaryTextDelta", itemId="r1", delta="late"),
            event("item/reasoning/summaryTextDelta", itemId="r2", delta="second"),
            message(), finished()])
        texts = [part["text"] for x in stream.terminal()["output"] if x["type"]=="reasoning" for part in x["summary"]]
        self.assertEqual(texts,["first","second"])

    async def test_completed_search_emits_one_success(self):
        end=event("rawResponseItem/completed", item={"type":"web_search_call","id":"s","status":"completed"})
        stream=await self.run_request([event("item/started",item={"type":"webSearch","id":"s"}),
                                       end,end,message(),finished()])
        self.assertEqual(sum(x["type"]=="response.web_search_call.completed" for x in stream.events),1)

    async def test_partial_answer_remains_a_partial_answer(self):
        stream=await self.run_request([event("item/completed", item={
            "type":"agentMessage","id":"aa","text":"first part","phase":"partial_answer"}),
            message(),finished()])
        self.assertEqual(stream.terminal()["output"][0].get("phase"),"partial_answer")


    async def test_burst_10000_deltas_and_120kb_svg_complete_without_overflow(self):
        rpc = slots.NativeRPC("offline", None)
        q = rpc.channel("burst-thread")
        chunk = "<path d='M0 0 L12 34'/>"
        total_chunks = 5200
        # 5,200 text deltas (~119.6 KB) + 5,200 reasoning deltas -> >10,400 deltas total!
        for i in range(total_chunks):
            ok = rpc.deliver("burst-thread", q, {
                "method": "item/reasoning/summaryTextDelta",
                "params": {"threadId": "burst-thread", "turnId": "t1", "itemId": "r1", "summaryIndex": 0, "delta": "x"},
            })
            self.assertTrue(ok)
        for i in range(total_chunks):
            ok = rpc.deliver("burst-thread", q, {
                "method": "item/agentMessage/delta",
                "params": {"threadId": "burst-thread", "turnId": "t1", "itemId": "m1", "delta": chunk},
            })
            self.assertTrue(ok)
        ok_end = rpc.deliver("burst-thread", q, {
            "method": "turn/completed",
            "params": {"threadId": "burst-thread", "turnId": "t1", "turn": {"id": "t1", "status": "completed"}},
        })
        self.assertTrue(ok_end)
        self.assertEqual(rpc.queue_overflows, 0)
        self.assertGreater(rpc.queue_coalesced_deltas, 9000)
        rebuilt = []
        while not q.empty():
            ev = q.get_nowait()
            if ev.get("method") == "item/agentMessage/delta":
                rebuilt.append(ev["params"]["delta"])
        self.assertEqual("".join(rebuilt), chunk * total_chunks)
        self.assertGreater(len("".join(rebuilt)), 100_000)

    async def test_control_and_tool_events_survive_saturated_delta_channel(self):
        rpc = slots.NativeRPC("offline", None)
        q = rpc.channel("sat-thread")
        for i in range(q.maxsize):
            q.put_nowait({"method": "item/agentMessage/delta", "params": {"threadId": "sat-thread", "itemId": f"m{i}", "delta": "a"}})
        self.assertFalse(rpc.deliver("sat-thread", q, {"method": "item/agentMessage/delta", "params": {"threadId": "sat-thread", "itemId": "overflow", "delta": "b"}}))
        # Fresh saturated channel for control reserve verification
        q2 = rpc.channel("ctrl-thread")
        for i in range(q2.maxsize):
            q2.put_nowait({"method": "item/agentMessage/delta", "params": {"threadId": "ctrl-thread", "itemId": f"m{i}", "delta": "a"}})
        for ctrl in [
            {"method": "item/tool/call", "id": 7, "params": {"threadId": "ctrl-thread", "tool": "lookup", "arguments": {}}},
            {"method": "rawResponse/completed", "params": {"threadId": "ctrl-thread", "responseId": "resp_c"}},
            {"method": "turn/completed", "params": {"threadId": "ctrl-thread", "turn": {"id": "t1", "status": "completed"}}},
        ]:
            self.assertTrue(rpc.deliver("ctrl-thread", q2, ctrl))

    async def test_concurrent_requests_never_cross_contaminate_top_p(self):
        rpc = slots.NativeRPC("offline", None)
        rpc.epoch = 1
        # Simulate stderr observation for response B only
        rpc.observed_responses["resp_B"] = (1, 0.98, "fixture-model")
        self.assertIsNone(rpc.pop_observed_top_p("resp_A", epoch=1))
        self.assertIsNone(rpc.pop_observed_top_p(None, epoch=1))
        self.assertIsNone(rpc.pop_observed_top_p("resp_B", epoch=2))
        self.assertEqual(rpc.pop_observed_top_p("resp_B", epoch=1), (0.98, "fixture-model"))
        # Once consumed, a subsequent lookup for resp_B returns None (no sticky bleed)
        self.assertIsNone(rpc.pop_observed_top_p("resp_B", epoch=1))

    async def test_first_tool_call_turn_reports_exact_raw_response_usage(self):
        first = await self.run_request([
            call(index=1),
            event("rawResponse/completed", responseId="resp_1", usage={"inputTokens": 120, "outputTokens": 30, "totalTokens": 150}),
            event("thread/tokenUsage/updated", tokenUsage={"total": {"inputTokens": 120, "outputTokens": 30, "totalTokens": 150}}),
        ], tools=[TOOL], parallel_tool_calls=False)
        self.assertEqual((first.terminal()["usage"] or {}).get("total_tokens"), 150)
        cid = first.terminal()["output"][0]["call_id"]
        second = await self.run_request([
            event("rawResponse/completed", responseId="resp_2", usage={"inputTokens": 60, "outputTokens": 20, "totalTokens": 80}),
            event("thread/tokenUsage/updated", tokenUsage={"total": {"inputTokens": 180, "outputTokens": 50, "totalTokens": 230}}),
            message(),
            finished(),
        ], [output(cid)], tools=[TOOL])
        self.assertEqual((second.terminal()["usage"] or {}).get("total_tokens"), 80)

    async def test_twenty_round_tool_call_loop(self):
        resp = await self.run_request([call(index=1), event("rawResponse/completed", responseId="r0", usage={"inputTokens": 10, "outputTokens": 5, "totalTokens": 15})], tools=[TOOL], parallel_tool_calls=False)
        total = (resp.terminal()["usage"] or {}).get("total_tokens", 0)
        for round_idx in range(1, 20):
            cid = resp.terminal()["output"][0]["call_id"]
            resp = await self.run_request([
                call(index=round_idx + 1),
                event("rawResponse/completed", responseId=f"r{round_idx}", usage={"inputTokens": 10, "outputTokens": 5, "totalTokens": 15}),
            ], [output(cid)], tools=[TOOL], parallel_tool_calls=False)
            total += (resp.terminal()["usage"] or {}).get("total_tokens", 0)
        cid = resp.terminal()["output"][0]["call_id"]
        done = await self.run_request([
            event("rawResponse/completed", responseId="r20", usage={"inputTokens": 10, "outputTokens": 5, "totalTokens": 15}),
            message("done-20"),
            finished(),
        ], [output(cid)], tools=[TOOL])
        total += (done.terminal()["usage"] or {}).get("total_tokens", 0)
        self.assertEqual(done.terminal()["status"], "completed")
        self.assertEqual(total, 21 * 15)
        self.assertFalse(self.pool.calls)


    async def test_delayed_raw_response_usage_never_double_counts_in_tool_chain(self):
        # 4 segments totaling exactly 300 tokens; segment 3 rawResponse/completed arrives late in segment 4.
        r1 = await self.run_request([
            call(index=1),
            event("rawResponse/completed", responseId="rr1", usage={"inputTokens": 40, "outputTokens": 10, "totalTokens": 50}),
            event("thread/tokenUsage/updated", tokenUsage={"total": {"inputTokens": 40, "outputTokens": 10, "totalTokens": 50}}),
        ], tools=[TOOL], parallel_tool_calls=False)
        r2 = await self.run_request([
            call(index=2),
            event("rawResponse/completed", responseId="rr2", usage={"inputTokens": 60, "outputTokens": 10, "totalTokens": 70}),
            event("thread/tokenUsage/updated", tokenUsage={"total": {"inputTokens": 100, "outputTokens": 20, "totalTokens": 120}}),
        ], [output(r1.terminal()["output"][0]["call_id"])], tools=[TOOL], parallel_tool_calls=False)
        # Segment 3 emits cumulative thread/tokenUsage/updated (total=200), rawResponse rr3 arrives late in segment 4!
        r3 = await self.run_request([
            call(index=3),
            event("thread/tokenUsage/updated", tokenUsage={"total": {"inputTokens": 160, "outputTokens": 40, "totalTokens": 200}}),
        ], [output(r2.terminal()["output"][0]["call_id"])], tools=[TOOL], parallel_tool_calls=False)
        r4 = await self.run_request([
            event("rawResponse/completed", responseId="rr3", usage={"inputTokens": 60, "outputTokens": 20, "totalTokens": 80}),
            event("rawResponse/completed", responseId="rr4", usage={"inputTokens": 80, "outputTokens": 20, "totalTokens": 100}),
            event("thread/tokenUsage/updated", tokenUsage={"total": {"inputTokens": 240, "outputTokens": 60, "totalTokens": 300}}),
            message("final"),
            finished(),
        ], [output(r3.terminal()["output"][0]["call_id"])], tools=[TOOL])
        totals = [(x.terminal()["usage"] or {}).get("total_tokens", 0) for x in (r1, r2, r3, r4)]
        self.assertEqual(totals, [50, 70, 80, 100])
        self.assertEqual(sum(totals), 300)

    async def test_mismatched_raw_sample_stays_visible_without_counting_it_against_a_different_model(self):
        for raw_model, should_attach in [("different-model", False), ("openai/FIXTURE-MODEL-fast", True), (None, False)]:
            self.app.pop_observed_top_p = lambda *a, **kw: (0.98, raw_model)
            stream = await self.run_request([
                message(), event("rawResponse/completed", responseId="rr"+str(self.number)), finished(),
            ])
            self.assertEqual(self.pool.observation["observed_top_p"], 0.98)
            self.assertEqual(self.pool.observation["response_model"], raw_model)
            self.assertEqual("top_p" in stream.terminal(), should_attach)
            self.assertEqual(self.pool.sample_window()[-1]["different_model"], bool(raw_model and not should_attach))
            self.assertEqual(self.pool.sample_window()[-1]["matched_response"], should_attach)

    async def test_reported_model_difference_is_not_a_normal_sample_of_the_requested_model(self):
        self.app.pop_observed_top_p=lambda *a, **kw: (1, None)
        stream=await self.run_request([message(), event("rawResponse/completed", responseId="rr_new"),
                                       finished()], model="other-model")
        self.assertEqual(stream.terminal()["model"],"fixture-model")
        self.assertTrue(self.pool.sample_window()[-1]["different_model"])

    async def test_late_raw_response_in_tool_chain_does_not_bleed_top_p_to_next_round(self):
        self.app.observed_responses = {"rr_prev": (1, 0.98, "fixture-model")}
        def fake_pop(response_id=None, epoch=None, **_):
            if not isinstance(response_id, str) or response_id not in self.app.observed_responses:
                return None
            oe, tp, rm = self.app.observed_responses[response_id]
            if epoch is not None and oe != epoch:
                return None
            return self.app.observed_responses.pop(response_id)[1:]
        self.app.pop_observed_top_p = fake_pop
        r1 = await self.run_request([call(index=1)], tools=[TOOL], parallel_tool_calls=False)
        cid = r1.terminal()["output"][0]["call_id"]
        # Late rr_prev arrives before any output item in round 2; round 2 itself emits rr_cur with no top_p.
        r2 = await self.run_request([
            event("rawResponse/completed", responseId="rr_prev", usage={"inputTokens": 10, "outputTokens": 5, "totalTokens": 15}),
            message("ok"),
            event("rawResponse/completed", responseId="rr_cur", usage={"inputTokens": 10, "outputTokens": 5, "totalTokens": 15}),
            finished(),
        ], [output(cid)], tools=[TOOL])
        self.assertNotIn("top_p", r2.terminal())
        self.assertNotIn("rr_prev", self.app.observed_responses)

    async def test_will_retry_overload_does_not_abort_turn_or_trigger_cooldown(self):
        stream = await self.run_request([
            event("error", willRetry=True, error={"codexErrorInfo": {"upstream": {"providerErrorCode": "server_is_overloaded"}}}),
            message("recovered"),
            finished(),
        ])
        self.assertEqual(stream.terminal()["status"], "completed")
        self.assertEqual(self.pool.cooldown(), 0)
        self.assertEqual(self.pool.counters["official_retry_notifications"], 1)

    def test_audio_field_or_bad_wav_alone_does_not_imply_model_rejected_audio(self):
        for message in ("invalid audio_url", "bad input_audio encoding", "invalid audio input length",
                        "unsupported audio format", "unsupported audio codec", "input_audio must be an object",
                        "model does not support audio input format", "audio input is not supported in this encoding",
                        "input_audio is invalid: model does not support tools"):
            err = proto.classify_error({"status":400,"message":message})
            self.assertEqual(err.code, "native_invalid_params", message)
        for message in ("This model does not support audio input.", "Unsupported value: 'input_audio'."):
            err = proto.classify_error({"status":400,"message":message})
            self.assertEqual(err.code, "upstream_audio_rejected", message)
            local = proto.classify_error({"code":-32602,"message":message})
            self.assertEqual(local.code, "native_invalid_params")

    def test_classify_error_distinguishes_audio_400_from_generic_turn_failed(self):
        audio = proto.classify_error({"message": "Invalid value: 'input_audio' is not supported", "codexErrorInfo": "other"})
        self.assertEqual(audio.status, 400)
        self.assertEqual(audio.code, "upstream_audio_rejected")
        gen = proto.classify_error({"message": "stream closed unexpectedly", "codexErrorInfo": "other"})
        self.assertEqual(gen.status, 502)
        self.assertEqual(gen.code, "native_turn_failed")

    async def test_busy_protection_is_temporary_and_preserved(self):
        self.pool.active.update({"one":object(),"two":object()})
        try:
            busy=await self.pool.dispatch(self.req, "excess", envelope())
            self.assertEqual(busy.status,503)
            self.assertNotIn("x-vm2-native-validation",busy.headers)
        finally:
            self.pool.active.clear()
        stream=await self.run_request([message(),finished()])
        self.assertEqual(stream.terminal()["status"],"completed")


    async def test_subagent_sessions_run_concurrently_and_isolate_callbacks_and_history(self):
        def sub_env(items, native_sid, owner, **opts):
            env=envelope(items,**opts)
            env['session']={'session_id':'root-shared'}
            env['headers']={'x-vm2-native-session':native_sid,'x-vm2-native-owner':owner}
            return env
        # Make FakeApp deliver replies directly to the owning thread so two pending calls can interleave.
        orig_request=self.app.request
        orig_reply=self.app.reply
        thread_by_rpc={}
        pending_batches={}
        async def routed_request(method,params,**kwargs):
            res=await orig_request(method,params,**kwargs)
            if method=='turn/start':
                # Record latest thread_id mapping for the call we just emitted.
                tid=params['threadId']
                for cid,ctx in list(self.pool.calls.items()):
                    if ctx.id==tid:
                        thread_by_rpc[cid]=tid
            return res
        async def routed_reply(key,body):
            self.app.responses.append((key,body))
            target=pending_batches.pop(key,None)
            if target is not None:
                tid,turn,batch=target
                for raw in batch:
                    fields=dict(raw['params'],threadId=tid,turnId=turn)
                    if 'turn' in fields:
                        fields['turn']=dict(fields['turn'],id=turn)
                    self.app.channels[tid].put_nowait(dict(raw,params=fields))
                return
            if self.app.batches:
                self.app.publish()
        self.app.batches.extend([
            [call('lookup',{},1),event('rawResponse/completed',responseId='resp-a')],
            [call('lookup',{},2),event('rawResponse/completed',responseId='resp-b')],
        ])
        with patch.object(self.app,'request',routed_request),patch.object(self.app,'reply',routed_reply):
            res_a,res_b=await asyncio.wait_for(asyncio.gather(
                self.pool.dispatch(self.req,'turn-a',sub_env('hi-a','exec-main','owner-main',tools=[TOOL])),
                self.pool.dispatch(self.req,'turn-b',sub_env('hi-b','exec-sub-b','owner-sub-b',tools=[TOOL])),
            ),2.0)
            self.assertEqual(res_a.terminal()['status'],'completed')
            self.assertEqual(res_b.terminal()['status'],'completed')
            self.assertEqual(self.app.thread,2)
            item_a,=res_a.terminal()['output']
            item_b,=res_b.terminal()['output']
            ctx_a=self.pool.calls[item_a['call_id']]
            ctx_b=self.pool.calls[item_b['call_id']]
            self.assertNotEqual(ctx_a.id,ctx_b.id)
            # Cross-owner tool callback must be rejected without consuming sibling's pending call.
            wrong=await asyncio.wait_for(self.pool.dispatch(
                self.req,'wrong-owner',
                sub_env([output(item_a['call_id'])],'exec-sub-b','owner-sub-b',tools=[TOOL]),
            ),2.0)
            self.assertEqual(wrong.status,409)
            self.assertIn(b'native_continuation_owner_mismatch',wrong.body)
            # Sibling's inline history must not match or retire main's pending tool call.
            self.app.batches.append([message(),finished()])
            hist=await asyncio.wait_for(self.pool.dispatch(
                self.req,'hist-b',
                sub_env([USER,item_a,output(item_a['call_id']),USER],'exec-sub-b','owner-sub-b',tools=[TOOL]),
            ),2.0)
            self.assertEqual(hist.terminal()['status'],'completed')
            self.assertIn(item_a['call_id'],self.pool.calls)
            self.assertIn(item_b['call_id'],self.pool.calls)
            # Route each reply to its exact thread & turn.
            rpc_a=next(iter(ctx_a.pending.values()))
            rpc_b=next(iter(ctx_b.pending.values()))
            pending_batches[rpc_a]=(ctx_a.id,ctx_a.turn,[message(),finished()])
            pending_batches[rpc_b]=(ctx_b.id,ctx_b.turn,[message(),finished()])
            done_a=await asyncio.wait_for(self.pool.dispatch(
                self.req,'cont-a',
                sub_env([output(item_a['call_id'])],'exec-main','owner-main',tools=[TOOL]),
            ),2.0)
            done_b=await asyncio.wait_for(self.pool.dispatch(
                self.req,'cont-b',
                sub_env([output(item_b['call_id'])],'exec-sub-b','owner-sub-b',tools=[TOOL]),
            ),2.0)
            self.assertEqual(done_a.terminal()['status'],'completed')
            self.assertEqual(done_b.terminal()['status'],'completed')
            self.assertFalse(self.pool.sessions)

    async def test_bounded_slot_queue_preserves_session_mutex_and_handles_overflow_timeout_cancel(self):
        def env(sid):
            p=envelope('hello')
            p['session']={'session_id':'root-shared'}
            p['headers']={'x-vm2-native-session':sid,'x-vm2-native-owner':f'owner-{sid}'}
            return p
        self.pool.max_active=2
        self.pool.max_queued=1
        self.pool.queue_wait_seconds=0.25
        self.app.restart_count=0
        self.app.authenticated=True
        self.app.last_fault=None
        release=asyncio.Event()
        started=[]
        both_started=asyncio.Event()
        async def hold_turn(ctx,reply,t0):
            started.append(ctx.plan.sid)
            if len(started)>=2:
                both_started.set()
            await release.wait()
            await reply.delta('msg-'+ctx.plan.sid,'ok')
            return await reply.complete(None)
        self.app.batches.extend([[],[],[],[]])
        with patch.object(self.pool,'run_turn',hold_turn):
            t1=asyncio.create_task(self.pool.dispatch(self.req,'r1',env('sid-1')))
            t2=asyncio.create_task(self.pool.dispatch(self.req,'r2',env('sid-2')))
            await asyncio.wait_for(both_started.wait(),1)
            # Duplicate active session is still rejected with 409 immediately.
            dup_active=await self.pool.dispatch(self.req,'r1-dup',env('sid-1'))
            self.assertEqual(dup_active.status,409)
            self.assertIn(b'session_busy',dup_active.body)
            # 3rd distinct session queues within max_queued=1.
            t3=asyncio.create_task(self.pool.dispatch(self.req,'r3',env('sid-3')))
            await asyncio.sleep(0.03)
            self.assertEqual(self.pool.health()['queued'],1)
            # Duplicate queued session is rejected with 409.
            dup_queued=await self.pool.dispatch(self.req,'r3-dup',env('sid-3'))
            self.assertEqual(dup_queued.status,409)
            self.assertIn(b'session_busy',dup_queued.body)
            # 4th distinct session overflows queue -> 503 slot_busy.
            overflow=await self.pool.dispatch(self.req,'r4',env('sid-4'))
            self.assertEqual(overflow.status,503)
            self.assertIn(b'slot_busy',overflow.body)
            # Cancel queued waiter -> releases sid-3 and frees queue slot.
            self.assertTrue(self.pool.cancel('r3'))
            with self.assertRaises(asyncio.CancelledError):
                await t3
            self.assertNotIn('sid-3',self.pool.sessions)
            self.assertEqual(self.pool.health()['queued'],0)
            # Wait timeout -> 503 slot_busy and releases sid-5.
            timed=await self.pool.dispatch(self.req,'r5',env('sid-5'))
            self.assertEqual(timed.status,503)
            self.assertIn(b'slot_busy',timed.body)
            self.assertNotIn('sid-5',self.pool.sessions)
            # Re-queue sid-3, then release active turns -> sid-3 runs and completes.
            t3b=asyncio.create_task(self.pool.dispatch(self.req,'r3b',env('sid-3')))
            await asyncio.sleep(0.03)
            self.assertEqual(self.pool.health()['queued'],1)
            release.set()
            r1,r2,r3b=await asyncio.gather(t1,t2,t3b)
            for r in (r1,r2,r3b):
                if hasattr(r,'terminal'):
                    self.assertEqual(r.terminal()['status'],'completed')
                else:
                    self.assertEqual(r.status,200)
                    self.assertEqual(json.loads(r.body)['status'],'completed')
            self.assertGreaterEqual(self.pool.counters['slot_queued'],2)
            self.assertFalse(self.pool.active or self.pool.waiters or self.pool.wait_queue or self.pool.sessions)

    async def test_will_retry_before_output_holds_back_http_200_keepalive(self):
        with patch.object(slots,'INITIAL_ACK_SECONDS',0.02),patch.object(slots,'KEEPALIVE_SECONDS',0.02):
            async def slow_retry_then_fail():
                await asyncio.sleep(0.06)
                self.app.channels['1'].put_nowait(dict(
                    event('error',error={'codexErrorInfo':'other','message':'upstream failed'},willRetry=False),
                    params=dict(threadId='1',turnId='1',error={'codexErrorInfo':'other','message':'upstream failed'},willRetry=False),
                ))
            self.app.batches.append([event('error',error={'codexErrorInfo':'other'},willRetry=True)])
            p=envelope('hi',stream=True)
            task=asyncio.create_task(slow_retry_then_fail())
            res=await asyncio.wait_for(self.pool.dispatch(self.req,'retry-fail',p),2.0)
            await task
            # No premature 200 SSE commit: returned clean HTTP 502 so gateway can fail over.
            self.assertEqual(res.status,502)
            self.assertIn(b'native_turn_failed',res.body)
            self.assertEqual(self.pool.counters['official_retry_notifications'],1)
            self.assertEqual(self.pool.cooldown(),0)
            # Normal silent thinking without willRetry still emits keepalive.
            async def silent_then_ok():
                await asyncio.sleep(0.06)
                for raw in [message(),finished()]:
                    fields=dict(raw['params'],threadId='2',turnId='2')
                    if 'turn' in fields:
                        fields['turn']=dict(fields['turn'],id='2')
                    self.app.channels['2'].put_nowait(dict(raw,params=fields))
            self.app.batches.append([])
            ok_task=asyncio.create_task(silent_then_ok())
            ok=await asyncio.wait_for(self.pool.dispatch(self.req,'silent-ok',envelope('hi',stream=True)),2.0)
            await ok_task
            self.assertTrue(any(e['type']=='response.keepalive' for e in ok.events))
            self.assertEqual(ok.terminal()['status'],'completed')

    async def test_consecutive_native_turn_failed_triggers_short_cooldown_and_resets_on_success(self):
        fail_batch=[event('error',error={'codexErrorInfo':'other'},willRetry=False)]
        r1=await self.run_request(list(fail_batch))
        self.assertEqual(r1.status,502)
        self.assertEqual(self.pool.cooldown(),0)
        self.assertEqual(self.pool.consecutive_turn_failures,1)
        r2=await self.run_request(list(fail_batch))
        self.assertEqual(r2.status,502)
        self.assertEqual(self.pool.cooldown(),0)
        self.assertEqual(self.pool.consecutive_turn_failures,2)
        # Success resets streak.
        ok=await self.run_request([message(),finished()])
        self.assertEqual(ok.terminal()['status'],'completed')
        self.assertEqual(self.pool.consecutive_turn_failures,0)
        # Three consecutive failures trigger 60s cooldown.
        for expected in (1,2,0):
            res=await self.run_request(list(fail_batch))
            self.assertEqual(res.status,502)
            self.assertEqual(self.pool.consecutive_turn_failures,expected)
        self.assertGreater(self.pool.cooldown(),0)
        self.assertLessEqual(self.pool.cooldown(),60)
        self.assertEqual(self.pool.block_reason,'native_turn_failed')

    def test_physical_persona_launcher_and_rpc_no_bridge_markers(self):
        root = Path(sys.modules["native_rpc"].__file__).resolve().parent
        boot_path = root / "native_boot.py"
        if not boot_path.is_file():
            boot_path = root / "official" / "start.py"
        boot_src = boot_path.read_text(encoding="utf-8")
        rpc_src = (root / "native_rpc.py").read_text(encoding="utf-8")
        self.assertNotIn("vm2-official-", boot_src)
        self.assertIn("codex_api::sse::responses=trace", boot_src)
        self.assertIn("TERMINAL_PROFILES", boot_src)
        self.assertNotIn("vm2api_bridge", rpc_src)
        self.assertIn('"name":"codex_cli_rs"', rpc_src)


    def test_classify_error_preserves_structured_codex_input_codes_without_slot_ban(self):
        for code in (
            "invalid_image", "image_too_large", "unsupported_file",
            "invalid_prompt", "content_policy_violation",
            "invalid_access_program", "unsupported_access_program",
            "audio_too_large", "audio_too_short", "invalid_audio",
            "invalid_audio_data", "invalid_audio_format", "missing_audio_sample_rate",
        ):
            issue = proto.classify_error({"codexErrorInfo": "other", "error": {"code": code, "message": "Rejected"}})
            self.assertEqual((issue.code, issue.status, issue.retry), (code, 400, 0))
        # Explicit server faults still take priority over input codes.
        srv = proto.classify_error({"error": {"type": "server_error", "code": "unsupported_file", "message": "boom"}})
        self.assertEqual((srv.code, srv.status), ("native_turn_failed", 502))

    def test_image_gen_namespace_tool_history_and_hosted_image_filtering(self):
        ns_tool = {
            "type": "namespace",
            "name": "image_gen",
            "description": "Image generation tools",
            "tools": [{
                "type": "function",
                "name": "imagegen",
                "description": "Generate or edit an image",
                "parameters": {"type": "object", "properties": {"prompt": {"type": "string"}}, "required": ["prompt"]},
            }],
        }
        png_uri = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        p = make_plan(
            [
                USER,
                {"type": "image_generation_call", "id": "ig_1", "status": "completed", "result": "iVBORw0KGgo="},
                {"type": "function_call", "name": "imagegen", "namespace": "image_gen", "arguments": '{"prompt":"cat"}', "call_id": "call_img1"},
                {"type": "function_call_output", "call_id": "call_img1", "output": [
                    {"type": "input_image", "image_url": png_uri, "detail": "original"},
                    {"type": "input_text", "text": "Generated 1 image"},
                ]},
            ],
            tools=[ns_tool, {"type": "image_generation"}],
        )
        self.assertEqual(len(p.specs), 1)
        wire = p.specs[0]["name"]
        self.assertEqual(p.aliases[wire], ("function", "imagegen", "image_gen"))
        self.assertEqual(p.outputs["call_img1"], {
            "success": True,
            "contentItems": [
                {"type": "inputImage", "imageUrl": png_uri},
                {"type": "inputText", "text": "Generated 1 image"},
            ],
        })
        # Forced hosted image_generation without client tools fails local validation cleanly.
        with self.assertRaises(proto.Problem) as ctx:
            make_plan([USER], tools=[{"type": "image_generation"}], tool_choice={"type": "image_generation"})
        self.assertEqual(ctx.exception.code, "hosted_image_generation_unavailable_in_isolated_mode")

    async def test_account_op_normalizes_image_response_and_enforces_binding(self):
        from aiohttp.test_utils import TestClient, TestServer
        import isolated_kernel as ik
        import base64
        png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
        b64_png = base64.b64encode(png).decode("ascii")
        cfg = {"vm_id": "gpt-slot-10", "device_id": "slot-dev-uuid-10", "internal_token": "tok"}
        pool = slots.SlotPool("gpt-slot-10", credentials=lambda: ("acct-10", "tok-10"))
        pool.rpc.ready = True
        pool.rpc.user_agent = "codex_cli_rs/0.179.0 (Ubuntu 24.04; x86_64) xterm-256color"
        seen = []

        class FakeProc:
            returncode = 0
            def __init__(self):
                self._buf = bytearray()
                self._out = b""
                self.stdin = self
                self.stdout = self
                self._read_done = False
            def write(self, data):
                self._buf.extend(data)
            async def drain(self):
                pass
            def close(self):
                spec = json.loads(self._buf)
                seen.append(spec)
                doc = {"created": 1700000001, "data": [{"b64_json": b64_png}]}
                reply = {
                    "sent": True,
                    "status": 200,
                    "headers": {"Content-Type": "application/json", "x-image-gen-primary-used-percent": "25"},
                    "body_b64": base64.b64encode(json.dumps(doc).encode()).decode("ascii"),
                }
                self._out = json.dumps(reply).encode() + b"\n"
            async def read(self, _n):
                if self._read_done:
                    return b""
                self._read_done = True
                return self._out
            async def wait(self):
                return 0

        with patch.object(pool, "warm", return_value=asyncio.sleep(0)), patch.object(
            asyncio, "create_subprocess_exec", side_effect=lambda *a, **kw: FakeProc()
        ):
            async with TestClient(TestServer(ik.build_app(cfg, pool))) as client:
                hdrs = {"X-Kin-Internal-Token": "tok"}
                desc = await (await client.get("/internal/v1/describe", headers=hdrs)).json()
                self.assertIn("account_ops", desc["capabilities"])
                self.assertIn("image_usage_v1", desc["capabilities"])
                health = await (await client.get("/internal/health", headers=hdrs)).json()
                self.assertIn("image_usage_v1", health["capabilities"])
                bad = await client.post(
                    "/internal/v1/accounts/acct-other/ops/images_generate",
                    json={"body": {"prompt": "cat"}},
                    headers=hdrs,
                )
                self.assertEqual(bad.status, 409)
                self.assertEqual(bad.headers.get("x-kin-upstream-sent"), "0")
                ok = await client.post(
                    "/internal/v1/accounts/gpt-slot-10/ops/images_generate",
                    json={
                        "request_id": "req-img-1",
                        "body": {"model": "gpt-image-2", "prompt": "cat"},
                        "headers": {
                            "x-codex-image-turn-id": "turn-123",
                            "x-codex-turn-metadata": json.dumps({"installation_id": "client-local-uuid", "turn_id": "t1"}),
                        },
                    },
                    headers=hdrs,
                )
                self.assertEqual(ok.status, 200)
                self.assertEqual(ok.headers.get("x-kin-upstream-sent"), "1")
                self.assertEqual(ok.headers.get("x-image-gen-primary-used-percent"), "25")
                out_json = await ok.json()
                self.assertEqual(out_json["data"][0]["b64_json"], b64_png)
                self.assertEqual(len(seen), 1)
                meta_sent = json.loads(seen[0]["headers"]["x-codex-turn-metadata"])
                self.assertEqual(meta_sent["installation_id"], "slot-dev-uuid-10")
                self.assertEqual(seen[0]["user_agent"], pool.rpc.user_agent)


    def test_image_usage_preserved_in_sse_and_json(self):
        import importlib.util
        root = Path(sys.modules["native_rpc"].__file__).resolve().parent
        boot_path = root / "native_boot.py"
        if not boot_path.is_file():
            boot_path = root / "official" / "start.py"
        spec = importlib.util.spec_from_file_location("native_boot_under_test", boot_path)
        native_boot = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(native_boot)
        usage = {
            "input_tokens": 120,
            "output_tokens": 1050,
            "input_tokens_details": {"text_tokens": 20, "image_tokens": 100},
            "output_tokens_details": {"text_tokens": 0, "image_tokens": 1050},
        }
        sse = (
            "event: image_generation.completed\n"
            f"data: {json.dumps({'type':'image_generation.completed','created_at':1700000000,'b64_json':'AAAA','usage':usage})}\n\n"
            "data: [DONE]\n\n"
        ).encode("utf-8")
        st, doc = native_boot._fold_image_sse(sse)
        self.assertEqual(st, 200)
        self.assertEqual(doc["usage"], usage)
        raw_doc = {"created": 1700000000, "data": [{"b64_json": "AAAA"}], "usage": usage}
        norm = native_boot._normalize_image_json(raw_doc, False, "https://chatgpt.com", "ua", None, 30.0)
        self.assertEqual(norm["usage"], usage)


    async def test_native_429_reads_rate_limits_and_escalates_retry_after(self):
        rpc, packet = self.bound_rpc()
        now = 1_800_000_000
        reset_at = now + 5400
        calls = []

        async def fake_request(method, params, timeout=18):
            if method == 'thread/start':
                return {'thread': {'id': 't-1', 'ephemeral': True}, 'isolatedDynamicTools': True}
            if method == 'thread/unsubscribe':
                return {}
            if method == 'turn/start':
                return {'turn': {'id': 'turn-1'}}
            if method == 'account/rateLimits/read':
                calls.append((method, params))
                return {
                    'rateLimitsByLimitId': {
                        'codex': {
                            'primary': {'windowDurationMins': 300, 'usedPercent': 100, 'resetsAt': reset_at},
                            'secondary': {'windowDurationMins': 10080, 'usedPercent': 42, 'resetsAt': now + 86400},
                        }
                    }
                }
            raise AssertionError(f'unexpected method {method}')

        async def fake_run(ctx, reply, started):
            reply.watch_quota(rpc, ctx.epoch)
            raise proto.Problem('native_rate_limited', 429, 60)

        self.pool.rpc = rpc
        self.pool.discard = lambda ctx: asyncio.sleep(0)
        self.pool.run_turn = fake_run

        with patch.object(slots.time, 'time', return_value=now), patch.object(rpc, 'request', side_effect=fake_request):
            reply = await asyncio.wait_for(self.pool.dispatch(self.req, 'rl-1', packet), 2.0)

        self.assertEqual(reply.status, 429)
        self.assertEqual(calls, [('account/rateLimits/read', {})])
        self.assertEqual(reply.headers.get('Retry-After'), '5400')
        self.assertEqual(reply.headers.get('x-codex-primary-used-percent'), '100')
        self.assertEqual(reply.headers.get('x-codex-primary-window-minutes'), '300')
        self.assertEqual(reply.headers.get('x-codex-primary-reset-at'), str(reset_at))
        self.assertEqual(self.pool.block_reason, 'native_rate_limited')
        self.assertLessEqual(self.pool.cooldown(), slots.MAX_LOCAL_RATE_LIMIT_COOLDOWN_SEC)
        self.assertGreaterEqual(self.pool.cooldown(), slots.MAX_LOCAL_RATE_LIMIT_COOLDOWN_SEC - 5)

    async def test_long_rate_limit_caps_local_cooldown_but_preserves_retry_after_and_overload(self):
        error = dict(codexErrorInfo='usageLimitExceeded', retryAfterSeconds=14400)
        reply = await self.run_request([event('thread/tokenUsage/updated'), event('error', willRetry=False, error=error)])
        self.assertEqual(reply.status, 429)
        self.assertEqual(reply.headers['Retry-After'], '14400')
        self.assertEqual(self.pool.block_reason, 'native_rate_limited')
        self.assertLessEqual(self.pool.cooldown(), slots.MAX_LOCAL_RATE_LIMIT_COOLDOWN_SEC)
        self.assertGreaterEqual(self.pool.cooldown(), slots.MAX_LOCAL_RATE_LIMIT_COOLDOWN_SEC - 5)

        pool2 = slots.SlotPool('offline-overload')
        pool2.rpc = FakeApp(pool2)
        pool2.rpc.batches.append([])
        async def fail_overload(ctx, r, started):
            raise proto.Problem('server_is_overloaded', 503, 7200)
        pool2.run_turn = fail_overload
        pool2.discard = lambda ctx: asyncio.sleep(0)
        res2 = await asyncio.wait_for(pool2.dispatch(self.req, 'ov-1', envelope()), 2.0)
        self.assertEqual(res2.status, 503)
        self.assertEqual(pool2.block_reason, 'server_is_overloaded')
        self.assertGreaterEqual(pool2.cooldown(), 7190)

    async def test_read_rate_limits_debounces_and_degrades_gracefully(self):
        pool = slots.SlotPool('test')
        rpc = pool.rpc
        now = 1_800_000_000
        calls = []

        async def failing_request(method, params, timeout=18):
            calls.append(method)
            raise proto.Problem('app_server_timeout', 504)

        with patch.object(slots.time, 'time', return_value=now):
            rpc.ready = True
            rpc.authenticated = True
            rpc.account = 'quota-owner'
            rpc.request = failing_request
            ok1 = await rpc.read_rate_limits(timeout=1.0)
            ok2 = await rpc.read_rate_limits(timeout=1.0)
            self.assertFalse(ok1)
            self.assertFalse(ok2)
            self.assertEqual(len(calls), 1)



class NativeMimicryTests(unittest.TestCase):
    def _load_boot(self):
        import importlib.util
        adapter_dir = Path(slots.__file__).resolve().parent
        candidates = (adapter_dir / "official" / "start.py", adapter_dir / "native_boot.py")
        target = next((p for p in candidates if p.is_file()), None)
        self.assertIsNotNone(target, "missing native_boot.py / official/start.py")
        spec = importlib.util.spec_from_file_location("vm2_native_boot_test", target)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_deterministic_installation_id_stable_v4_and_unique(self):
        import uuid
        boot = self._load_boot()
        a1 = boot._deterministic_installation_id("23f51ae5e3d7d1579d4b283cb3d1bcdf")
        a2 = boot._deterministic_installation_id("23f51ae5e3d7d1579d4b283cb3d1bcdf")
        b = boot._deterministic_installation_id("c88f24f0e3d7d1579d4b283cb3d1bcdf")
        self.assertEqual(a1, a2)
        self.assertNotEqual(a1, b)
        ua = uuid.UUID(a1)
        self.assertEqual(ua.version, 4)
        self.assertEqual(ua.variant, uuid.RFC_4122)
        self.assertEqual(a1, str(ua))

    def test_slot_user_agent_matches_codex_app_server_format(self):
        boot = self._load_boot()
        ua_deb = boot._slot_user_agent(
            'NAME="Debian GNU/Linux"\nVERSION_ID="12"\n',
            "x86_64",
            {"TERM": "xterm-256color", "VTE_VERSION": "7800"},
        )
        self.assertEqual(ua_deb, "codex_cli_rs/0.179.0 (Debian 12.0.0; x86_64) VTE/7800 (codex_cli_rs; 0.179.0)")
        self.assertNotIn("GNULinux", ua_deb)
        ua_ubu = boot._slot_user_agent(
            'NAME="Ubuntu"\nVERSION_ID="24.04"\n',
            "x86_64",
            {"TERM": "xterm-kitty", "KITTY_WINDOW_ID": "1"},
        )
        self.assertEqual(ua_ubu, "codex_cli_rs/0.179.0 (Ubuntu 24.4.0; x86_64) kitty (codex_cli_rs; 0.179.0)")
        ua_kon = boot._slot_user_agent(
            'NAME="Linux Mint"\nVERSION_ID="22.1"\n',
            "x86_64",
            {"TERM": "xterm-256color", "KONSOLE_VERSION": "240803"},
        )
        self.assertEqual(ua_kon, "codex_cli_rs/0.179.0 (Linux Mint 22.1.0; x86_64) Konsole/240803 (codex_cli_rs; 0.179.0)")
        ua_gh = boot._slot_user_agent(
            'NAME="Debian GNU/Linux"\nVERSION_ID="13"\n',
            "x86_64",
            {"TERM": "xterm-256color", "TERM_PROGRAM": "ghostty", "TERM_PROGRAM_VERSION": "1.1.3"},
        )
        self.assertEqual(ua_gh, "codex_cli_rs/0.179.0 (Debian 13.0.0; x86_64) ghostty/1.1.3 (codex_cli_rs; 0.179.0)")
        self.assertGreaterEqual(len(boot.TERMINAL_PROFILES), 10)

    def test_safe_app_user_agent_validates_and_falls_back(self):
        boot = self._load_boot()
        good = "codex_cli_rs/0.179.0 (Debian 12.0.0; x86_64) vscode/1.107.1 (codex_cli_rs; 0.179.0)"
        self.assertEqual(boot._safe_app_user_agent(good), good)
        for bad in (None, "", "curl/8.0", "codex_cli_rs/0.179.0 (unknown; x86_64)", "codex_cli_rs/0.179.0 (vm2api; x86_64)", "codex_cli_rs/0.179.0 (x)\n"):
            fb = boot._safe_app_user_agent(bad)
            self.assertTrue(fb.startswith("codex_cli_rs/0.179.0 ("))
            self.assertNotIn("vm2api", fb.lower())
            self.assertNotIn("unknown", fb.lower())

class Results(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.ok = []

    def addSuccess(self, case):
        super().addSuccess(case)
        self.ok.append(case._testMethodName)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adapter", type=Path, default=SNAPSHOT)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    path = args.adapter.resolve(strict=True)
    digests = {k+".py": hashlib.sha256((path/(k+".py")).read_bytes()).hexdigest() for k in MODULES}
    sys.path.insert(0, str(path))
    global proto, responses, slots
    import native_protocol as proto
    import native_responses as responses
    import slot_pool as slots
    if not all(Path(sys.modules[k].__file__).resolve().parent == path for k in MODULES):
        raise RuntimeError("adapter paths do not match")
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    with patch.object(asyncio, "create_subprocess_exec", side_effect=AssertionError("no child processes")):
        if not args.json:
            result = unittest.TextTestRunner(verbosity=2).run(suite)
        else:
            result = Results()
            suite.run(result)
            print(json.dumps(dict(adapter_sha256=digests, count=result.testsRun, passed=result.ok,
                                  failures=[c._testMethodName for c, _ in result.failures],
                                  errors=[c._testMethodName for c, _ in result.errors]),
                             ensure_ascii=False, indent=2))
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())

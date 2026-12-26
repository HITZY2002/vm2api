//! An expanded Responses history is useful for routing, policy, accounting and the next
//! snapshot. It is NOT the input to a pending App Server RPC. Across WS connections the
//! flat representation can lose a tools namespace or promote output images to user input.
use super::{AttemptDraft, GatewayError, SlotContext, Value, WireProtocol};
use gateway_proto::session_identity::{is_valid_previous_response_id, unwrap_ws_response_envelope};

fn is_tool_delta(input: &Value) -> bool {
    let Some(items) = input.as_array() else {
        return false;
    };
    let mut has_result = false;
    for item in items {
        match item.get("type").and_then(Value::as_str) {
            Some("custom_tool_call_output" | "function_call_output") => has_result = true,
            Some("additional_tools" | "agent_message") => {}
            Some("message") | None
                if matches!(
                    item.get("role").and_then(Value::as_str),
                    Some("developer" | "system")
                ) => {}
            _ => return false,
        }
    }
    has_result
}

/// Only the previous ID and bounds of an authenticated connection-local delta cross
/// the admission pipeline. Never serialize these hints as headers or body extensions.
pub struct NativeWsCallback {
    previous: String,
    len: usize,
    supplied_tools: bool,
    supplied_choice: bool,
}

impl NativeWsCallback {
    pub fn capture(id: &str, body: &serde_json::Map<String, Value>) -> Option<Self> {
        let input = body.get("input")?;
        if !is_tool_delta(input)
            || !is_valid_previous_response_id(id)
            || id.starts_with(super::super::PreviousResponseStore::WS_WARMUP_PREFIX)
        {
            return None;
        }
        Some(Self {
            previous: id.to_owned(),
            len: input.as_array()?.len(),
            supplied_tools: body.contains_key("tools"),
            supplied_choice: body.contains_key("tool_choice"),
        })
    }

    /// Connection replay appends the incoming input verbatim. Copy only the tail,
    /// never the expanded tool/image history. The live RPC owns the original tools
    /// (including additional_tools that do not appear in the inherited defaults).
    pub(super) fn delta(&self, raw: Option<&Value>) -> Result<Value, GatewayError> {
        let body = raw.and_then(Value::as_object).ok_or_else(conflict)?;
        let input = body.get("input").and_then(Value::as_array).ok_or_else(conflict)?;
        let start = input.len().checked_sub(self.len).ok_or_else(conflict)?;
        let tail = Value::Array(input[start..].to_vec());
        if !is_tool_delta(&tail) || body.contains_key("previous_response_id") {
            return Err(conflict());
        }
        let mut delta = serde_json::Map::new();
        for (key, value) in body {
            if key == "input"
                || (key == "tools" && !self.supplied_tools)
                || (key == "tool_choice" && !self.supplied_choice)
            {
                continue;
            }
            delta.insert(key.clone(), value.clone());
        }
        delta.insert("input".into(), tail);
        delta.insert("previous_response_id".into(), Value::String(self.previous.clone()));
        Ok(Value::Object(delta))
    }
}

pub(super) fn conflict() -> GatewayError {
    GatewayError::Blocked {
        http_status: 409,
        code: "native_callback_requires_original_context".into(),
        message: "Cannot safely resume the original tool call with this session or policy.".into(),
    }
}

/// Only the outbound builder sees this view. The original draft stays expanded and the
/// ordinary raw builder still enforces redaction, rewrites, prompt policy and stripping.
/// Ownership of the expanded snapshot was checked at admission, acquisition and expand_if.
pub(super) fn dispatch_view(
    native_only: bool,
    has_owner: bool,
    draft: &AttemptDraft,
    slot: &SlotContext,
    raw: Option<&Value>,
    connection_replay: bool,
) -> Result<Option<AttemptDraft>, GatewayError> {
    if !native_only
        || draft.facts().inbound_proto != WireProtocol::OpenAiResponses
        || !(connection_replay || draft.passthrough().responses_prev_expanded)
    {
        return Ok(None);
    }
    let Some(raw) = raw else {
        return Ok(None);
    };
    let (body, outer) = unwrap_ws_response_envelope(raw);
    if !body.get("input").is_some_and(is_tool_delta) {
        return Ok(None);
    }
    let Some(id) = body
        .get("previous_response_id")
        .or_else(|| outer.and_then(|v| v.get("previous_response_id")))
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|id| {
            is_valid_previous_response_id(id)
                && !id.starts_with(super::super::PreviousResponseStore::WS_WARMUP_PREFIX)
        })
    else {
        return Err(conflict());
    };
    if !has_owner || slot.slot_switched || slot.session_purified || slot.redaction_enabled {
        return Err(conflict());
    }
    let mut view = draft.clone();
    let passthrough = view.passthrough_mut();
    passthrough.responses_prev_expanded = false;
    passthrough.previous_response_id = Some(id.to_owned());
    Ok(Some(view))
}

#[cfg(test)]
mod tests {
    use super::*;
    use gateway_ir::{NormalizedFlatRequest, RoutingFacts, TargetChannel};
    use gateway_platform::codex_oauth::{CodexKernelEnvelopeConfig, CodexOAuthBuilder};
    use gateway_platform::PlatformBuilder;
    use serde_json::json;
    use std::sync::Arc;

    fn expanded(proto: WireProtocol) -> AttemptDraft {
        let mut req = NormalizedFlatRequest::new(RoutingFacts::new(proto, "gpt-5.4", true));
        req.passthrough.responses_prev_expanded = true;
        req.items.push(gateway_ir::FlatItem::user_text(0, "previous user"));
        req.after_parse();
        AttemptDraft::from_shared(Arc::new(req))
    }

    fn slot() -> SlotContext {
        SlotContext::new(TargetChannel::CodexOAuth, "slot-a")
    }

    #[test]
    fn native_callback_restores_local_id_and_only_the_submitted_tail() {
        let previous = "resp_vm2_local";
        let out = json!({"type":"function_call_output","call_id":"call_a","output":[
            {"type":"input_image","image_url":"data:image/png;base64,aA=="}
        ]});
        let note = json!({"role":"developer","content":"note"});
        let submitted = json!({"input":[out,note]});
        let cb = NativeWsCallback::capture(previous, submitted.as_object().unwrap()).unwrap();
        let mut body = json!({"input":[{"role":"user","content":"history"},out,note],
                              "tools":[],"tool_choice":"required","prompt_cache_key":"thread"});
        let delta = cb.delta(Some(&body)).unwrap();
        assert_eq!(delta["input"],submitted["input"]);
        assert_eq!(delta["previous_response_id"],previous);
        assert_eq!(delta["prompt_cache_key"],"thread");
        assert!(delta.get("tools").is_none() && delta.get("tool_choice").is_none());
        let from_client = NativeWsCallback::capture(previous, delta.as_object().unwrap()).unwrap();
        assert_eq!(from_client.len,2);
        let supplied = json!({"input":[out,note],"tools":[],"tool_choice":"required"});
        let explicit = NativeWsCallback::capture(previous, supplied.as_object().unwrap()).unwrap();
        assert_eq!(explicit.delta(Some(&body)).unwrap()["tool_choice"],"required");
        assert_eq!(explicit.delta(Some(&body)).unwrap()["tools"],json!([]));
        let mut d = expanded(WireProtocol::OpenAiResponses);
        d.passthrough_mut().responses_prev_expanded = false;
        let s = slot();
        let wire = dispatch_view(true,true,&d,&s,Some(&delta),true).unwrap().unwrap();
        assert_eq!(wire.passthrough().previous_response_id.as_deref(),Some(previous));
        assert!(d.passthrough().previous_response_id.is_none());
        assert!(dispatch_view(true,false,&d,&s,Some(&delta),true).is_err());
        body["input"] = json!([out]);
        assert!(cb.delta(Some(&body)).is_err());
        body["input"] = json!([out,{"role":"user","content":"other"}]);
        assert!(cb.delta(Some(&body)).is_err());
        assert!(cb.delta(Some(&delta)).is_err());
    }

    #[test]
    fn native_callback_local_hint_skips_warmups_and_full_resends() {
        let out = json!({"type":"custom_tool_call_output","call_id":"call_a","output":"x"});
        let submitted = json!({"input":[out]});
        for invalid in ["resp_warmup_1234","invalid",""] {
            assert!(NativeWsCallback::capture(invalid,submitted.as_object().unwrap()).is_none());
        }
        for input in [json!([]),json!([{"role":"user","content":"new"}]),
                      json!([{"type":"custom_tool_call","call_id":"call_a"},out])] {
            let body = json!({"input":input});
            assert!(NativeWsCallback::capture("resp_vm2_local",body.as_object().unwrap()).is_none());
        }
    }

    #[test]
    fn native_callback_keeps_custom_and_image_deltas_without_changing_history() {
        let d = expanded(WireProtocol::OpenAiResponses);
        let s = slot();
        let id = "resp_vm2_test";
        let input = json!([
            {"type":"additional_tools", "tools":[]},
            {"type":"custom_tool_call_output", "call_id":"call_1", "output":"result"},
            {"type":"message", "role":"developer", "content":"a note"},
            {"type":"agent_message", "message":"ready"},
            {"type":"function_call_output", "call_id":"call_2", "output":[
                {"type":"input_text", "text":"image"},
                {"type":"input_image", "image_url":"data:image/png;base64,aA=="}
            ]}
        ]);
        for raw in [
            json!({"previous_response_id":id, "input":input, "api_key":"removed"}),
            json!({"type":"response.create", "previous_response_id":id,
                   "response":{"input":input}}),
            json!({"type":"response.create", "response":{"previous_response_id":id,
                   "input":input}}),
        ] {
            let view = dispatch_view(true, true, &d, &s, Some(&raw), false).unwrap().unwrap();
            assert!(!view.passthrough().responses_prev_expanded);
            let builder = CodexOAuthBuilder::new().with_envelope_config(CodexKernelEnvelopeConfig {
                raw_inbound_body: Some(raw),
                ..Default::default()
            });
            let payload = builder.fill(&view, &s).unwrap().payload;
            assert!(payload.is_raw_passthrough());
            let env = builder.build_kernel_envelope(&view, &s, payload);
            assert_eq!(env.session.previous_response_id.as_deref(), Some(id));
            let wire = serde_json::to_value(env.body).unwrap();
            assert_eq!(wire["input"], input);
            assert!(wire.get("api_key").is_none());
            assert!(wire.get("tools").is_none());
            assert!(d.passthrough().previous_response_id.is_none());
            assert!(d.passthrough().responses_prev_expanded);
            assert_eq!(d.items().len(), 1);
        }
    }

    #[test]
    fn native_callback_rejects_unbound_reset_or_redacted_delta() {
        let d = expanded(WireProtocol::OpenAiResponses);
        let raw = json!({"previous_response_id":"resp_vm2_test", "input":[
            {"type":"custom_tool_call_output", "call_id":"call_1", "output":"ok"}
        ]});
        let s = slot();
        for (owner, ctx) in [
            (false, s.clone()),
            (true, SlotContext { slot_switched: true, ..s.clone() }),
            (true, SlotContext { session_purified: true, ..s.clone() }),
            (true, SlotContext { redaction_enabled: true, ..s.clone() }),
        ] {
            let e = dispatch_view(true, owner, &d, &ctx, Some(&raw), false).unwrap_err();
            assert_eq!(e.http_status(), 409);
        }
        for prev in ["", "invalid", "resp_warmup_1234"] {
            let mut bad = raw.clone();
            bad["previous_response_id"] = json!(prev);
            assert!(dispatch_view(true, true, &d, &s, Some(&bad), false).is_err());
        }
    }

    #[test]
    fn native_callback_leaves_other_protocols_history_and_plain_input_alone() {
        let mut d = expanded(WireProtocol::OpenAiResponses);
        let s = slot();
        let item = json!({"type":"function_call_output", "call_id":"call_a", "output":"ok"});
        let raw = json!({"previous_response_id":"resp_vm2_test", "input":[item]});
        let untouched = |enabled, draft: &AttemptDraft, body: &Value| {
            dispatch_view(enabled, true, draft, &s, Some(body), false).unwrap().is_none()
        };
        assert!(untouched(false, &d, &raw));
        assert!(untouched(true, &expanded(WireProtocol::OpenAiChat), &raw));
        for input in [
            json!([]), json!("text"), json!([{"role":"developer", "content":"a"}]),
            json!([item, {"role":"user", "content":"new turn"}]),
            json!([{"type":"function_call", "call_id":"call_a"}, item]),
            json!([{"type":"reasoning"}, item]),
        ] {
            let mut other = raw.clone();
            other["input"] = input;
            assert!(untouched(true, &d, &other));
        }
        d.passthrough_mut().responses_prev_expanded = false;
        assert!(untouched(true, &d, &raw));
    }

    #[test]
    fn native_callback_never_uses_rebuilt_history_as_a_policy_fallback() {
        let mut d = expanded(WireProtocol::OpenAiResponses);
        d.passthrough_mut().extra_fields.insert("pool_prompt_text".into(), json!("policy"));
        let raw = json!({"previous_response_id":"resp_vm2_test", "input":[
            {"type":"function_call_output", "call_id":"call_a", "output":"result"}
        ]});
        let s = slot();
        let view = dispatch_view(true, true, &d, &s, Some(&raw), false).unwrap().unwrap();
        let builder = CodexOAuthBuilder::new().with_envelope_config(CodexKernelEnvelopeConfig {
            raw_inbound_body: Some(raw),
            ..Default::default()
        });
        assert!(!builder.fill(&view, &s).unwrap().payload.is_raw_passthrough());
        assert_eq!(conflict().http_status(), 409);
    }
}

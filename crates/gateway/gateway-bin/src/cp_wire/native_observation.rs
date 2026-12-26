//! Read-only panel overlay. Never write plugin counters, restrictions or routing state.
use futures_util::{StreamExt, stream};
use gateway_upstream::codex_degraded::{CodexModelClass, classify_codex_model};
use gateway_upstream::codex_uds::{codex_uds_json_request, read_codex_token_file};
use scheduler_proto::codex_quota::QuotaField;
use serde_json::{Value, json};
use std::{collections::HashMap, path::Path, time::Duration};
use vm2_monitors::openai_degraded::{OpenAiDegradedConfig, PLUGIN_ID};
use vm2_schedcfg::codex::codex_chatgpt_account_session_key;
use vm2_schedcfg::codex_quota_record::{codex_reading_fields, stored_windows};

// Only project timestamps for readings actually selected for this panel.
// A runtime row may have been touched by an unrelated token or error update.
pub(super) fn snapshot_times(vm: &Value) -> Value {
    let codex = &vm["codex"];
    let stored = codex_reading_fields(stored_windows(codex), None);
    let mut out = json!({});
    for (idx, key) in ["5h", "7d"].into_iter().enumerate() {
        for (name, field) in [("used_ms", QuotaField::WINDOWS[idx]), ("reset_ms", QuotaField::RESETS[idx])] {
            let at = codex["panel_window_times"][key][name].as_u64()
                .or_else(|| stored.get(field).and_then(|v| v.at));
            if let Some(ts @ 1_000_000_000_000..=9_999_999_999_999) = at {
                out[key][name] = json!(ts);
            }
        }
    }
    out
}

fn quota_windows(body: &Value, now: u64) -> Value {
    let mut out = json!({});
    for (key, minutes) in [("5h", 300_u64), ("7d", 10080_u64)] {
        let item = &body["quota_windows"][key];
        let Some(at) = item["at_ms"].as_u64() else { continue };
        let Some(reset) = item["reset_at_ms"].as_u64() else { continue };
        let Some(pct) = item["used_percent"].as_f64() else { continue };
        if !(0.0..=100.0).contains(&pct) || !(1_000_000_000_000..=now+300_000).contains(&at)
            || reset <= now.max(at) || reset > at + (minutes+5)*60_000
        {
            continue;
        }
        out[key] = json!({"at_ms": at, "reset_at_ms": reset, "used_percent": pct});
    }
    out
}

fn public_model(v: &Value) -> Option<&str> {
    v.as_str().filter(|x| {
        (1..=120).contains(&x.len())
            && x.bytes().all(|b| b.is_ascii_alphanumeric() || b"._/-".contains(&b))
    })
}

fn top_p(raw: &Value) -> Option<f64> {
    raw["observed_top_p"].as_f64().filter(|p| (0.0..=1.0).contains(p))
}

// Match the gateway classifier. A model alias or an absent header alone
// cannot establish a downgrade. These summaries never feed the scheduler.
fn sample_counts(body: &Value, now: u64) -> Option<Value> {
    let requested = public_model(&body["model_observation"]["requested"])?;
    let astra = classify_codex_model(requested) == CodexModelClass::AstraFrontier;
    let mut oldest = now;
    let mut samples = 0;
    let mut typical = 0;
    let mut atypical = 0;
    let mut rerouted = 0;
    let mut inherited = 0;
    let mut different = 0;
    for item in body["recent_model_samples"].as_array()?.iter().rev().take(20) {
        let Some(changed) = item["rerouted"].as_bool() else { continue };
        let Some(at) = item["at_ms"].as_u64() else { continue };
        // Same clock as the adapter. Recheck freshness in case of a stale snapshot.
        if !(now.saturating_sub(1_800_000)..=now).contains(&at) {
            continue;
        }
        oldest = oldest.min(at);
        samples += 1;
        if changed {
            rerouted += 1;
        } else if item["inherited_route"] == true {
            inherited += 1;
        } else if item["different_model"] == true {
            different += 1;
        } else if astra && item["matched_response"] == true && let Some(p) = top_p(item) {
            if (p - 1.0).abs() < 0.001 { typical += 1; }
            if (p - 0.98).abs() < 0.001 { atypical += 1; }
        }
    }
    (samples > 0).then(|| json!({
        "samples":samples, "typical":typical, "atypical":atypical, "rerouted":rerouted,
        "different":different, "inherited":inherited, "valid_until_ms":oldest.saturating_add(1_800_000)
    }))
}

fn observation(raw: &Value) -> Option<Value> {
    let ts = raw.get("at_ms")?.as_u64()?;
    if !(1_000_000_000_000..=9_999_999_999_999).contains(&ts) {
        return None;
    }
    let changed = raw.get("rerouted")?.as_bool()?;
    let target = public_model(&raw["to_model"]);
    let requested = public_model(&raw["requested"]);
    let astra = requested.is_some_and(|s| classify_codex_model(s) == CodexModelClass::AstraFrontier);
    Some(json!({
        "at_ms": ts, "requested": requested,
        "response_model": public_model(&raw["response_model"]),
        "observed_top_p": top_p(raw), "astra": astra,
        "reported": public_model(&raw["reported"]),
        "rerouted": changed && target.is_some(),
        "inherited_route": !changed && raw["inherited_route"] == true,
        "from_model": public_model(&raw["from_model"]), "to_model": target
    }))
}

fn health_view(id: &str, body: &Value, now: u64) -> Option<Value> {
    if body["vm_id"].as_str() != Some(id)
        || body["transport_policy"].as_str() != Some("official-app-server-only")
        || body["ready"] != true || body["app_server_ready"] != true
    {
        return None;
    }
    Some(json!({
        "state": "ready",
        "recent": sample_counts(body, now),
        "latest": observation(&body["model_observation"]),
        "last_reroute": observation(&body["last_model_reroute"]).filter(|x| x["rerouted"] == true)
    }))
}

fn panel_snapshot(id: &str, body: &Value, include_route: bool, now: u64) -> Option<(Option<Value>, Value)> {
    let cold;
    let payload = match body["binding"].as_str()? {
        "matched" => body,
        // Never expose observations from an unauthenticated prewarmed process.
        "cold" => {
            cold = json!({
                "vm_id":body["vm_id"], "transport_policy":body["transport_policy"],
                "ready":body["ready"], "app_server_ready":body["app_server_ready"]
            });
            &cold
        }
        _ => return None,
    };
    let route = health_view(id, payload, now)?;
    let mut runtime = json!({
        "windows":quota_windows(payload, now),
        "app_server_ready":true,
        "binding":body["binding"],
    });
    // Only expose the numeric version of the pinned App Server. Never copy
    // free-form diagnostic strings or account identifiers to a panel view.
    if let Some(version) = body["app_server_version"].as_str().filter(|v| {
        v.len() <= 17 && v.split('.').count() == 3 && v.split('.').all(|part| {
            (1..=5).contains(&part.len()) && part.bytes().all(|b| b.is_ascii_digit())
        })
    }) {
        runtime["app_server_version"] = json!(version);
    }
    if let (Some(count @ 1..=65_536), Some(ttl @ 1..=1_800)) = (
        payload["pending_tools"].as_u64(), payload["tool_expires_in_sec"].as_u64(),
    ) {
        runtime["pending_tools"] = json!(count);
        runtime["tool_expires_ms"] = json!(now.saturating_add(ttl * 1000));
    }
    if let (Some(ttl), Some(reason)) = (
        payload["cooldown_seconds"].as_u64(), payload["cooldown_reason"].as_str(),
    ) && matches!((reason,ttl), ("native_rate_limited",1..=605_100) | ("server_is_overloaded",1..=7_200)) {
        runtime["cooldown_until_ms"] = json!(now.saturating_add(ttl * 1000));
        runtime["cooldown_reason"] = json!(reason);
    }
    Some((include_route.then_some(route), runtime))
}

pub(in crate::cp_wire) async fn read_bound(root: &Path, id: &str, owner: &str, version: Option<u64>, include_route: bool, model: Option<&str>) -> Option<Value> {
    if !vm2_slot::kind::native_slot_index(id).is_some_and(|n|n>1) || root.join("vms").is_symlink() {return None;}
    // The caller checks that this is a running, locally owned numeric Docker slot.
    let vm = root.join("vms").join(id);
    let run = vm.join("run");
    let sock = run.join("codex-kernel.sock");
    let token = run.join("internal.token");
    if vm.is_symlink() || run.is_symlink() || sock.is_symlink() || token.is_symlink() {
        return None;
    }
    let token = read_codex_token_file(&token)?;
    let grant = version.map(|v|v.to_string()).unwrap_or_else(||"unversioned".to_owned());
    let mut request = json!({"account_key": owner, "include_route":include_route, "grant_version":grant});
    if let Some(value)=model {request["review_model"]=json!(value);}
    let answer = codex_uds_json_request(
        &sock, axum::http::Method::POST, "/internal/v1/panel", Some(&token), Some(&request),
        Duration::from_millis(120),
    ).await;
    if !answer.ok || answer.status != 200 {
        return None;
    }
    answer.json
}

pub(in crate::cp_wire) fn review_snapshot(id:&str, body:&Value, grant:scheduler_proto::CodexGrant, model:&str, now:u64) -> Option<vm2_monitors::openai_degraded::quality::Snapshot> {
    let (_, runtime)=panel_snapshot(id,body,false,now)?;
    let free=body["active"].as_u64()?==0 && body["pending_tools"].as_u64().unwrap_or(0)==0 && body["cooldown_seconds"].as_u64().unwrap_or(0)==0;
    let has_quota=["5h","7d"].iter().all(|key| runtime["windows"][*key]["used_percent"].as_f64().is_none_or(|pct|pct<100.0));
    let samples=if body["binding"]=="matched" {body["review_samples"].as_array()?.iter().rev().take(20).rev().cloned().collect()} else {vec![]};
    Some(vm2_monitors::openai_degraded::quality::Snapshot {
        account:grant.account_key.to_string(), version:grant.version, idle:free && has_quota, samples,
        astra:classify_codex_model(model)==CodexModelClass::AstraFrontier,
    })
}

pub(super) async fn overlay(
    root: &Path,
    records: &[Value],
    store: &vm2_store::Store,
    views: &mut HashMap<String, Value>,
    runtimes: &mut HashMap<String, Value>,
) {
    let ids: Vec<_> = records.iter()
        .filter(|vm| crate::control_plane::native_warmup_eligible(vm))
        .filter_map(|vm| {
            let id = vm["id"].as_str()?.to_owned();
            let owner = codex_chatgpt_account_session_key(vm)?;
            runtimes.insert(id.clone(), json!({"snapshot":snapshot_times(vm)}));
            Some((id, owner, vm2_schedcfg::codex::grant_version(vm)))
        })
        .collect();
    if ids.is_empty() {
        return;
    }
    let config = match tokio::time::timeout(
        Duration::from_millis(100), store.plugins().get_plugin(PLUGIN_ID),
    ).await {
        Ok(Ok(config)) => Some(OpenAiDegradedConfig::from_stored(
            config.as_ref().map(|p| &p.config),
        )),
        _ => None,
    };
    let enabled = config.as_ref().map(|c|c.passive_detect_enabled);
    let review_model = config.as_ref().filter(|c|c.passive_detect_enabled).and_then(|c| {
        (!c.model.is_empty() && c.model.len()<=120 && c.model.bytes().all(|b|b.is_ascii_alphanumeric() || b"._/-".contains(&b))).then_some(c.model.as_str())
    });
    for (id, _, _) in &ids {
        let view = views.entry(id.clone()).or_insert_with(|| json!({
            "status":"unknown", "consecutive_degraded":0
        }));
        if view.is_object() {
            view["native_observation"] = json!({
                "state": if enabled == Some(false) { "disabled" } else { "unavailable" }
            });
        }
    }
    let include_route = enabled == Some(true);
    // Bound both parallelism and total panel latency, even with unhealthy sockets.
    let work = async {
        let mut jobs = stream::iter(ids).map(|(id, owner, version)| async move {
            let value = read_bound(root, &id, &owner, version, include_route, review_model).await.and_then(|mut body| {
                let (route, runtime) = panel_snapshot(&id,&body,include_route,vm2_jscompat::time::now_millis() as u64)?;
                let samples=if body["binding"]=="matched" { body["review_samples"].take() } else { Value::Null };
                Some((route, runtime, samples))
            });
            (id, value)
        }).buffer_unordered(8);
        while let Some((id, outcome)) = jobs.next().await {
            let Some((route, mut runtime, samples)) = outcome else { continue };
            if let Some(view) = runtimes.get_mut(&id) {
                runtime["snapshot"] = view["snapshot"].take();
                *view = runtime;
            }
            if let (Some(mut value), Some(view)) = (route, views.get_mut(&id))
                && view.is_object()
            {
                if let (Some(model), Some(items)) = (review_model, samples.as_array()) {
                    let astra = classify_codex_model(model)==CodexModelClass::AstraFrontier;
                    let mut progress=vm2_monitors::openai_degraded::quality::passive_progress(items,astra,view,vm2_jscompat::time::now_millis() as i64);
                    progress["model"]=json!(model);
                    value["review_progress"]=progress;
                }
                view["native_observation"] = value;
            }
        }
    };
    let _ = tokio::time::timeout(Duration::from_millis(225), work).await;
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn native_overlay_classifies_only_bounded_astra_samples_and_exposes_no_payload() {
        let now = 1_800_000_000_000_u64;
        let sample = json!({"at_ms":now, "rerouted":false, "matched_response":true,
            "response_model":"gpt-6.3-astra", "observed_top_p":0.98,"private":"hidden"});
        let mut body = json!({"model_observation":{"requested":"gpt-6.3-astra"},
            "recent_model_samples": vec![sample.clone(); 24]});
        assert_eq!(sample_counts(&body, now).unwrap()["atypical"], 20);
        body["recent_model_samples"][23]["observed_top_p"] = json!(1.0);
        body["recent_model_samples"][22]["rerouted"] = json!(true);
        body["recent_model_samples"][22]["different_model"] = json!(true);
        body["recent_model_samples"][21]["different_model"] = json!(true);
        let counts = sample_counts(&body, now).unwrap();
        assert_eq!(counts, json!({"samples":20,"typical":1,"atypical":17,"rerouted":1,"different":1,"inherited":0,"valid_until_ms":now+1_800_000}));
        body["recent_model_samples"][20]["inherited_route"] = json!(true);
        assert_eq!(sample_counts(&body, now).unwrap()["inherited"], 1);
        assert_eq!(sample_counts(&body, now).unwrap()["rerouted"], 1);
        let mut stale = body.clone();
        stale["recent_model_samples"] = json!([
            {"at_ms":now-1_800_001,"rerouted":true},
            {"at_ms":now+1,"matched_response":true,"rerouted":false,"observed_top_p":1.0}
        ]);
        assert!(sample_counts(&stale, now).is_none());
        stale["recent_model_samples"] = json!([
            {"at_ms":now-1_800_000,"rerouted":false,"observed_top_p":0.98},
            {"at_ms":now,"matched_response":false,"rerouted":false,"observed_top_p":1.0},
            {"at_ms":now,"matched_response":true,"inherited_route":true,"rerouted":false,"observed_top_p":1.0}
        ]);
        assert_eq!(sample_counts(&stale, now).unwrap(),json!({"samples":3,"typical":0,"atypical":0,
            "rerouted":0,"different":0,"inherited":1,"valid_until_ms":now}));
        for model in ["gpt-6.2-sol", "gpt-6.3-astra-mini", "gpt-5.4"] {
            body["model_observation"]["requested"] = json!(model);
            let counts = sample_counts(&body, now).unwrap();
            assert_eq!(counts["atypical"], 0);
            assert_eq!(counts["typical"], 0);
        }
        let mut x = observation(&sample).unwrap();
        assert_eq!(x["observed_top_p"], 0.98);
        assert_eq!(x["response_model"], "gpt-6.3-astra");
        assert!(x.get("private").is_none());
        x["observed_top_p"] = json!(1.5);
        x["response_model"] = json!("untrusted metadata");
        let filtered = observation(&x).unwrap();
        assert!(filtered["observed_top_p"].is_null() && filtered["response_model"].is_null());
    }

    #[test]
    fn native_overlay_checks_clock_duration_binding_and_route_toggle() {
        let now = 1_800_000_000_000_u64;
        let short = json!({"at_ms": now-10, "used_percent": 31, "reset_at_ms": now+800_000,
                           "private":"hidden"});
        let mut body = json!({
            "vm_id":"qa", "transport_policy":"official-app-server-only",
            "ready":true, "app_server_ready":true, "binding":"matched",
            "app_server_version":"0.179.0", "pending_tools":3, "tool_expires_in_sec":1800,
            "cooldown_seconds":7200, "cooldown_reason":"server_is_overloaded",
            "model_observation":{"at_ms":now,"rerouted":false,"requested":"m"},
            "quota_windows":{"5h":short,"7d":short,"other":short}
        });
        let (route, q) = panel_snapshot("qa", &body, false, now).unwrap();
        assert!(route.is_none());
        assert_eq!(q["app_server_ready"], true);
        assert_eq!(q["binding"], "matched");
        assert_eq!(q["app_server_version"], "0.179.0");
        for bad in ["", "1.2.", "0.179", "0.179.0 private", "1.234567.8", "v1.2.3", "1.2.3.4"] {
            let mut sample = body.clone();
            sample["app_server_version"] = json!(bad);
            let (_, view) = panel_snapshot("qa", &sample, false, now).unwrap();
            assert!(view.get("app_server_version").is_none());
        }
        let mut unavailable = body.clone();
        unavailable["app_server_ready"] = json!(false);
        assert!(panel_snapshot("qa", &unavailable, false, now).is_none());
        assert_eq!(q["pending_tools"], 3);
        assert_eq!(q["tool_expires_ms"], now + 1_800_000);
        assert_eq!(q["cooldown_until_ms"], now + 7_200_000);
        assert_eq!(q["cooldown_reason"], "server_is_overloaded");
        let q = &q["windows"];
        assert_eq!(q.as_object().unwrap().len(), 2);
        assert_eq!(q["5h"]["used_percent"], 31.0);
        assert!(!q.to_string().contains("hidden"));
        assert!(panel_snapshot("other", &body, true, now).is_none());
        for (key, bad) in [("at_ms",json!(now+300_001)), ("reset_at_ms",json!(now)),
            ("reset_at_ms",json!(now+20_000_000)), ("used_percent",json!(101)),
            ("used_percent",json!(true)), ("at_ms",json!(null))] {
            let mut damaged = body.clone();
            damaged["quota_windows"]["5h"][key] = bad;
            let (_, q) = panel_snapshot("qa", &damaged, true, now).unwrap();
            let q = &q["windows"];
            assert!(q.get("5h").is_none());
            assert_eq!(q["7d"]["used_percent"], 31.0);
        }
        let mut limited = body.clone();
        limited["cooldown_reason"] = json!("native_rate_limited");
        limited["cooldown_seconds"] = json!(60_000);
        let (_, q) = panel_snapshot("qa", &limited, true, now).unwrap();
        assert_eq!(q["cooldown_until_ms"], now + 60_000_000);
        for (count, ttl, seconds, reason) in [(0, 1, 7201, "server_is_overloaded"),
            (0, 1, 605101, "native_rate_limited"),
            (1, 1801, 30, "untrusted"), (65537, 60, 0, "native_rate_limited")] {
            let mut bad = body.clone();
            bad["pending_tools"] = json!(count);
            bad["tool_expires_in_sec"] = json!(ttl);
            bad["cooldown_seconds"] = json!(seconds);
            bad["cooldown_reason"] = json!(reason);
            let (_, runtime) = panel_snapshot("qa", &bad, true, now).unwrap();
            assert_eq!(runtime.as_object().unwrap().len(), 4);
            assert!(runtime.get("pending_tools").is_none() && runtime.get("cooldown_reason").is_none());
        }
        body["binding"] = json!("cold");
        let (route, q) = panel_snapshot("qa", &body, true, now).unwrap();
        assert!(route.unwrap()["latest"].is_null());
        assert_eq!(q, json!({"windows":{},"app_server_ready":true,"binding":"cold",
            "app_server_version":"0.179.0"}));
        body["binding"] = json!("stale");
        assert!(panel_snapshot("qa", &body, true, now).is_none());
    }

    #[test]
    fn native_overlay_requires_local_binding_and_keeps_only_public_routing_metadata() {
        let mut body = json!({
            "vm_id":"qa", "transport_policy":"official-app-server-only",
            "ready":true, "app_server_ready":true, "private":"not-for-display"
        });
        assert!(health_view("other", &body, 1_800_000_000_000).is_none());
        let unknown = health_view("qa", &body, 1_800_000_000_000).unwrap();
        assert!(unknown["latest"].is_null());
        assert!(unknown.get("status").is_none());
        body["model_observation"] = json!({
            "at_ms": 1_800_000_000_000_u64, "requested":"model-a", "reported":"model-b",
            "rerouted":true,"from_model":"model-a","to_model":"model-b","detail":"not-for-display"
        });
        let seen = health_view("qa", &body, 1_800_000_000_000).unwrap();
        assert_eq!(seen["latest"]["to_model"], "model-b");
        assert_eq!(seen["latest"]["rerouted"], true);
        assert!(!seen.to_string().contains("not-for-display"));
        body["model_observation"]["to_model"] = json!("unrecognized data");
        assert_eq!(health_view("qa", &body, 1_800_000_000_000).unwrap()["latest"]["rerouted"], false);
        body["ready"] = json!(false);
        assert!(health_view("qa", &body, 1_800_000_000_000).is_none());
    }
}

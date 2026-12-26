//! Optional integration contract. The companion test runner supplies a private UDS,
//! disposable PostgreSQL, an unmodified App Server and an isolated model fixture.
#![cfg(unix)]
#[allow(dead_code)]
#[path = "e2e_gateway/fixtures/mod.rs"]
mod fixtures;

use fixtures::pg::{TestPg, seed_e2e_pg};
use fixtures::ws::{
    open_raw_responses_ws, rfc6455_read_server_text, rfc6455_write_masked_text,
};
use axum::body::Body;
use axum::http::{Method, Request, StatusCode, header};
use compact_str::CompactString;
use gateway_bin::{
    DATAPLANE_NODE_TYPES, GatewayConfig, GatewayHttpState, GatewayRole, HandoverCoordinator,
    WiredGatewayRuntime, build_gateway_router,
};
use gateway_store::{AuthStoreConfig, DbBackend, GatewayAuthStore};
use http_body_util::BodyExt;
use scheduler_core::{EngineOptions, SchedulerEngine};
use scheduler_proto::{
    BackendNodeConfig, BootstrapRequest, ConfigSnapshot, MemberRole, NodeCapacityConfig, NodeType,
    PoolConfig, PoolMemberConfig, Provider, Role, WeightTierMode,
};
use serde_json::{Value, json};
use std::{fs, path::PathBuf, sync::Arc, time::Duration};
use tower::ServiceExt;
use tracing_subscriber::util::SubscriberInitExt;

async fn exchange(tcp: &mut tokio::net::TcpStream, req: Value) -> (Value, Vec<String>) {
    rfc6455_write_masked_text(tcp, &req.to_string()).await;
    let mut kinds = vec![];
    let start = std::time::Instant::now();
    let delayed = std::env::var_os("NATIVE_SLOW_FIXTURE").is_some();
    let timeout = Duration::from_secs(if delayed { 165 } else { 16 });
    loop {
        let raw = tokio::time::timeout(timeout, rfc6455_read_server_text(tcp))
            .await.expect("native WS did not complete");
        let ev: Value = serde_json::from_str(&raw).unwrap();
        if delayed {
            println!("QA_EVT {} {}", start.elapsed().as_millis(), ev["type"].as_str().unwrap_or("?"));
        }
        assert!(!matches!(ev["type"].as_str(),Some("response.progress"|"response.keepalive")));
        match ev["type"].as_str().unwrap() {
            "response.completed" => return (ev["response"].clone(), kinds),
            "error" | "response.failed" => panic!("fixture WS error: {ev}"),
            other => kinds.push(other.to_owned()),
        }
        assert!(kinds.len() < 100);
    }
}

fn fn_def() -> Value {
    json!({
        "type":"function", "name":"weather", "description":"Read weather",
        "parameters":{"type":"object","properties":{"city":{"type":"string"}},
        "required":["city"],"additionalProperties":false}, "strict":true
    })
}

#[tokio::test]
#[ignore = "requires isolated tests/native_gateway.py"]
async fn native_bridge_roundtrip_websocket_responses_and_chat() {
    assert_eq!(std::env::var("VM2_NATIVE_ONLY").unwrap(), "1");
    let _trace = tracing_subscriber::fmt()
        .with_max_level(tracing::Level::WARN)
        .with_ansi(false)
        .with_test_writer()
        .set_default();
    let pg = TestPg::open("native_bridge").await.unwrap();
    let root = PathBuf::from("/native-test");
    assert!(root.join("vms/cvm1/run/codex-kernel.sock").exists());
    let config = root.join("config/routing.json");
    fs::create_dir_all(config.parent().unwrap()).unwrap();
    fs::create_dir_all(root.join("data")).unwrap();
    fs::write(&config, r#"{"claude_code_only":false}"#).unwrap();
    let engine = Arc::new(SchedulerEngine::new(EngineOptions::default()));
    engine.set_dataplane_owned_node_types(&DATAPLANE_NODE_TYPES);
    let raw_key = "isolated-fixture-only";
    let cfg = GatewayConfig {
        project_root: root.clone(),
        data_dir: root.join("data"),
        routing_file: config,
        db_driver: DbBackend::Postgres,
        database_url: Some(pg.url.clone()),
        pg_pool_max: 4,
        ..Default::default()
    };
    seed_e2e_pg(&pg.pool, raw_key, "http://127.0.0.1:1").await;
    pg.pool.get().await.unwrap().execute(
        "DELETE FROM api_key_pool_bindings WHERE api_key_id = 'ak_e2e_1'", &[],
    ).await.unwrap();
    let mut wired = WiredGatewayRuntime::open(&cfg, Arc::clone(&engine)).await.unwrap();
    assert!(engine.health().bootstrapped, "isolated scheduler must hydrate before client requests");
    engine.bootstrap(BootstrapRequest {
        controller_epoch: CompactString::const_new("ep-ws"),
        role: Role::Leader,
        config_version: Some(1),
        config_snapshot: ConfigSnapshot {
            config_version: 1,
            nodes: vec![BackendNodeConfig {
                node_key: CompactString::const_new("codex_vm:cvm1"),
                node_type: NodeType::CodexVm,
                node_id: CompactString::const_new("cvm1"),
                provider: Provider::Openai,
                protocol: None,
                owner_id: None,
                plan_tier: None,
                weight_tier_mode: WeightTierMode::Manual,
                weight_tier: 9,
                auto_weight_tier: None,
                sub_weight: 10,
                supported_models: vec![],
                capacity: NodeCapacityConfig {
                    max_concurrency: 4,
                    ..Default::default()
                },
                enabled: true,
                temp_unschedulable_until_ms: None,
                temp_unschedulable_reason: None,
                quota_override: None,
                model_allowlist: vec![],
                active_hours_window: None,
                account_session_key: None,
                has_spendable_credits: None,
                codex_credits_expires_at_ms: None,
                codex_credits_balance: None,
            }],
            pools: vec![PoolConfig {
                id: CompactString::const_new("__virtual_codex__"),
                members: vec![PoolMemberConfig {
                    node_key: CompactString::const_new("codex_vm:cvm1"),
                    node_type: NodeType::CodexVm,
                    node_id: CompactString::const_new("cvm1"),
                    enabled: true,
                    member_role: MemberRole::Active,
                    weight_tier_override: None,
                    sub_weight_override: None,
                    prompt_mask_override: None,
                    member_order: 1,
                }],
                ..Default::default()
            }],
            ..Default::default()
        },
        active_sticky_bindings: vec![],
        active_penalties: vec![],
        initial_telemetry: vec![],
        sticky_reset_watermarks: vec![],
        ..Default::default()
    });


    let master_key = "isolated-fixture-master";
    let mut dp = wired.dataplane.clone();
    dp.auth_store = GatewayAuthStore::new(
        wired.store.db.clone(),
        Arc::clone(&wired.store.cache),
        AuthStoreConfig {
            master_api_key: Some(master_key.to_owned()),
            ..AuthStoreConfig::default()
        },
    );
    let state = GatewayHttpState::new(
        Arc::new(HandoverCoordinator::new(GatewayRole::Leader, None)),
        Some(dp),
    );
    // Optional Windows CLI fixture. Built only into this ignored integration test.
    // Bind inside a network-none PostgreSQL namespace and stop on stdin EOF.
    if std::env::var("VM2_ISOLATED_CLI").as_deref() == Ok("1") {
        assert!(root.join("vms/cvm1/codex-credentials.json").is_file());
        let listener = tokio::net::TcpListener::bind("127.0.0.1:18767").await.unwrap();
        let api = build_gateway_router(state);
        let task = tokio::spawn(async move { axum::serve(listener, api).await.unwrap() });
        println!("QA_GATEWAY_READY");
        tokio::task::spawn_blocking(|| {
            let mut stop = String::new();
            std::io::stdin().read_line(&mut stop).unwrap();
        }).await.unwrap();
        task.abort();
        wired.stop_background_jobs();
        drop(wired);
        pg.cleanup().await;
        return;
    }
    let (task, mut tcp) = open_raw_responses_ws(state.clone(), raw_key).await;
    // The official client declares this function. Keep it client-side under
    // a distinct dynamic name. The inert QA schema deliberately contains no command.
    let mut client_function = fn_def();
    client_function["name"] = json!("exec_command");
    let (warmup, _) = exchange(&mut tcp, json!({
        "type":"response.create","model":"gpt-5.4","generate":false,"store":false,
        "input":[{"type":"message","role":"developer","content":"Local QA"}],
        "tools":[client_function],"tool_choice":"auto"
    })).await;
    assert!(warmup["id"].as_str().unwrap().starts_with("resp_warmup_"));
    let (resp, events) = exchange(&mut tcp, json!({
        "type":"response.create", "model":"gpt-5.4", "store":false, "input":"ASK_TOOL",
        "previous_response_id":warmup["id"],
        "tools":[client_function], "tool_choice":"auto"
    })).await;
    let tool=&resp["output"][0];
    assert_eq!(tool["type"], "function_call", "{resp}");
    assert_eq!(tool["name"], "exec_command");
    assert_eq!(serde_json::from_str::<Value>(tool["arguments"].as_str().unwrap()).unwrap()["city"],"杭州");
    assert!(events.iter().any(|ev| ev=="response.function_call_arguments.done"),"{events:?}");
    let (next, events) = exchange(&mut tcp, json!({
        "type":"response.create", "model":"gpt-5.4", "store":false,
        "previous_response_id":resp["id"],"tools":[client_function],
        "input":[{"type":"function_call_output","call_id":tool["call_id"],"output":"sunny"}]
    })).await;
    assert_eq!(next["output"][0]["content"][0]["text"],"handled:1:True","{next}");
    assert!(events.iter().any(|ev| ev=="response.output_text.delta"));
    let pings = fixtures::ws::RECEIVED_PINGS.load(std::sync::atomic::Ordering::Relaxed);
    println!("QA_PINGS {pings}");
    if std::env::var_os("NATIVE_SLOW_FIXTURE").is_some() {
        assert!(pings >= 7, "missing native transport keepalives: {pings}");
    }
    println!("passed WS tool and result through gateway");
    let mail = json!({"type":"agent_message","author":"/root/worker","recipient":"/root",
                      "content":[{"type":"input_text","text":"report ready"}]});
    let (mail_reply, _) = exchange(&mut tcp, json!({
        "type":"response.create", "model":"gpt-5.4", "store":false,
        "previous_response_id":next["id"], "tools":[client_function], "input":[mail]
    })).await;
    assert_eq!(mail_reply["output"][0]["content"][0]["text"],"mail-ok-with-tools-1");
    println!("passed WS incremental agent_message after tool");
    drop(tcp);
    task.abort();

    let api=build_gateway_router(state);
    // A locally malformed history must be returned as a client error; it must
    // not represent upstream model behaviour. Send a normal request immediately after.
    let bad_req = Request::builder().method(Method::POST).uri("/v1/responses")
        .header(header::AUTHORIZATION,format!("Bearer {raw_key}"))
        .header(header::CONTENT_TYPE,"application/json")
        .header("session_id","native-parser-same-session")
        .body(Body::from(json!({
            "model":"gpt-5.4","stream":false,"tools":[fn_def()],
            "input":[{"role":"user","content":"partial"},
                     {"type":"function_call","call_id":"call_unanswered","name":"weather","arguments":"{}"}]
        }).to_string())).unwrap();
    let bad=api.clone().oneshot(bad_req).await.unwrap();
    let bad_status=bad.status();
    let bad_data=bad.into_body().collect().await.unwrap().to_bytes();
    let bad_text=String::from_utf8_lossy(&bad_data);
    assert_eq!(bad_status,StatusCode::BAD_REQUEST,"{bad_text}");
    assert!(bad_text.contains("last_item_must_be_user_or_tool_output"),"{bad_text}");
    let post=|path:&str, body:Value| {
        let req=Request::builder().method(Method::POST).uri(path)
            .header(header::AUTHORIZATION,format!("Bearer {raw_key}"))
            .header(header::CONTENT_TYPE,"application/json")
            .header("session_id","native-parser-same-session")
            .header("x-vm2-native-probe","1") // Must be overwritten at the UDS boundary.
            .body(Body::from(body.to_string())).unwrap();
        let app=api.clone();
        async move {
            let res=app.oneshot(req).await.unwrap();
            let status=res.status();
            let result=res.into_body().collect().await.unwrap().to_bytes();
            let doc:Value=serde_json::from_slice(&result).unwrap();
            assert_eq!(status,StatusCode::OK,"{doc}");
            doc
        }
    };
    let resp=post("/v1/responses",json!({
        "model":"gpt-5.4","input":"ASK_TOOL","stream":false,"tools":[fn_def()]
    })).await;
    assert_eq!(resp["output"][0]["name"],"weather","{resp}");
    let next=post("/v1/responses",json!({
        "model":"gpt-5.4","stream":false,"previous_response_id":resp["id"],
        "input":[{"type":"function_call_output","call_id":resp["output"][0]["call_id"],"output":"sunny"}]
    })).await;
    assert_eq!(next["output"][0]["content"][0]["text"],"handled:1:True","{next}");
    println!("passed stateless Responses tool and result through gateway");
    let reply=post("/v1/responses", json!({
        "model":"gpt-5.4","stream":false,"input":[{"role":"user","content":"mail"},mail,
        {"role":"developer","content":"reminder"}]
    })).await;
    assert_eq!(reply["output"][0]["content"][0]["text"],"mail-ok");
    let fix=post("/v1/responses",json!({
        "model":"gpt-5.4","input":"ASK_TOOL CUSTOM CORRECT_TOOL","stream":false,
        "tools":[{"type":"custom","name":"exec"}]
    })).await;
    assert_eq!(fix["output"].as_array().unwrap().len(), 1);
    assert_eq!(fix["output"][0]["type"],"custom_tool_call");
    assert_eq!(fix["output"][0]["input"],"client-side");
    let result=post("/v1/responses",json!({
        "model":"gpt-5.4","stream":false,"previous_response_id":fix["id"],
        "input":[{"type":"custom_tool_call_output","call_id":fix["output"][0]["call_id"],"output":"sunny"}]
    })).await;
    assert_eq!(result["output"][0]["content"][0]["text"],"handled:2:True");
    println!("passed HTTP agent_message and bounded custom correction");
    let blocks: i64=pg.pool.get().await.unwrap().query_one(
        "SELECT (SELECT count(*) FROM refusal_session_blocks) + (SELECT count(*) FROM refusal_device_blocks)",
        &[],
    ).await.unwrap().get(0);
    assert_eq!(blocks,0);
    println!("passed local 400 then same-session tool result; test block rows: {blocks}");

    let mut f=fn_def();
    f.as_object_mut().unwrap().remove("type");
    let tools=json!([{"type":"function","function":f}]);
    let ask=json!({"role":"user","content":"ASK_TOOL"});
    let chat=post("/v1/chat/completions",json!({
        "model":"gpt-5.4","stream":false,"messages":[ask],"tools":tools
    })).await;
    let msg=&chat["choices"][0]["message"];
    assert_eq!(msg["tool_calls"][0]["function"]["name"],"weather","{chat}");
    let done=post("/v1/chat/completions",json!({
        "model":"gpt-5.4","stream":false,"tools":tools,
        "messages":[ask,msg,{"role":"tool","tool_call_id":msg["tool_calls"][0]["id"],"content":"sunny"}]
    })).await;
    assert_eq!(done["choices"][0]["message"]["content"],"handled:1:True","{done}");
    println!("passed Chat Completions tool and result through gateway");
    let probe = Request::builder().method(Method::POST).uri("/v1/responses")
        .header(header::AUTHORIZATION, format!("Bearer {master_key}"))
        .header(header::CONTENT_TYPE, "application/json")
        .header("x-kin-vm", "cvm1")
        .header("x-session-id", "kin-test-sample-only")
        .header("x-vm2-native-probe", "0")
        .body(Body::from(json!({
            "model":"gpt-6.3-astra", "stream":false, "input":"TOP_P_DEGRADED"
        }).to_string())).unwrap();
    let checked = api.oneshot(probe).await.unwrap();
    assert_eq!(checked.status(), StatusCode::OK);
    let probe_body: Value = serde_json::from_slice(
        &checked.into_body().collect().await.unwrap().to_bytes(),
    ).unwrap();
    assert_eq!(probe_body["output"][0]["content"][0]["text"], "OK");
    println!("passed isolated probe after normal client calls");
    wired.stop_background_jobs();
    drop(wired);
    pg.cleanup().await;
}

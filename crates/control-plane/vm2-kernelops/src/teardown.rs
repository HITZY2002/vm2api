//! Retain positive Docker removal confirmation, including an already absent slot.
use serde_json::{Map, Value, json};
#[derive(Clone, Debug, PartialEq)]
pub struct TeardownResult {
    pub ok: bool,
    pub teardown_confirmed: bool,
    pub reclaim_pending: bool,
    pub extra: Map<String, Value>,
}
use vm2_slot::docker_api::DockerApi;
use vm2_slot::interfaces::Destroyed;
use vm2_slot::teardown::{TeardownError, destroy_slot};

/// `destroySlot(vm, { requireConfirmation })` over a Docker API.
pub async fn destroy_confirmed<D: DockerApi>(api: &D, vm: &Value) -> TeardownResult {
    let js = vm2_slot::json_bridge::from_serde(vm);
    match destroy_slot(api, &js).await {
        Ok(d) => {
            let mut extra = Map::new();
            extra.insert(
                "action".into(),
                json!(match d {
                    Destroyed::Removed => "removed",
                    Destroyed::Absent => "absent",
                }),
            );
            TeardownResult {
                ok: true,
                teardown_confirmed: true,
                reclaim_pending: false,
                extra,
            }
        }
        Err(e) => {
            let mut extra = Map::new();
            extra.insert("code".into(), json!("vm_teardown_unconfirmed"));
            extra.insert(
                "error".into(),
                json!(match &e {
                    TeardownError::VmIdRequired => "vm id required".to_string(),
                    other => other.to_string(),
                }),
            );
            TeardownResult {
                ok: false,
                teardown_confirmed: false,
                reclaim_pending: false,
                extra,
            }
        }
    }
}
/// Convenience: the slot record as the teardown sees it.
pub fn teardown_view(vm: &Value) -> Value {
    vm.clone()
}

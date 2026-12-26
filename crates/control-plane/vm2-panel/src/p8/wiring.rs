//! Internal slot health and lifecycle interfaces.
use serde_json::Value;
use std::path::PathBuf;
use std::sync::Arc;
use vm2_crag::subscription::BoxFut;
use vm2_slot::jscompat_local::json::JsValue;
/// The kernel side of the inventory probe: the authenticated `/health` call over the slot's
/// kernel socket (D-package UDS client) and the slot facts `listTargets` / `resolveKernelDataplane`.
pub trait KernelHealth: Send + Sync {
    /// `listTargets()` (every slot record, `getVm` view).
    fn list_targets(&self) -> Vec<Value>;
    /// `resolveKernelDataplane(vm, routing) === 'crag'`.
    fn selects_crag(&self, vm: &Value) -> bool;
    /// `isNativeNodeVm(vm)`.
    fn is_native_node(&self, vm: &Value) -> bool;
    /// `rustKernelPaths(exec).runDir` of the slot (None = no run dir).
    fn run_dir(&self, vm: &Value) -> Option<PathBuf>;
    /// `rustKernelHealth(exec, { requireInternalToken: true })` + `rustKernelReachable`.
    fn health<'a>(&'a self, vm: &'a Value) -> BoxFut<'a, Option<(Value, bool)>>;
    /// `checkCragLicense(projectRoot, { ...vm, dataplane: 'crag', crag_kernel_version: 'v2' })`.
    fn check_license(&self, vm: &Value) -> Value;
}

const MAX_CONFIG_BYTES: u64 = 1024 * 1024;

/// `publishedConfig(exec)` for a kernel.json path → (cache key, selects CRAG).
pub fn published_config(path: Option<&std::path::Path>) -> (String, bool) {
    use std::io::Read;
    let Some(path) = path else {
        return ("unreadable:ERR_INVALID_ARG_TYPE".into(), false);
    };
    let mut f = match vm2_crag::fsx::open_read_nofollow(path) {
        Ok(f) => f,
        Err(e) => {
            return (
                format!("unreadable:{}", vm2_crag::fsx::errno_code(&e)),
                false,
            );
        }
    };
    let Ok(st) = f.metadata() else {
        return ("unreadable:EIO".into(), false);
    };
    if !st.is_file() || st.len() > MAX_CONFIG_BYTES {
        return ("not_regular_config".into(), false);
    }
    let mut bytes = Vec::with_capacity(st.len() as usize + 1);
    if f.by_ref()
        .take(st.len() + 1)
        .read_to_end(&mut bytes)
        .is_err()
    {
        return ("unreadable:EIO".into(), false);
    }
    if bytes.len() as u64 != st.len() {
        return ("changing_config".into(), false);
    }
    let config = std::str::from_utf8(&bytes)
        .ok()
        .and_then(|t| serde_json::from_str::<Value>(t).ok());
    let s = |k: &str| config.as_ref().and_then(|c| c.get(k));
    let crag_identity = s("runtime_variant").and_then(Value::as_str) == Some("crag-v2")
        || (s("runtime_variant").is_none_or(Value::is_null)
            && s("dataplane").and_then(Value::as_str) == Some("crag"));
    let crag = s("dataplane").and_then(Value::as_str) == Some("crag") || crag_identity;
    (
        hex::encode(<sha2::Sha256 as sha2::Digest>::digest(&bytes)),
        crag,
    )
}

/// `observeWatchdogContainer(vm)` from an inspect document (`None` = 404).
pub fn observe_state(doc: Option<&JsValue>) -> vm2_crag::inventory::Physical {
    use vm2_crag::inventory::Physical;
    let p = |s: &str, r: bool| Physical {
        state: s.into(),
        restart_disabled: r,
        started_at: None,
    };
    let Some(doc) = doc else {
        return p("missing", false);
    };
    let st = doc.get("State");
    let b = |k: &str| st.and_then(|s| s.get(k)) == Some(&JsValue::Bool(true));
    let status = st
        .and_then(|s| s.get("Status"))
        .and_then(JsValue::as_str)
        .unwrap_or("");
    if b("Paused") || status == "paused" {
        return p("paused", false);
    }
    if b("Restarting") || status == "restarting" {
        return p("restarting", false);
    }
    if b("Running") {
        return Physical {
            started_at: st
                .and_then(|s| s.get("StartedAt"))
                .and_then(JsValue::as_str)
                .and_then(vm2_slot::lifecycle::parse_iso_ms),
            ..p("running", false)
        };
    }
    let running_false = st.and_then(|s| s.get("Running")) == Some(&JsValue::Bool(false));
    if running_false && matches!(status, "created" | "exited" | "dead") {
        let no = doc
            .get("HostConfig")
            .and_then(|h| h.get("RestartPolicy"))
            .and_then(|r| r.get("Name"))
            .and_then(JsValue::as_str)
            == Some("no");
        return p("stopped", no);
    }
    p("unknown", false)
}

// ------------------------------------------------------------------------- slot licenses

/// `projectRemoteGrant(vm, code)` for a cluster slot (vm2-cluster); local slots use
/// `FsLicense::project_local_grant`.
pub trait RemoteGrant: Send + Sync {
    fn project<'a>(&'a self, vm: &'a Value, code: &'a str) -> BoxFut<'a, Result<(), String>>;
}

#[derive(Clone, Debug, PartialEq)]
pub enum DataplaneTargets {
    All,
    Ids(Vec<String>),
}
#[async_trait::async_trait]
pub trait KernelInstaller: Send + Sync {
    async fn pull(&self, kernel: &str, tag: &str, latest: bool) -> Value;
    async fn install(&self, targets: Vec<Value>, preserve_selection: bool, bind: bool) -> Value;
    fn active_installs(&self) -> Vec<Value>;
    fn cancel_install(&self, id: &str, batch: bool) -> Value;
    fn cancel_all_installs(&self, allow: &(dyn Fn(&str) -> bool + Sync)) -> Vec<Value>;
    fn wrap_sample(&self) -> Value;
    fn default_dataplane(&self) -> String;
    fn replace_crag_kernel(&self, raw: &[u8]) -> Value;
    fn make_wrap_sample(&self, glibc_vm: &str) -> Value;
    fn replace_kernel(&self, raw: &[u8]) -> Value;
    async fn kernel_release(&self, body: &Value) -> (u16, Value);
    async fn sync(&self, body: &Value) -> Value;
    async fn dataplane(
        &self,
        value: &str,
        targets: DataplaneTargets,
        bind: bool,
    ) -> (u16, Value);
    fn host_supports(&self, vm: &Value, cap: &str) -> bool;
    fn capture_wrap_sample(&self, vm: &Value) -> Value;
    async fn wrap_repair(&self, id: &str, mode: &str) -> (u16, Value);
    /// `KernelSwitchRuntime` + routing for one switch (`SwitchCtx`).
    fn switch_ctx(&self, bind: bool) -> vm2_slot::lifecycle::kernel_switch::SwitchCtx;
    /// The official-CC execution layer and the routing's `official_cc` config.
    fn official_cc(&self) -> (Arc<dyn vm2_slot::official_cc::OfficialCcExec>, Value);
    /// `getCragLicense(...).license` x2 for `/kernels`.
    fn licenses(&self, vm: &Value) -> (Value, Value);
}

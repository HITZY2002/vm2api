//! Compatibility types shared by the host inventory and legacy record readers.
//! No remote authority, redemption, order processing or seat manager is included.
use crate::license::HostClaims;
use serde_json::Value;
use std::future::Future;
use std::pin::Pin;
pub type BoxFut<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;

/// What `runtimeInventory.snapshot()` returns per slot (only the fields admission reads).
#[derive(Clone, Debug, Default, PartialEq)]
pub struct RuntimeEntry {
    pub state: String,
    pub stopped_confirmed: bool,
    pub non_crag_confirmed: bool,
    pub quota_blocked: bool,
    pub scope: String,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct RuntimeSnapshot {
    pub vms: Vec<(String, RuntimeEntry)>,
    /// The whole snapshot as the panel shows it (`status().runtime`).
    pub raw: Value,
}

impl RuntimeSnapshot {
    pub fn get(&self, id: &str) -> Option<&RuntimeEntry> {
        self.vms.iter().find(|(k, _)| k == id).map(|(_, v)| v)
    }
}

/// Arguments of `runtimeInventory.snapshot(...)`.
#[derive(Clone, Debug, Default)]
pub struct SnapshotArgs {
    pub host_id: Option<String>,
    pub claims: Option<HostClaims>,
    pub pending: bool,
    pub host_only: bool,
    pub fresh: bool,
    pub timeout_ms: Option<u64>,
}

pub fn is_digest(v: &str) -> bool {
    v.len() == 64
        && v.bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

pub fn is_kvm_runtime(vm: &Value) -> bool {
    let pick = |v: Option<&Value>| -> Option<String> {
        v.filter(|x| crate::js::truthy(Some(x))).map(|x| match x {
            Value::String(s) => s.clone(),
            other => crate::js::stringify(other),
        })
    };
    let raw = pick(vm.get("runtime").and_then(|r| r.get("type")))
        .or_else(|| pick(vm.get("runtime_type")))
        .unwrap_or_default();
    matches!(
        crate::host_id::js_trim(&raw).to_lowercase().as_str(),
        "kvm" | "qemu" | "libvirt"
    )
}

/// `isValidVmId(id)` (vm-file.mjs:32).
pub fn is_valid_vm_id(id: &str) -> bool {
    !id.is_empty()
        && id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
        && !is_reserved_vm_id(id)
}

/// `isReservedVmId(id)`.
pub fn is_reserved_vm_id(id: &str) -> bool {
    let s = id.to_lowercase();
    s.is_empty()
        || ["active", "create", "create-options", "import", "package"].contains(&s.as_str())
        || s.ends_with("-chat")
}

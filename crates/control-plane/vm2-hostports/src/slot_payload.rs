//! The local Docker profile uses the verified official binaries mounted by the
//! controller. The old node image format cannot represent this runtime.
use vm2_cluster::error::{ClusterError, ClusterResult};
use vm2_cluster::slot_image::{PayloadFile, SlotPayloadSource};

pub struct LocalDockerOnly;

impl SlotPayloadSource for LocalDockerOnly {
    fn slot_payload(&self, _runtime: &str, _kernel: &str) -> ClusterResult<Vec<PayloadFile>> {
        Err(ClusterError::new(
            410,
            "legacy_node_payload_retired",
            "This build supports the local Docker App Server runtime only.",
        ))
    }
}

#[cfg(test)]
#[test]
fn no_legacy_node_payload() {
    assert!(LocalDockerOnly.slot_payload("docker", "legacy").is_err());
}

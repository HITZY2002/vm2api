use std::path::{Path, PathBuf};

/// Compatibility filename of the local App Server adapter. The entrypoint
/// atomically installs and verifies it from the release image on each boot.
pub const CODEX_KERNEL_BIN: &str = "kin-codex-kernel";

pub fn codex_kernel_bin_path(project_root: &Path) -> (PathBuf, &'static str) {
    (project_root.join("bin").join(CODEX_KERNEL_BIN), "native-adapter")
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    #[test]
    fn missing_adapter_never_falls_back_to_an_installed_binary() {
        let root = std::env::temp_dir().join(format!("native-{}", uuid::Uuid::new_v4()));
        let old = root.join("data/codex-kernels");
        let digest = "a".repeat(64);
        fs::create_dir_all(old.join(&digest)).unwrap();
        fs::write(old.join(&digest).join(CODEX_KERNEL_BIN), b"legacy").unwrap();
        fs::write(old.join("selection.json"), format!(r#"{{"active":"{digest}"}}"#)).unwrap();
        let (path, source) = codex_kernel_bin_path(&root);
        assert_eq!(path, root.join("bin/kin-codex-kernel"));
        assert_eq!(source, "native-adapter");
        assert!(!path.exists());
        fs::remove_dir_all(root).unwrap();
    }
}

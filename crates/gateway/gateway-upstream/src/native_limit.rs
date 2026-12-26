//! Correlate an accepted native 429 with a *recent* quota sample that may
//! already have been consumed by a parallel stream. Never replay usage.
use super::{CodexRuntimePersistHook, codex_quota_order_lock};
use crate::quota_headers::{CodexRuntimePersistEvent, unix_ms_to_iso};
use compact_str::CompactString;
use scheduler_core::{SchedulerEngine, node_state::CodexPanelSample};
use scheduler_proto::{CodexGrant, ErrorClass, FailureReport, NodeKey, QuotaHeaders};

fn exhausted(samples: [CodexPanelSample; 2], now: u64) -> Option<QuotaHeaders> {
    let mut windows = [None; 2];
    for (i, sample) in samples.iter().enumerate() {
        let (Some((used, at)), Some((reset, reset_at))) = (sample.used, sample.reset) else {
            continue;
        };
        let max_span = [305, 10_085][i] * 60_000_u64;
        if used == 100.0 && at == reset_at && at <= now && now - at <= 20_000
            && reset > now && reset <= at.saturating_add(max_span)
        {
            windows[i] = Some(reset);
        }
    }
    let until = windows.into_iter().flatten().max()?;
    Some(QuotaHeaders {
        resets_at_ms: Some(until),
        rejected_5h: windows[0].is_some(),
        rejected_7d: windows[1].is_some(),
        reset_5h_at_ms: windows[0],
        reset_7d_at_ms: windows[1],
        // Classification only. Do not advance any window's sample clock.
        skip_live_telemetry: true,
        ..Default::default()
    })
}

// Requires the per-slot order lock. The reader validates the grant version,
// account and sample owner under the node lock. A stale binding returns no data.
pub(super) fn reconcile(
    engine: &SchedulerEngine,
    node: &str,
    grant: &CodexGrant,
    now: u64,
    event: &mut CodexRuntimePersistEvent,
) -> Option<QuotaHeaders> {
    if !grant.account_key.starts_with("openai:") || grant.version.is_none() {
        return None;
    }
    let mut evidence = exhausted(engine.codex_panel_samples(node, grant), now)?;
    let until = evidence.resets_at_ms?.max(event.limited_until_ms.unwrap_or(0));
    event.limited_until_ms = Some(until);
    evidence.resets_at_ms = Some(until);
    event.extra_patch.insert("codex_limited_until".into(), unix_ms_to_iso(until).into());
    Some(evidence)
}

/// Holds no access token, prompt, or tool payload. Use the original request
/// binding even if another account is attached before the terminal event.
pub(crate) struct Binding {
    pub node: NodeKey,
    pub slot: CompactString,
    pub grant: CodexGrant,
    pub hook: Option<CodexRuntimePersistHook>,
}

impl Binding {
    pub(crate) fn record(&self, engine: &SchedulerEngine, report: &mut FailureReport) {
        let _order = codex_quota_order_lock(&self.slot).lock();
        let now = engine.now_ms();
        if report.http_status != 429 || report.error_class != ErrorClass::RateLimit429
            || !engine.config_snapshot().codex_grant(&self.node)
                .is_some_and(|current| current.resolve(&self.slot, &self.grant).is_some())
        {
            return;
        }
        let delay = report.retry_after_sec.filter(|s| (1..=605_100).contains(s)).unwrap_or(60);
        let until = now.saturating_add(delay * 1000);
        let mut event = CodexRuntimePersistEvent {
            vm_id: self.slot.clone(), grant: self.grant.clone(), observed_at_ms: now,
            limited_until_ms: Some(until), critical: true,
            ..Default::default()
        };
        event.extra_patch.insert("codex_limited_until".into(), unix_ms_to_iso(until).into());
        if let Some(q) = reconcile(engine, &self.node, &self.grant, now, &mut event) {
            report.error_class = ErrorClass::QuotaExhausted;
            report.quota_exhausted_confirmed = Some(true);
            report.quota_headers = Some(q);
        }
        if let Some(hook) = &self.hook { hook(event); }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    const NOW: u64 = 1_800_000_000_000;
    fn sample(used: f32, at: u64, reset: u64) -> CodexPanelSample {
        CodexPanelSample { used: Some((used, at)), reset: Some((reset, at)), ..Default::default() }
    }

    #[test]
    fn concurrent_native_limit_uses_only_paired_fresh_windows_without_restamping_them() {
        let short = sample(100.0, NOW-319, NOW+7_658_387);
        let week = sample(68.0, NOW-319, NOW+350_000_000);
        let q = exhausted([short, week], NOW).unwrap();
        assert_eq!(q.resets_at_ms, Some(NOW+7_658_387));
        assert!(q.rejected_5h && !q.rejected_7d && q.skip_live_telemetry);
        assert!(q.quota_util_5h_pct.is_none() && q.quota_util_7d_pct.is_none());
        assert!(q.reset_7d_at_ms.is_none());
        let both = exhausted([short, sample(100.0, NOW, NOW+350_000_000)], NOW).unwrap();
        assert_eq!(both.resets_at_ms, Some(NOW+350_000_000));
        for suspect in [
            sample(99.99, NOW, NOW+50_000), sample(100., NOW-20_001, NOW+50_000),
            sample(100., NOW+1, NOW+50_000), sample(100., NOW, NOW),
            sample(100., NOW, NOW+18_300_001), sample(f32::NAN, NOW, NOW+50_000),
            CodexPanelSample { reset: Some((NOW+50_000, NOW)), ..short },
            CodexPanelSample { reset: None, ..short },
            CodexPanelSample { used: None, ..short },
        ] {
            assert!(exhausted([suspect, week], NOW).is_none());
        }
    }
}

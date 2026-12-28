//! Built-in `openai-degraded` plugin monitor & auto proxy-rotator.
//!
//! Method (minimal-audio probe on `gpt-6.3-astra`, `reasoning.effort = "low"`, `stream = true`):
//! - Sends a minimal valid 0.1s 16kHz 16-bit mono silent WAV via the Codex Responses slot test
//!   interface (`{"type": "input_audio", "audio_url": "data:audio/wav;base64,..."}` plus
//!   `{"type": "input_text", "text": "Reply OK"}`), pinned to each target OpenAI/Codex slot with a
//!   fresh unique `x-session-id` (`audio-probe-<vm_id>-<uuid>`) so any upstream 400 refusal guard
//!   stays isolated to that throwaway session.
//! - Scheduled rounds only test running degraded, restricted, or untested slots.
//! - A completed audio probe passes through App Server `UserInput::Audio`, releases an existing
//!   `openai_degraded` restriction on `Normal` (`AUTO_RECOVER`) without modifying `schedule_level`,
//!   and counts only an explicit upstream audio rejection as a negative probe.
//!   Ambiguous 400s, unknown stream failures and local errors preserve prior state.
//! - Retry transient transport errors only. A real 429 / native rate limit ends the probe.
//!   Neither type of failure may increment `consecutive_degraded` or
//!   overwrite last known `normal`/`degraded` status with error (store error detail separately).

#[path = "quality.rs"]
pub mod quality;
use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, OnceLock};
use std::time::Duration;

use base64::Engine as _;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use tokio::sync::Semaphore;
use vm2_slotjobs::world::BoxFut;
use vm2_store::repos::plugins::{PluginRecord, PluginRunRecord, PluginSlotStateRecord};

/// The panel, Pelican review and audio monitor all change the same scheduling bit.
/// Keep the mutex per slot. A probe carries the revision it saw before sending so
/// it cannot undo an intervening manual decision, even within the same millisecond.
#[derive(Default)]
pub struct SlotDecisions(std::sync::Mutex<HashMap<String, Arc<tokio::sync::Mutex<u64>>>>);

impl SlotDecisions {
    pub fn slot(&self, id: &str) -> Arc<tokio::sync::Mutex<u64>> {
        self.0.lock().unwrap_or_else(|e| e.into_inner())
            .entry(id.to_owned()).or_default().clone()
    }
}

pub const MANUAL_RESTRICTION: &str = "manual_pelican_degraded";
pub(crate) const PROBE_SESSION_PREFIX: &str = "audio-probe-";

fn manual_hold(rec: &PluginSlotStateRecord) -> bool {
    rec.restricted && rec.restricted_reason.as_deref() == Some(MANUAL_RESTRICTION)
}

/// Manual verdicts do not manufacture negative probe samples. Retain the last
/// independent audio observation without letting it carry a streak into a reset.
pub fn mark_review(rec: &mut PluginSlotStateRecord, verdict: Option<bool>, at: &str) {
    let held = verdict == Some(true);
    let history = quality::manual_history(rec, at, held);
    let source = if verdict.is_some() { "manual_pelican" } else { "manual_recover" };
    let status = match verdict { Some(true) => "degraded", Some(false) => "normal", None => "unknown" };
    let prior_audio = rec.last_signals.as_ref().and_then(|s| s.get("audio_check")).cloned();
    rec.status = status.to_owned();
    rec.consecutive_degraded = 0;
    rec.restricted = held;
    rec.restricted_at = held.then(|| at.to_owned());
    rec.restricted_reason = held.then(|| MANUAL_RESTRICTION.to_owned());
    rec.detection_source = Some(source.to_owned());
    rec.last_action = Some(if held { "MANUAL_RESTRICT" } else { "MANUAL_RECOVER" }.to_owned());
    rec.last_probe_at = Some(at.to_owned());
    rec.last_probe_result = verdict.map(|_| status.to_owned());
    rec.last_probe_detail = Some(match verdict {
        Some(true) => "鹈鹕人工限制，需手动恢复",
        Some(false) => "鹈鹕人工确认正常，已解除插件限制",
        None => "已手动解除插件限制，等待新证据",
    }.to_owned());
    rec.last_model = None;
    rec.last_error = None;
    rec.last_error_at = None;
    rec.last_signals = Some(json!({
        "source": source, "degraded": verdict, "detail": rec.last_probe_detail,
        "manual_review": {"at": at, "source": source, "status": status},
        "audio_check": prior_audio, "audio_streak": 0, "quality": history,
    }));
    rec.updated_at = at.to_owned();
}

pub async fn sync_pelican_review(
    world: &dyn OpenAiDegradedWorld, vm_id: &str, degraded: bool, at: &str,
) -> Result<(), String> {
    let mut revision = world.decisions().slot(vm_id).lock_owned().await;
    let mut rec = world.get_slot_state(vm_id).await?.unwrap_or_default();
    rec.plugin_id = PLUGIN_ID.to_owned();
    rec.vm_id = vm_id.to_owned();
    mark_review(&mut rec, Some(degraded), at);
    world.save_slot_state(&rec).await?;
    *revision = revision.wrapping_add(1);
    world.set_degraded_restricted(vm_id, degraded, rec.restricted_reason.as_deref()).await?;
    world.on_state_changed();
    Ok(())
}

/// Annotate a manual-hold slot as `suspected_recovered` after an external high-confidence
/// Dubias match without lifting the operator restriction.
pub async fn sync_external_dubias_pass_on_manual_hold(
    world: &dyn OpenAiDegradedWorld,
    vm_id: &str,
    model: &str,
    detail: &str,
    fingerprint: &Value,
    at: &str,
) -> Result<bool, String> {
    let mut revision = world.decisions().slot(vm_id).lock_owned().await;
    let Some(mut rec) = world.get_slot_state(vm_id).await? else {
        return Ok(false);
    };
    if !quality::mark_manual_suspected_recovery(&mut rec, model, detail, fingerprint, at) {
        return Ok(false);
    }
    world.save_slot_state(&rec).await?;
    *revision = revision.wrapping_add(1);
    world.on_state_changed();
    Ok(true)
}

pub const PLUGIN_ID: &str = "openai-degraded";

/// Whether an administrator holds this slot out of scheduling. Only an administrator lifts it.
fn is_manual_pelican_hold(rec: &PluginSlotStateRecord) -> bool {
    rec.restricted && rec.restricted_reason.as_deref() == Some(MANUAL_RESTRICTION)
}

pub const PLUGIN_NAME: &str = "OpenAI 降级检测";
pub const PLUGIN_VERSION: &str = "1.0.0";
pub const PLUGIN_CATEGORY: &str = "monitor";
pub const PLUGIN_DESCRIPTION: &str = "观察 OpenAI/Codex 响应特征和音频兼容性。探针拒绝或缺少响应头时无法判定模型质量。";

pub const DEFAULT_INTERVAL_SEC: u64 = 3600;
pub const MIN_INTERVAL_SEC: u64 = 60;
pub const MAX_INTERVAL_SEC: u64 = 86_400;
pub const DEFAULT_MODEL: &str = "gpt-6.3-astra";
pub const DEFAULT_DEGRADED_THRESHOLD: u32 = 3;
pub const DEFAULT_MAX_BUSY_RETRIES: u32 = 2;
pub const DEFAULT_AUTO_SWITCH_PROXY: bool = true;
pub const DEFAULT_PASSIVE_DETECT_ENABLED: bool = true;
pub const DEFAULT_SCHEDULED_PROBE_ENABLED: bool = true;
pub const DEFAULT_RESTRICT_ON_DEGRADED: bool = true;
fn default_scheduled_probe_enabled() -> bool {
    DEFAULT_SCHEDULED_PROBE_ENABLED
}

pub const DEFAULT_TIMEOUT_MS: u64 = 90_000;
pub const DEFAULT_CONCURRENCY: usize = 11;
pub const PROBE_PROMPT: &str = "Reply OK";
pub const PROBE_REASONING_EFFORT: &str = "low";
pub const RESTRICT_REASON_OPENAI_DEGRADED: &str = "openai_degraded";

const MAX_TRIED_PROXIES: usize = 30;
const MAX_SWITCH_HISTORY: usize = 20;

/// Build a valid 0.1s 16kHz 16-bit mono silent WAV (3244 bytes total, identical to Python `wave`).
pub fn build_minimal_wav_bytes() -> Vec<u8> {
    const SAMPLE_RATE: u32 = 16_000;
    const NUM_CHANNELS: u16 = 1;
    const BITS_PER_SAMPLE: u16 = 16;
    const NUM_SAMPLES: u32 = 1_600; // 0.1s @ 16kHz
    const BLOCK_ALIGN: u16 = NUM_CHANNELS * (BITS_PER_SAMPLE / 8);
    const BYTE_RATE: u32 = SAMPLE_RATE * BLOCK_ALIGN as u32;
    const DATA_SIZE: u32 = NUM_SAMPLES * BLOCK_ALIGN as u32; // 3200 bytes
    const RIFF_CHUNK_SIZE: u32 = 36 + DATA_SIZE;

    let mut out = Vec::with_capacity(44 + DATA_SIZE as usize);
    out.extend_from_slice(b"RIFF");
    out.extend_from_slice(&RIFF_CHUNK_SIZE.to_le_bytes());
    out.extend_from_slice(b"WAVE");
    out.extend_from_slice(b"fmt ");
    out.extend_from_slice(&16u32.to_le_bytes()); // PCM fmt chunk size
    out.extend_from_slice(&1u16.to_le_bytes()); // PCM format
    out.extend_from_slice(&NUM_CHANNELS.to_le_bytes());
    out.extend_from_slice(&SAMPLE_RATE.to_le_bytes());
    out.extend_from_slice(&BYTE_RATE.to_le_bytes());
    out.extend_from_slice(&BLOCK_ALIGN.to_le_bytes());
    out.extend_from_slice(&BITS_PER_SAMPLE.to_le_bytes());
    out.extend_from_slice(b"data");
    out.extend_from_slice(&DATA_SIZE.to_le_bytes());
    out.resize(44 + DATA_SIZE as usize, 0u8);
    out
}

/// Cached canonical `data:audio/wav;base64,...` URL for the minimal 0.1s silent WAV probe.
pub fn wav_data_url() -> &'static str {
    static URL: OnceLock<String> = OnceLock::new();
    URL.get_or_init(|| {
        let wav = build_minimal_wav_bytes();
        let b64 = base64::engine::general_purpose::STANDARD.encode(wav);
        format!("data:audio/wav;base64,{b64}")
    })
}

/// Canonical Codex Responses audio block for the degradation probe.
pub fn audio_probe_content_block() -> Value {
    json!({
        "type": "input_audio",
        "audio_url": wav_data_url(),
    })
}

/// Configuration for the `openai-degraded` plugin.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct OpenAiDegradedConfig {
    pub interval_sec: u64,
    pub model: String,
    pub degraded_threshold: u32,
    pub max_busy_retries: u32,
    pub auto_switch_proxy: bool,
    pub passive_detect_enabled: bool,
    #[serde(default = "default_scheduled_probe_enabled")]
    pub scheduled_probe_enabled: bool,
    pub restrict_on_degraded: bool,
    pub timeout_ms: u64,
    pub concurrency: usize,
}

impl Default for OpenAiDegradedConfig {
    fn default() -> Self {
        Self {
            interval_sec: DEFAULT_INTERVAL_SEC,
            model: DEFAULT_MODEL.to_owned(),
            degraded_threshold: DEFAULT_DEGRADED_THRESHOLD,
            max_busy_retries: DEFAULT_MAX_BUSY_RETRIES,
            auto_switch_proxy: DEFAULT_AUTO_SWITCH_PROXY,
            passive_detect_enabled: DEFAULT_PASSIVE_DETECT_ENABLED,
            scheduled_probe_enabled: DEFAULT_SCHEDULED_PROBE_ENABLED,
            restrict_on_degraded: DEFAULT_RESTRICT_ON_DEGRADED,
            timeout_ms: DEFAULT_TIMEOUT_MS,
            concurrency: DEFAULT_CONCURRENCY,
        }
    }
}

impl OpenAiDegradedConfig {
    pub fn to_json(&self) -> Value {
        serde_json::to_value(self).unwrap_or_else(|_| json!({}))
    }

    /// Parse stored config JSON leniently, filling missing/invalid fields with defaults.
    /// Retired keys (`auto_promote_enabled` / `auto_promote_level`) are ignored.
    pub fn from_stored(raw: Option<&Value>) -> Self {
        let mut cfg = Self::default();
        let Some(obj) = raw.and_then(Value::as_object) else {
            return cfg;
        };
        if let Some(v) = obj.get("interval_sec").and_then(Value::as_u64) {
            cfg.interval_sec = v.clamp(MIN_INTERVAL_SEC, MAX_INTERVAL_SEC);
        }
        if let Some(m) = obj
            .get("model")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            cfg.model = m.to_owned();
        }
        if let Some(v) = obj.get("degraded_threshold").and_then(Value::as_u64) {
            cfg.degraded_threshold = (v as u32).clamp(1, 20);
        }
        if let Some(v) = obj.get("max_busy_retries").and_then(Value::as_u64) {
            cfg.max_busy_retries = (v as u32).clamp(0, 10);
        }
        if let Some(v) = obj.get("auto_switch_proxy").and_then(Value::as_bool) {
            cfg.auto_switch_proxy = v;
        }
        if let Some(v) = obj.get("passive_detect_enabled").and_then(Value::as_bool) {
            cfg.passive_detect_enabled = v;
        }
        if let Some(v) = obj.get("scheduled_probe_enabled").and_then(Value::as_bool) {
            cfg.scheduled_probe_enabled = v;
        }
        if let Some(v) = obj.get("restrict_on_degraded").and_then(Value::as_bool) {
            cfg.restrict_on_degraded = v;
        }
        if let Some(v) = obj.get("timeout_ms").and_then(Value::as_u64) {
            cfg.timeout_ms = v.clamp(10_000, 600_000);
        }
        if let Some(v) = obj.get("concurrency").and_then(Value::as_u64) {
            cfg.concurrency = (v as usize).clamp(1, 32);
        }
        cfg
    }

    /// Strictly validate an incoming config patch over `base`.
    /// Retired keys (`auto_promote_enabled` / `auto_promote_level`) are accepted and ignored so
    /// older panels can still save.
    pub fn apply_patch(base: &Self, patch: &Value) -> Result<Self, String> {
        let Some(obj) = patch.as_object() else {
            return Err("config must be a JSON object".into());
        };
        let mut next = base.clone();
        if let Some(v) = obj.get("interval_sec") {
            let n = v
                .as_u64()
                .ok_or_else(|| "interval_sec must be an integer".to_owned())?;
            if !(MIN_INTERVAL_SEC..=MAX_INTERVAL_SEC).contains(&n) {
                return Err(format!(
                    "interval_sec must be between {MIN_INTERVAL_SEC} and {MAX_INTERVAL_SEC}"
                ));
            }
            next.interval_sec = n;
        }
        if let Some(v) = obj.get("model") {
            let m = v
                .as_str()
                .map(str::trim)
                .ok_or_else(|| "model must be a string".to_owned())?;
            if m.is_empty() || m.len() > 200 || !m.to_ascii_lowercase().starts_with("gpt") {
                return Err("model must be a valid GPT model id (e.g. gpt-6.3-astra)".into());
            }
            next.model = m.to_owned();
        }
        if let Some(v) = obj.get("degraded_threshold") {
            let n = v
                .as_u64()
                .ok_or_else(|| "degraded_threshold must be an integer".to_owned())?;
            if !(1..=20).contains(&n) {
                return Err("degraded_threshold must be between 1 and 20".into());
            }
            next.degraded_threshold = n as u32;
        }
        if let Some(v) = obj.get("max_busy_retries") {
            let n = v
                .as_u64()
                .ok_or_else(|| "max_busy_retries must be an integer".to_owned())?;
            if n > 10 {
                return Err("max_busy_retries must be between 0 and 10".into());
            }
            next.max_busy_retries = n as u32;
        }
        if let Some(v) = obj.get("auto_switch_proxy") {
            next.auto_switch_proxy = v
                .as_bool()
                .ok_or_else(|| "auto_switch_proxy must be a boolean".to_owned())?;
        }
        if let Some(v) = obj.get("passive_detect_enabled") {
            next.passive_detect_enabled = v
                .as_bool()
                .ok_or_else(|| "passive_detect_enabled must be a boolean".to_owned())?;
        }
        if let Some(v) = obj.get("scheduled_probe_enabled") {
            next.scheduled_probe_enabled = v
                .as_bool()
                .ok_or_else(|| "scheduled_probe_enabled must be a boolean".to_owned())?;
        }
        if let Some(v) = obj.get("restrict_on_degraded") {
            next.restrict_on_degraded = v
                .as_bool()
                .ok_or_else(|| "restrict_on_degraded must be a boolean".to_owned())?;
        }
        if let Some(v) = obj.get("timeout_ms") {
            let n = v
                .as_u64()
                .ok_or_else(|| "timeout_ms must be an integer".to_owned())?;
            if !(10_000..=600_000).contains(&n) {
                return Err("timeout_ms must be between 10000 and 600000".into());
            }
            next.timeout_ms = n;
        }
        if let Some(v) = obj.get("concurrency") {
            let n = v
                .as_u64()
                .ok_or_else(|| "concurrency must be an integer".to_owned())?;
            if !(1..=32).contains(&n) {
                return Err("concurrency must be between 1 and 32".into());
            }
            next.concurrency = n as usize;
        }
        Ok(next)
    }
}

/// Snapshot of an OpenAI/Codex slot read by the plugin monitor.
#[derive(Clone, Debug, Default, Serialize, Deserialize)]
pub struct OpenAiSlotInfo {
    #[serde(skip)]
    pub binding: Option<(String, Option<u64>)>,
    pub id: String,
    pub name: String,
    pub email: Option<String>,
    pub status: String,
    pub schedulable: bool,
    pub proxy_id: Option<String>,
    pub proxy_host: Option<String>,
    pub proxy_port: Option<u16>,
    pub proxy_label: Option<String>,
    pub schedule_level: Option<u8>,
    pub plan_type: Option<String>,
}

/// Whether a slot belongs in a scheduled audio-probe round: running, and either restricted,
/// degraded, or never conclusively probed (`unknown` / no state row). `normal` slots are probed
/// only on manual runs.
pub fn scheduled_eligible(vm_status: &str, st: Option<&PluginSlotStateRecord>) -> bool {
    vm_status == "running"
        && st.is_none_or(|r| !is_manual_pelican_hold(r) && (r.restricted || r.status != "normal"))
}

fn slot_decision_id(st: &PluginSlotStateRecord) -> Option<&str> {
    st.last_signals.as_ref()?.get("decision_id")?.as_str()
}

fn needs_recovery(st: &PluginSlotStateRecord) -> bool {
    st.restricted || st.status == "degraded"
}

/// A single observation is evidence for this turn. Only a full streak changes the slot verdict.
fn record_degraded_signal(st: &mut PluginSlotStateRecord, threshold: u32) -> bool {
    st.last_probe_result = Some("degraded".to_owned());
    st.consecutive_degraded = st.consecutive_degraded.saturating_add(1);
    if st.consecutive_degraded < threshold as i32 {
        return false;
    }
    st.status = "degraded".to_owned();
    true
}

/// When the next scheduled round is due: `last_run_at + interval_sec`, never earlier than `now`
/// (the leader tick picks it up within 30s). `None` while the scheduled probe is disabled.
pub fn next_scheduled_run_ms(
    enabled: bool,
    cfg: &OpenAiDegradedConfig,
    last_run_at: Option<&str>,
    now_ms: i64,
) -> Option<i64> {
    if !enabled || !cfg.scheduled_probe_enabled {
        return None;
    }
    let last_ms = last_run_at
        .and_then(crate::js::date_parse)
        .filter(|v| v.is_finite())
        .map(|v| v as i64);
    let due = last_ms.map_or(now_ms, |ms| {
        ms.saturating_add((cfg.interval_sec as i64).saturating_mul(1000))
    });
    Some(due.max(now_ms))
}

/// Scheduled-round context shared by the plugin detail view and the VM list/detail view, so the
/// panel's "next check" / "N targets" always match what [`OpenAiDegradedMonitor`] probes.
#[derive(Clone, Debug)]
pub struct ScheduleContext {
    pub enabled: bool,
    pub cfg: OpenAiDegradedConfig,
    pub next_run_ms: Option<i64>,
    on_demand: bool,
}

impl ScheduleContext {
    pub fn from_record(rec: Option<&PluginRecord>, now_ms: i64) -> Self {
        let on_demand = quality::active_mode(rec);
        let enabled = if on_demand { quality::auto(rec) } else { rec.is_some_and(|r| r.enabled) };
        let cfg = OpenAiDegradedConfig::from_stored(rec.map(|r| &r.config));
        let next_run_ms = next_scheduled_run_ms(
            enabled,
            &cfg,
            rec.and_then(|r| r.last_run_at.as_deref()),
            now_ms,
        );
        Self {
            enabled,
            cfg,
            next_run_ms: if on_demand { None } else { next_run_ms },
            on_demand,
        }
    }

    pub fn next_run_at(&self) -> Option<String> {
        self.next_run_ms.map(vm2_slot::util::iso_from_ms)
    }

    /// Schedule fields appended to a slot view: whether the next scheduled round probes it, when,
    /// the signal threshold, and whether dedicated image keys still reach it while restricted.
    pub fn slot_fields(&self, vm_status: &str, st: Option<&PluginSlotStateRecord>) -> Value {
        if self.on_demand {return quality::fields(st, vm_status, self.enabled, &self.cfg);}
        let eligible = scheduled_eligible(vm_status, st);
        json!({
            "scheduled_eligible": eligible,
            "next_scheduled_probe_at": if eligible { self.next_run_at() } else { None },
            "degraded_threshold": self.cfg.degraded_threshold,
            "image_key_available": st.is_some_and(|r| r.restricted),
        })
    }

    /// [`vm_degradation_view`] (or an `unknown` stub for a never-probed slot) plus
    /// [`Self::slot_fields`], for `openai_degradation` on Codex VM rows.
    pub fn vm_view(&self, vm_status: &str, st: Option<&PluginSlotStateRecord>) -> Value {
        let mut view = match st {
            Some(rec) => vm_degradation_view(rec),
            None => json!({ "status": "unknown", "consecutive_degraded": 0 }),
        };
        if let (Some(obj), Value::Object(extra)) =
            (view.as_object_mut(), self.slot_fields(vm_status, st))
        {
            obj.extend(extra);
        }
        view
    }
}

/// Healthy non-local proxy candidate eligible for automatic rotation.
#[derive(Clone, Debug, Default, Serialize, Deserialize)]
pub struct ProxyCandidate {
    pub id: String,
    pub host: String,
    pub port: u16,
    pub label: Option<String>,
    pub geo_country_code: Option<String>,
    pub running_vms: u32,
    pub bound_count: u32,
    pub bind_limit: u32,
}

/// Retry backoff delays (production: 10s busy / 5s transport; tests override to 0ms).
#[derive(Clone, Copy, Debug)]
pub struct RetryDelays {
    pub busy: Duration,
    pub transport: Duration,
}

impl Default for RetryDelays {
    fn default() -> Self {
        Self {
            busy: Duration::from_secs(10),
            transport: Duration::from_secs(5),
        }
    }
}

/// Classified result of a single audio probe attempt.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum ProbeOutcome {
    Inconclusive {
        detail: String,
    },
    Normal {
        detail: String,
    },
    Degraded {
        detail: String,
    },
    TransientError {
        error: String,
        retryable: bool,
        is_busy: bool,
    },
}

struct ProbeRound {
    before: Option<PluginSlotStateRecord>,
    outcome: ProbeOutcome,
    source: &'static str,
}

type CompletedProbe = (usize, Result<ProbeRound, String>);

impl ProbeRound {
    fn can_apply_to(&self, current: Option<&PluginSlotStateRecord>) -> bool {
        if current.is_some_and(is_manual_pelican_hold) {
            return false;
        }
        let before = self.before.as_ref();
        if before == current {
            return true;
        }
        let Some(latest) = current else { return false };
        latest.detection_source.as_deref() == Some("passive")
            && latest.last_probe_result.as_deref() == Some("normal")
            && latest.consecutive_degraded == 0
            && latest.restricted == before.is_some_and(|s| s.restricted)
            && latest.status
                == before
                    .filter(|s| needs_recovery(s))
                    .map_or("normal", |s| s.status.as_str())
            && before.and_then(slot_decision_id) == slot_decision_id(latest)
    }
}

/// Both administrator entry points must invalidate older probes, including after a passive OK.
pub fn apply_manual_recovery(st: &mut PluginSlotStateRecord, now: String) {
    st.restricted = false;
    st.restricted_at = None;
    st.restricted_reason = None;
    st.consecutive_degraded = 0;
    st.status = "normal".to_owned();
    st.detection_source = Some("manual_recover".to_owned());
    st.last_action = Some("MANUAL_RECOVER".to_owned());
    let mut signals = st
        .last_signals
        .take()
        .and_then(|v| v.as_object().cloned())
        .unwrap_or_default();
    signals.insert(
        "decision_id".into(),
        json!(uuid::Uuid::new_v4().to_string()),
    );
    st.last_signals = Some(Value::Object(signals));
    st.updated_at = now;
}

fn char_prefix(s: &str, max_chars: usize) -> String {
    s.chars().take(max_chars).collect()
}

/// Classify a `run_vm_test_chat` output JSON (with `require_codex_terminal: true`) into
/// `Normal` / `Degraded` / `Inconclusive` / `TransientError`.
pub fn classify_probe_outcome(res: &Value) -> ProbeOutcome {
    let ok = res.get("ok").and_then(Value::as_bool).unwrap_or(false);
    let status = res.get("status").and_then(Value::as_u64).unwrap_or(0) as u16;
    let ms = res.get("duration_ms").and_then(Value::as_i64).unwrap_or(0);

    if ok && (200..300).contains(&status) {
        return ProbeOutcome::Normal {
            detail: format!("200/OK ({ms}ms)"),
        };
    }

    let err_obj = res.get("error");
    let err_type = err_obj
        .and_then(|e| e.get("type"))
        .and_then(Value::as_str)
        .unwrap_or("");
    let err_code = err_obj
        .and_then(|e| e.get("code"))
        .and_then(Value::as_str)
        .unwrap_or("");
    let err_msg = err_obj
        .and_then(|e| e.get("message"))
        .and_then(Value::as_str)
        .unwrap_or("");
    let upstream_msg = err_obj
        .and_then(|e| e.get("upstream_message"))
        .and_then(Value::as_str)
        .unwrap_or("");
    let lower_blob = format!("{err_code} {err_msg} {upstream_msg}").to_ascii_lowercase();

    if status == 429 || matches!(err_code, "native_rate_limited" | "rate_limit_exceeded" | "pool_rate_limited") {
        return ProbeOutcome::TransientError {
            error: format!("rate_limited (HTTP {status}, {ms}ms)"),
            retryable: false,
            is_busy: true,
        };
    }
    let is_local_validation = matches!(
        err_code,
        "native_input_audio_unsupported"
            | "unsupported_audio_source"
            | "unsupported_native_content"
    ) || lower_blob.contains("x-vm2-native-validation");
    if is_local_validation {
        return ProbeOutcome::Inconclusive {
            detail: format!("探针本地校验拒绝，无法判定模型质量 (HTTP {status}, {ms}ms)"),
        };
    }

    // A committed SSE response can still fail in the bridge or in transit.
    // The old catch-alls could lock a healthy slot on the third such failure.
    // Keep the exact legacy upstream response, never infer from a field name.
    let explicit_rejection = err_code == "upstream_audio_rejected"
        || (status == 400
            && err_type == "upstream_error"
            && matches!(err_code, "" | "upstream_error")
            && err_msg.trim().eq_ignore_ascii_case("audio unsupported"));
    if explicit_rejection && (status == 400 || (200..300).contains(&status)) {
        return ProbeOutcome::Degraded {
            detail: format!("上游明确拒绝音频输入 (HTTP {status}, {ms}ms)"),
        };
    }
    if status == 400 {
        return ProbeOutcome::Inconclusive {
            detail: format!("请求被拒，未确认音频能力 (HTTP 400, {ms}ms)"),
        };
    }

    if (200..300).contains(&status) {
        // `require_codex_terminal: true` sets `type = "terminal_error"` when SSE ended without
        // `response.completed` (incomplete stream), which is a transient failure, not degradation.
        if err_type == "terminal_error"
            || matches!(
                err_code,
                "no_terminal_event" | "response_incomplete" | "response_not_completed"
            )
        {
            return ProbeOutcome::TransientError {
                error: format!("incomplete SSE ({ms}ms)"),
                retryable: false,
                is_busy: false,
            };
        }
        // Native bridge / transport / overload / auth failures are not proof of model degradation.
        let is_bridge_or_transport_err = matches!(
            err_code,
            "native_turn_failed"
                | "native_transport_failed"
                | "native_turn_timeout"
                | "native_turn_idle_timeout"
                | "native_upstream_idle_timeout"
                | "native_event_queue_overflow"
                | "native_thread_closed"
                | "native_unauthorized"
                | "server_is_overloaded"
                | "upstream_stream_error"
                | "stream_timeout"
                | "stream_disconnected"
                | "stream_reset"
        ) || err_code.starts_with("app_server_");
        if is_bridge_or_transport_err {
            let retryable = matches!(
                err_code,
                "server_is_overloaded"
                    | "native_turn_timeout"
                    | "stream_timeout"
            );
            let is_busy = err_code == "server_is_overloaded";
            return ProbeOutcome::TransientError {
                error: format!("SSE {err_code} ({ms}ms)"),
                retryable,
                is_busy,
            };
        }
        return ProbeOutcome::Inconclusive {
            detail: format!("探测流失败，未确认音频能力 (HTTP {status}, {ms}ms)"),
        };
    }

    let is_busy_err = lower_blob.contains("node_busy")
        || lower_blob.contains("slot_busy")
        || lower_blob.contains("node_cooldown");
    if matches!(status, 502 | 503 | 504) || is_busy_err {
        let label = if is_busy_err {
            format!("BUSY({status})")
        } else {
            format!("HTTP_{status}")
        };
        return ProbeOutcome::TransientError {
            error: label,
            retryable: true,
            is_busy: true,
        };
    }

    if status == 0 {
        // Transport / timeout errors are retryable; deterministic preflight rejections are not.
        let retryable = matches!(err_code, "aborted" | "fetch_error");
        let label = if !err_msg.is_empty() {
            if !err_code.is_empty() && !retryable {
                format!("{err_code}: {}", char_prefix(err_msg, 80))
            } else {
                char_prefix(err_msg, 80)
            }
        } else if !err_code.is_empty() {
            err_code.to_owned()
        } else {
            "unknown error".to_owned()
        };
        return ProbeOutcome::TransientError {
            error: label,
            retryable,
            is_busy: false,
        };
    }

    ProbeOutcome::TransientError {
        error: format!("HTTP_{status}: {}", char_prefix(err_msg, 80)),
        retryable: false,
        is_busy: false,
    }
}

/// Select the next healthy non-local proxy matching `run_hourly.py::pick_next_proxy`:
/// - Exclude the current proxy and proxies that are already at `bind_limit`.
/// - Prefer untried proxies (`tried_rank == 0`), then least-recently-tried (`tried_rank`),
///   then fewest `running_vms`, then `host` ascending.
pub fn pick_next_proxy<'a>(
    current_proxy_id: Option<&str>,
    proxies: &'a [ProxyCandidate],
    tried_proxies: &[String],
) -> Option<&'a ProxyCandidate> {
    let cur = current_proxy_id.unwrap_or("");
    let mut candidates: Vec<&ProxyCandidate> = proxies
        .iter()
        .filter(|p| {
            p.id != cur
                && !p.host.is_empty()
                && !p.host.eq_ignore_ascii_case("local")
                && (p.bind_limit == 0 || p.bound_count < p.bind_limit)
        })
        .collect();
    if candidates.is_empty() {
        return None;
    }
    candidates.sort_by(|a, b| {
        let rank_of = |pid: &str| -> usize {
            match tried_proxies.iter().rposition(|x| x == pid) {
                Some(idx) => idx + 1,
                None => 0,
            }
        };
        (rank_of(&a.id), a.running_vms, a.host.as_str()).cmp(&(
            rank_of(&b.id),
            b.running_vms,
            b.host.as_str(),
        ))
    });
    candidates.first().copied()
}

/// External world port for [`OpenAiDegradedMonitor`].
pub trait OpenAiDegradedWorld: Send + Sync {
    fn decisions(&self) -> &SlotDecisions;
    fn binding_matches(&self, slot: &OpenAiSlotInfo) -> bool;
    fn save_probe_state<'a>(
        &'a self,
        slot: &'a OpenAiSlotInfo,
        rec: &'a PluginSlotStateRecord,
        expected: Option<&'a PluginSlotStateRecord>,
    ) -> BoxFut<'a, Result<(), String>>;
    fn list_openai_slots(&self) -> BoxFut<'_, Vec<OpenAiSlotInfo>>;
    fn list_healthy_proxies(&self) -> BoxFut<'_, Vec<ProxyCandidate>>;
    fn probe_slot_audio<'a>(
        &'a self,
        vm_id: &'a str,
        model: &'a str,
        session_id: &'a str,
        timeout_ms: u64,
    ) -> BoxFut<'a, Value>;
    fn set_schedule_level<'a>(
        &'a self,
        vm_id: &'a str,
        level: Option<u8>,
    ) -> BoxFut<'a, Result<(), String>>;
    fn switch_proxy<'a>(
        &'a self,
        slot: &'a OpenAiSlotInfo,
        old_proxy_id: Option<&'a str>,
        new_proxy_id: &'a str,
    ) -> BoxFut<'a, Result<(), String>>;
    fn refresh_openai_quota<'a>(&'a self, vm_id: &'a str) -> BoxFut<'a, Result<(), String>>;
    fn load_plugin(&self) -> BoxFut<'_, Result<Option<PluginRecord>, String>>;
    fn save_plugin<'a>(&'a self, rec: &'a PluginRecord) -> BoxFut<'a, Result<(), String>>;
    fn update_last_run<'a>(
        &'a self,
        default_enabled: bool,
        default_config: &'a Value,
        last_run_at: &'a str,
        summary: &'a Value,
    ) -> BoxFut<'a, Result<(), String>>;
    fn load_slot_states(
        &self,
    ) -> BoxFut<'_, Result<HashMap<String, PluginSlotStateRecord>, String>>;
    fn get_slot_state<'a>(
        &'a self,
        vm_id: &'a str,
    ) -> BoxFut<'a, Result<Option<PluginSlotStateRecord>, String>> {
        Box::pin(async move {
            let mut map = self.load_slot_states().await?;
            Ok(map.remove(vm_id))
        })
    }
    fn save_slot_state<'a>(
        &'a self,
        rec: &'a PluginSlotStateRecord,
    ) -> BoxFut<'a, Result<(), String>>;
    fn set_degraded_restricted<'a>(
        &'a self,
        _vm_id: &'a str,
        _restricted: bool,
        _reason: Option<&'a str>,
    ) -> BoxFut<'a, Result<(), String>> {
        Box::pin(async { Ok(()) })
    }
    fn insert_run<'a>(
        &'a self,
        rec: &'a PluginRunRecord,
    ) -> BoxFut<'a, Result<PluginRunRecord, String>>;
    fn list_runs(&self, limit: i64) -> BoxFut<'_, Result<Vec<PluginRunRecord>, String>>;
    fn on_state_changed(&self) {}
}

#[derive(Clone, Debug)]
pub struct PluginRunError {
    pub status: u16,
    pub code: &'static str,
    pub message: String,
}

impl PluginRunError {
    pub fn bad_request(code: &'static str, message: impl Into<String>) -> Self {
        Self {
            status: 400,
            code,
            message: message.into(),
        }
    }

    pub fn not_found(code: &'static str, message: impl Into<String>) -> Self {
        Self {
            status: 404,
            code,
            message: message.into(),
        }
    }

    pub fn conflict(code: &'static str, message: impl Into<String>) -> Self {
        Self {
            status: 409,
            code,
            message: message.into(),
        }
    }

    pub fn internal(message: impl Into<String>) -> Self {
        Self {
            status: 500,
            code: "plugin_error",
            message: message.into(),
        }
    }
}

/// Result of a completed batch or single-slot probe run.
#[derive(Clone, Debug, Serialize)]
pub struct OpenAiDegradedRunResult {
    pub run: PluginRunRecord,
    pub results: Vec<Value>,
}

/// Passive real-time observation fed from `gateway-upstream`'s Codex response observer.
#[derive(Clone, Debug)]
pub struct PassiveDegradationInput {
    pub vm_id: String,
    pub degraded: bool,
    pub model: String,
    pub detail: String,
    pub signals: Value,
}

/// Core runner for the `openai-degraded` built-in plugin.
pub struct OpenAiDegradedMonitor {
    world: Arc<dyn OpenAiDegradedWorld>,
    now: Arc<dyn Fn() -> i64 + Send + Sync>,
    delays: RetryDelays,
    native_only: bool,
    reviews: Option<Arc<dyn quality::ReviewPort>>,
    running: AtomicBool,
    run_lock: tokio::sync::Mutex<()>,
    state_lock: tokio::sync::Mutex<()>,
}

impl OpenAiDegradedMonitor {
    pub fn new(
        world: Arc<dyn OpenAiDegradedWorld>,
        now: Arc<dyn Fn() -> i64 + Send + Sync>,
    ) -> Self {
        Self::with_delays(world, now, RetryDelays::default())
    }

    pub fn with_delays(
        world: Arc<dyn OpenAiDegradedWorld>,
        now: Arc<dyn Fn() -> i64 + Send + Sync>,
        delays: RetryDelays,
    ) -> Self {
        Self {
            world,
            now,
            delays,
            reviews: None,
            native_only: std::env::var("VM2_NATIVE_ONLY").as_deref() == Ok("1"),
            running: AtomicBool::new(false),
            run_lock: tokio::sync::Mutex::new(()),
            state_lock: tokio::sync::Mutex::new(()),
        }
    }

    pub fn is_running(&self) -> bool {
        self.running.load(Ordering::Acquire)
    }

    fn now_ms(&self) -> i64 {
        (self.now)()
    }

    fn now_iso(&self) -> String {
        vm2_slot::util::iso_from_ms(self.now_ms())
    }

    async fn load_effective_record(
        &self,
    ) -> Result<(bool, OpenAiDegradedConfig, Option<PluginRecord>), String> {
        let rec = self.world.load_plugin().await?;
        let mut enabled = rec.as_ref().is_some_and(|r| r.enabled);
        let mut cfg = OpenAiDegradedConfig::from_stored(rec.as_ref().map(|r| &r.config));
        if self.reviews.is_some() {
            enabled = quality::auto(rec.as_ref());
            cfg.degraded_threshold = quality::threshold(&cfg);
        }
        Ok((enabled, cfg, rec))
    }

    /// Summary card for `GET /api/panel/plugins`.
    pub async fn summary(&self) -> Result<Value, PluginRunError> {
        let (enabled, cfg, rec) = self
            .load_effective_record()
            .await
            .map_err(PluginRunError::internal)?;
        let slots = self.world.list_openai_slots().await;
        let states = self
            .world
            .load_slot_states()
            .await
            .map_err(PluginRunError::internal)?;
        let mut normal = 0usize;
        let mut degraded = 0usize;
        let mut unknown = 0usize;
        let mut with_error = 0usize;
        let mut restricted = 0usize;
        let sched = ScheduleContext::from_record(rec.as_ref(), self.now_ms());
        let scheduled_target_count = slots.iter().filter(|s| {
            sched.slot_fields(&s.status,states.get(&s.id))["scheduled_eligible"] == true
        }).count();
        let review_budget = if self.reviews.is_some() {
            let runs = self.world.list_runs(512).await.map_err(PluginRunError::internal)?;
            Some(quality::budget(&runs, slots.len(), self.now_ms()))
        } else { None };
        for s in &slots {
            match states.get(&s.id) {
                Some(st) => {
                    match st.status.as_str() {
                        "normal" => normal += 1,
                        "degraded" => degraded += 1,
                        _ => unknown += 1,
                    }
                    if st.last_error.is_some() {
                        with_error += 1;
                    }
                    if st.restricted {
                        restricted += 1;
                    }
                }
                None => unknown += 1,
            }
        }
        Ok(json!({
            "id": PLUGIN_ID,
            "name": PLUGIN_NAME,
            "description": if self.reviews.is_some() { "连续异常或自动静置到期时，按需复核音频转写与规则题。结果只反映任务表现。" } else { PLUGIN_DESCRIPTION },
            "review_mode": if self.reviews.is_some() { "on_demand" } else { "scheduled" },
            "review_budget": review_budget,
            "version": PLUGIN_VERSION,
            "category": PLUGIN_CATEGORY,
            "builtin": true,
            "enabled": enabled,
            "running": self.is_running(),
            "config": cfg.to_json(),
            "default_config": OpenAiDegradedConfig::default().to_json(),
            "last_run_at": rec.as_ref().and_then(|r| r.last_run_at.clone()),
            "last_run_summary": rec.as_ref().and_then(|r| r.last_run_summary.clone()),
            "updated_at": rec.as_ref().map(|r| r.updated_at.clone()),
            "next_scheduled_run_at": sched.next_run_at(),
            "scheduled_target_count": scheduled_target_count,
            "stats": {
                "total_slots": slots.len(),
                "running_slots": slots.iter().filter(|s| s.status == "running").count(),
                "normal": normal,
                "degraded": degraded,
                "unknown": unknown,
                "with_error": with_error,
                "restricted": restricted,
            }
        }))
    }

    /// Full detail view for `GET /api/panel/plugins/openai-degraded`.
    pub async fn detail(&self, runs_limit: i64) -> Result<Value, PluginRunError> {
        let mut base = self.summary().await?;
        let rec = self
            .world
            .load_plugin()
            .await
            .map_err(PluginRunError::internal)?;
        let sched = ScheduleContext::from_record(rec.as_ref(), self.now_ms());
        let slots = self.world.list_openai_slots().await;
        let states = self
            .world
            .load_slot_states()
            .await
            .map_err(PluginRunError::internal)?;
        let runs = self
            .world
            .list_runs(runs_limit)
            .await
            .map_err(PluginRunError::internal)?;

        let slot_views: Vec<Value> = slots
            .into_iter()
            .map(|slot| {
                let st = states.get(&slot.id);
                let mut view = json!({
                    "vm_id": slot.id,
                    "vm_name": slot.name,
                    "email": slot.email,
                    "vm_status": slot.status,
                    "schedulable": slot.schedulable,
                    "proxy_id": slot.proxy_id,
                    "proxy_host": slot.proxy_host,
                    "proxy_port": slot.proxy_port,
                    "proxy_label": slot.proxy_label,
                    "schedule_level": slot.schedule_level,
                    "plan_type": slot.plan_type,
                    "status": st.map_or("unknown", |r| r.status.as_str()),
                    "consecutive_degraded": st.map_or(0, |r| r.consecutive_degraded),
                    "last_probe_at": st.and_then(|r| r.last_probe_at.clone()),
                    "last_probe_result": st.and_then(|r| r.last_probe_result.clone()),
                    "last_probe_detail": st.and_then(|r| r.last_probe_detail.clone()),
                    "last_error": st.and_then(|r| r.last_error.clone()),
                    "last_error_at": st.and_then(|r| r.last_error_at.clone()),
                    "last_model": st.and_then(|r| r.last_model.clone()),
                    "last_action": st.and_then(|r| r.last_action.clone()),
                    "detection_source": st.and_then(|r| r.detection_source.clone()),
                    "last_signals": st.and_then(quality::public_signals),
                    "restricted": st.is_some_and(|r| r.restricted),
                    "restricted_at": st.and_then(|r| r.restricted_at.clone()),
                    "restricted_reason": st.and_then(|r| r.restricted_reason.clone()),
                    "tried_proxies": st.map(|r| r.tried_proxies.clone()).unwrap_or_default(),
                    "switches": st.map(|r| r.switches.clone()).unwrap_or_default(),
                    "updated_at": st.map(|r| r.updated_at.clone()),
                });
                if let (Some(obj), Value::Object(extra)) =
                    (view.as_object_mut(), sched.slot_fields(&slot.status, st))
                {
                    obj.extend(extra);
                }
                view
            })
            .collect();

        if let Some(obj) = base.as_object_mut() {
            obj.insert("slots".into(), json!(slot_views));
            obj.insert("runs".into(), json!(runs));
        }
        Ok(base)
    }

    /// Update enabled flag and/or config fields (`PUT /api/panel/plugins/openai-degraded`).
    pub async fn update(&self, body: &Value) -> Result<Value, PluginRunError> {
        let Some(obj) = body.as_object() else {
            return Err(PluginRunError::bad_request(
                "invalid_body",
                "request body must be a JSON object",
            ));
        };
        let (cur_enabled, cur_cfg, cur_rec) = self
            .load_effective_record()
            .await
            .map_err(PluginRunError::internal)?;

        let enabled = match obj.get("enabled") {
            None => cur_enabled,
            Some(Value::Bool(b)) => *b,
            Some(_) => {
                return Err(PluginRunError::bad_request(
                    "invalid_config",
                    "enabled must be a boolean",
                ));
            }
        };

        let next_cfg = match obj.get("config") {
            None | Some(Value::Null) => cur_cfg,
            Some(patch) => OpenAiDegradedConfig::apply_patch(&cur_cfg, patch)
                .map_err(|msg| PluginRunError::bad_request("invalid_config", msg))?,
        };

        let on_demand = self.reviews.is_some();
        if on_demand && (next_cfg.degraded_threshold<3 || next_cfg.model.len()>120 || !next_cfg.model.bytes().all(|b| b.is_ascii_alphanumeric() || b"._/-".contains(&b))) {
            return Err(PluginRunError::bad_request("invalid_config", "按需复核要求至少 3 条连续异常及有效模型名"));
        }
        let rec = PluginRecord {
            id: PLUGIN_ID.to_owned(),
            // Keep the old periodic scanner off even when restarting an older binary.
            enabled: enabled && !on_demand,
            config: if on_demand { quality::stored(&next_cfg, enabled) } else { next_cfg.to_json() },
            last_run_at: cur_rec.as_ref().and_then(|r| r.last_run_at.clone()),
            last_run_summary: cur_rec.as_ref().and_then(|r| r.last_run_summary.clone()),
            updated_at: self.now_iso(),
        };
        self.world
            .save_plugin(&rec)
            .await
            .map_err(PluginRunError::internal)?;
        self.world.on_state_changed();
        self.detail(50).await
    }

    /// Scheduled leader tick: runs only if enabled, `scheduled_probe_enabled` is true, and
    /// `interval_sec` elapsed since `last_run_at`.
    pub async fn maybe_run_scheduled(&self) -> Option<OpenAiDegradedRunResult> {
        if self.reviews.is_some() {
            return match self.run_review(None).await {
                Ok(result) => result,
                Err(e) => {
                    if !matches!(e.code, "plugin_busy" | "quality_budget") { tracing::warn!(code=e.code, "quality review unavailable"); }
                    None
                }
            };
        }
        let Ok((enabled, cfg, rec)) = self.load_effective_record().await else {
            return None;
        };
        let now_ms = self.now_ms();
        let last_run_at = rec.as_ref().and_then(|r| r.last_run_at.as_deref());
        let due_ms = next_scheduled_run_ms(enabled, &cfg, last_run_at, now_ms)?;
        if due_ms > now_ms {
            return None;
        }
        match self.run_internal("scheduled", None).await {
            Ok(res) => Some(res),
            Err(e)
                if matches!(
                    e.code,
                    "plugin_busy" | "plugin_disabled" | "scheduled_probe_disabled"
                ) =>
            {
                None
            }
            Err(e) => {
                tracing::warn!(
                    code = e.code,
                    error = %e.message,
                    "[plugin:openai-degraded] scheduled run failed"
                );
                None
            }
        }
    }

    /// Manual trigger (`POST /api/panel/plugins/openai-degraded/run`).
    pub async fn run_now(
        &self,
        vm_id: Option<&str>,
    ) -> Result<OpenAiDegradedRunResult, PluginRunError> {
        let target = vm_id.map(str::trim).filter(|s| !s.is_empty());
        if self.reviews.is_some() {
            let id=target.ok_or_else(|| PluginRunError::bad_request("quality_single_only", "请选择一个槽位复核，不支持全池批量执行"))?;
            return self.run_review(Some(id)).await?.ok_or_else(||PluginRunError::conflict("quality_unavailable", "当前无法复核"));
        }
        let trigger = if target.is_some() { "single" } else { "manual" };
        self.run_internal(trigger, target).await
    }

    /// Record a passive real-time Codex observation from live upstream traffic.
    ///
    /// Independent of the scheduled hourly audio-probe toggle (`enabled`): gated strictly by
    /// `cfg.passive_detect_enabled` (default `true`). When `consecutive_degraded` reaches
    /// `cfg.degraded_threshold` (default `3`) and `cfg.restrict_on_degraded` (default `true`),
    /// places the slot into `openai_degraded` scheduling restriction until manually recovered.
    /// Normal observations reset `consecutive_degraded` to `0` and mark `status = "normal"`,
    /// while preserving any active manual-recovery restriction until the operator explicitly
    /// clears it.
    pub async fn record_passive_observation(
        &self,
        input: PassiveDegradationInput,
    ) -> Result<Option<PluginSlotStateRecord>, String> {
        let vm_id = input.vm_id.trim().to_owned();
        if vm_id.is_empty() || self.native_only
            || input.signals.get("transport").and_then(Value::as_str) == Some("app-server")
            || input.signals.get("observation_only").and_then(Value::as_bool) == Some(true)
        {
            return Ok(None);
        }
        let (_, cfg, _) = self.load_effective_record().await?;
        if !cfg.passive_detect_enabled {
            return Ok(None);
        }

        let _state_guard = self.world.decisions().slot(&vm_id).lock_owned().await;
        let ts = self.now_iso();
        let mut st_rec =
            self.world
                .get_slot_state(&vm_id)
                .await?
                .unwrap_or_else(|| PluginSlotStateRecord {
                    plugin_id: PLUGIN_ID.to_owned(),
                    vm_id: vm_id.clone(),
                    status: "unknown".to_owned(),
                    ..Default::default()
                });
        // Live traffic never rewrites an administrator's hold: replacing its reason would let
        // the next automatic probe lift it.
        if is_manual_pelican_hold(&st_rec) {
            return Ok(None);
        }
        st_rec.plugin_id = PLUGIN_ID.to_owned();
        st_rec.vm_id = vm_id.clone();

        if manual_hold(&st_rec) {
            return Ok(None);
        }
        let was_restricted = st_rec.restricted;
        st_rec.detection_source = Some("passive".to_owned());
        st_rec.last_signals = Some(input.signals);
        st_rec.last_probe_at = Some(ts.clone());
        st_rec.last_model = Some(input.model);
        st_rec.last_error = None;
        st_rec.last_error_at = None;
        st_rec.updated_at = ts.clone();

        let mut restrict_changed_to_true = false;
        if input.degraded {
            st_rec.status = "degraded".to_owned();
            st_rec.consecutive_degraded = st_rec.consecutive_degraded.saturating_add(1);
            st_rec.last_probe_result = Some("degraded".to_owned());
            st_rec.last_probe_detail = Some(input.detail);
            if st_rec.consecutive_degraded as u32 >= cfg.degraded_threshold
                && cfg.restrict_on_degraded
            {
                st_rec.restricted = true;
                if st_rec.restricted_at.is_none() {
                    st_rec.restricted_at = Some(ts.clone());
                }
                st_rec.restricted_reason = Some(RESTRICT_REASON_OPENAI_DEGRADED.to_owned());
                st_rec.last_action = Some("RESTRICTED (passive)".to_owned());
                if !was_restricted {
                    restrict_changed_to_true = true;
                }
            } else if !st_rec.restricted {
                st_rec.last_action = Some(format!(
                    "PASSIVE_DEGRADED ({}/{})",
                    st_rec.consecutive_degraded, cfg.degraded_threshold
                ));
            }
        } else {
            st_rec.status = "normal".to_owned();
            st_rec.consecutive_degraded = 0;
            st_rec.last_probe_result = Some("normal".to_owned());
            st_rec.last_probe_detail = Some(input.detail);
            if !st_rec.restricted {
                st_rec.last_action = Some("PASSIVE_OK".to_owned());
            }
        }

        self.world.save_slot_state(&st_rec).await?;
        if restrict_changed_to_true {
            if let Err(e) = self
                .world
                .set_degraded_restricted(&vm_id, true, Some(RESTRICT_REASON_OPENAI_DEGRADED))
                .await
            {
                tracing::warn!(
                    vm_id = %vm_id,
                    error = %e,
                    "[plugin:openai-degraded] failed to push degraded restriction to scheduler"
                );
            }
        }
        self.world.on_state_changed();
        Ok(Some(st_rec))
    }

    /// Apply an administrator verdict from the pelican / Dubias panels and push it to the
    /// scheduler. `degraded = false` lifts only a hold created by such a verdict, never an
    /// automatic restriction.
    pub async fn apply_manual_review(&self, vm_id: &str, degraded: bool) -> Result<(), String> {
        let _state_guard = self.state_lock.lock().await;
        let ts = self.now_iso();
        let mut rec =
            self.world
                .get_slot_state(vm_id)
                .await?
                .unwrap_or_else(|| PluginSlotStateRecord {
                    plugin_id: PLUGIN_ID.to_owned(),
                    vm_id: vm_id.to_owned(),
                    status: "unknown".to_owned(),
                    ..Default::default()
                });
        if degraded {
            rec.status = "degraded".to_owned();
            rec.restricted = true;
            rec.restricted_at = Some(ts.clone());
            rec.restricted_reason = Some(MANUAL_RESTRICTION.to_owned());
            rec.detection_source = Some("manual_pelican".to_owned());
            rec.last_action = Some("MANUAL_RESTRICT".to_owned());
            rec.consecutive_degraded = 0;
            if let Some(signals) = rec.last_signals.as_mut().and_then(Value::as_object_mut) {
                signals.remove("quality");
            }
            rec.updated_at = ts;
        } else if is_manual_pelican_hold(&rec) {
            apply_manual_recovery(&mut rec, ts);
        } else {
            return Ok(());
        }
        self.world.save_slot_state(&rec).await?;
        self.world
            .set_degraded_restricted(vm_id, degraded, degraded.then_some(MANUAL_RESTRICTION))
            .await?;
        self.world.on_state_changed();
        Ok(())
    }

    /// Annotate a manual-hold slot as `suspected_recovered` after a high-confidence Dubias match
    /// without lifting the administrator's restriction.
    pub async fn note_suspected_recovery(
        &self,
        vm_id: &str,
        model: &str,
        detail: &str,
        fingerprint: &Value,
        at: &str,
    ) -> Result<bool, String> {
        let _state_guard = self.state_lock.lock().await;
        let Some(mut rec) = self.world.get_slot_state(vm_id).await? else {
            return Ok(false);
        };
        if !is_manual_pelican_hold(&rec) {
            return Ok(false);
        }
        let mut signals = rec
            .last_signals
            .take()
            .filter(Value::is_object)
            .unwrap_or_else(|| json!({}));
        if !signals["quality"].is_object() {
            signals["quality"] = json!({});
        }
        let quality = &mut signals["quality"];
        quality["suspected_recovered"] = json!(true);
        quality["suspected_recovered_at"] = json!(at);
        quality["suspected_recovered_model"] = json!(model);
        quality["suspected_recovered_detail"] = json!(detail);
        quality["suspected_recovered_fingerprint"] = fingerprint.clone();
        rec.last_signals = Some(signals);
        rec.updated_at = at.to_owned();
        self.world.save_slot_state(&rec).await?;
        self.world.on_state_changed();
        Ok(true)
    }

    /// Manually recover a slot from `openai_degraded` scheduling restriction
    /// (`POST /api/panel/plugins/openai-degraded/recover`).
    pub async fn recover_slot(&self, vm_id: &str) -> Result<Value, PluginRunError> {
        let vm_id = vm_id.trim();
        if vm_id.is_empty() {
            return Err(PluginRunError::bad_request(
                "invalid_vm_id",
                "vm_id 不能为空",
            ));
        }

        let mut revision = self.world.decisions().slot(vm_id).lock_owned().await;
        let existing = self
            .world
            .get_slot_state(vm_id)
            .await
            .map_err(PluginRunError::internal)?;
        let slot_exists = existing.is_some()
            || self
                .world
                .list_openai_slots()
                .await
                .iter()
                .any(|s| s.id == vm_id);
        if !slot_exists {
            return Err(PluginRunError::not_found(
                "vm_not_found",
                format!("未找到 OpenAI/Codex 槽位: {vm_id}"),
            ));
        }

        let ts = self.now_iso();
        let mut st_rec = existing.unwrap_or_else(|| PluginSlotStateRecord {
            plugin_id: PLUGIN_ID.to_owned(),
            vm_id: vm_id.to_owned(),
            status: "unknown".to_owned(),
            ..Default::default()
        });
        st_rec.plugin_id = PLUGIN_ID.to_owned();
        st_rec.vm_id = vm_id.to_owned();
        let was_restricted = st_rec.restricted;
        mark_review(&mut st_rec, None, &ts);

        self.world
            .save_slot_state(&st_rec)
            .await
            .map_err(PluginRunError::internal)?;
        *revision = revision.wrapping_add(1);
        self.world
            .set_degraded_restricted(vm_id, false, None)
            .await
            .map_err(PluginRunError::internal)?;
        self.world.on_state_changed();

        Ok(json!({
            "plugin_id": PLUGIN_ID,
            "vm_id": vm_id,
            "recovered": true,
            "was_restricted": was_restricted,
            "slot": vm_degradation_view(&st_rec),
        }))
    }

    async fn probe_with_retries(&self, slot: &OpenAiSlotInfo, cfg: &OpenAiDegradedConfig) -> ProbeOutcome {
        let max_attempts = cfg.max_busy_retries.saturating_add(1);
        let mut last_outcome = ProbeOutcome::TransientError {
            error: "unknown".to_owned(),
            retryable: false,
            is_busy: false,
        };
        for attempt in 0..max_attempts {
            if !self.world.binding_matches(slot) {
                return ProbeOutcome::Inconclusive { detail: "探测账号或凭据已变更".into() };
            }
            let vm_id = &slot.id;
            let sid = format!("audio-probe-{vm_id}-{}", uuid::Uuid::new_v4());
            let raw = self
                .world
                .probe_slot_audio(vm_id, &cfg.model, &sid, cfg.timeout_ms)
                .await;
            let outcome = classify_probe_outcome(&raw);
            match &outcome {
                ProbeOutcome::Normal { .. }
                | ProbeOutcome::Inconclusive { .. }
                | ProbeOutcome::Degraded { .. } => return outcome,
                ProbeOutcome::TransientError {
                    retryable, is_busy, ..
                } => {
                    last_outcome = outcome.clone();
                    if *retryable && attempt + 1 < max_attempts {
                        let delay = if *is_busy {
                            self.delays.busy
                        } else {
                            self.delays.transport
                        };
                        if !delay.is_zero() {
                            tokio::time::sleep(delay).await;
                        }
                        continue;
                    }
                    return last_outcome;
                }
            }
        }
        last_outcome
    }

    async fn run_internal(
        &self,
        trigger_kind: &str,
        single_vm_id: Option<&str>,
    ) -> Result<OpenAiDegradedRunResult, PluginRunError> {
        let Ok(_guard) = self.run_lock.try_lock() else {
            return Err(PluginRunError::conflict(
                "plugin_busy",
                "openai-degraded 正在执行探测，请稍后重试",
            ));
        };
        struct RunFlag<'a>(&'a AtomicBool);
        impl Drop for RunFlag<'_> {
            fn drop(&mut self) {
                self.0.store(false, Ordering::Release);
            }
        }
        self.running.store(true, Ordering::Release);
        let _flag = RunFlag(&self.running);

        let (enabled, cfg, _) = self
            .load_effective_record()
            .await
            .map_err(PluginRunError::internal)?;

        let all_slots = self.world.list_openai_slots().await;
        let before = self.world.load_slot_states().await.map_err(PluginRunError::internal)?;
        let targets: Vec<OpenAiSlotInfo> = match single_vm_id {
            Some(vid) => {
                let found = all_slots.into_iter().find(|s| s.id == vid).ok_or_else(|| {
                    PluginRunError::not_found(
                        "vm_not_found",
                        format!("未找到 OpenAI/Codex 槽位: {vid}"),
                    )
                })?;
                vec![found]
            }
            // Scheduled rounds re-check only degraded / restricted / never-probed slots.
            None if trigger_kind == "scheduled" => {
                all_slots
                    .into_iter()
                    .filter(|s| scheduled_eligible(&s.status, before.get(&s.id)))
                    .collect()
            }
            // Manual "run all" probes every running slot, normal ones included.
            None => all_slots
                .into_iter()
                .filter(|s| s.status == "running")
                .collect(),
        };

        let started_at = self.now_iso();
        // Probe target slots concurrently up to `cfg.concurrency`.
        let sem = Arc::new(Semaphore::new(cfg.concurrency.max(1)));
        let mut probe_futs = Vec::with_capacity(targets.len());
        let mut revisions = HashMap::with_capacity(targets.len());
        for slot in &targets {
            let sem_c = Arc::clone(&sem);
            let vid = slot.id.clone();
            let cfg_c = cfg.clone();
            let revision = *self.world.decisions().slot(&vid).lock_owned().await;
            revisions.insert(vid.clone(), revision);
            probe_futs.push(async move {
                let _permit = sem_c.acquire_owned().await;
                let outcome = self.probe_with_retries(slot, &cfg_c).await;
                (vid, outcome)
            });
        }
        let mut outcomes: HashMap<String, ProbeOutcome> = HashMap::with_capacity(targets.len());
        for (vid, outcome) in futures_join_all(probe_futs).await {
            outcomes.insert(vid, outcome);
        }

        let ts = self.now_iso();
        let mut normal_count: i32 = 0;
        let mut degraded_count: i32 = 0;
        let mut inconclusive_count: i32 = 0;
        let mut error_count: i32 = 0;
        let mut switched: Vec<Value> = Vec::new();
        let mut slot_results: Vec<Value> = Vec::with_capacity(targets.len());

        for slot in &targets {
            let revision = self.world.decisions().slot(&slot.id).lock_owned().await;
            if revisions.get(&slot.id) != Some(&*revision) || !self.world.binding_matches(slot) {
                error_count += 1;
                inconclusive_count += 1;
                slot_results.push(json!({
                    "vm_id": slot.id, "vm_name": slot.name, "email": slot.email,
                    "result": "inconclusive", "action": "STALE_PROBE_SKIPPED",
                    "detail": "账号、凭据或人工判断已更新，跳过本次探针回写",
                }));
                continue;
            }
            let current = match self.world.get_slot_state(&slot.id).await {
                Ok(rec) => rec,
                Err(e) => {
                    tracing::warn!(
                        vm_id = %slot.id,
                        error = %e,
                        "[plugin:openai-degraded] failed to read current slot state, skipping probe writeback"
                    );
                    error_count += 1;
                    slot_results.push(json!({
                        "vm_id": slot.id,
                        "vm_name": slot.name,
                        "email": slot.email,
                        "result": "error",
                        "detail": "读取最新槽位状态失败，已跳过探测回写",
                    }));
                    continue;
                }
            };
            if current.as_ref() != before.get(&slot.id) {
                error_count += 1;
                inconclusive_count += 1;
                slot_results.push(json!({
                    "vm_id": slot.id, "vm_name": slot.name, "email": slot.email,
                    "result": "inconclusive", "action": "STALE_PROBE_SKIPPED",
                    "detail": "探测期间状态已更新，跳过回写",
                }));
                continue;
            }
            let mut st_rec = current.clone().unwrap_or_else(|| PluginSlotStateRecord {
                status: "unknown".to_owned(), ..Default::default()
            });
            st_rec.plugin_id = PLUGIN_ID.to_owned();
            st_rec.vm_id = slot.id.clone();

            let cur_px = slot.proxy_id.as_deref().unwrap_or("").trim().to_owned();
            if !cur_px.is_empty()
                && st_rec.tried_proxies.last().map(String::as_str) != Some(cur_px.as_str())
            {
                st_rec.tried_proxies.push(cur_px.clone());
                if st_rec.tried_proxies.len() > MAX_TRIED_PROXIES {
                    let drop_n = st_rec.tried_proxies.len() - MAX_TRIED_PROXIES;
                    st_rec.tried_proxies.drain(..drop_n);
                }
            }

            let outcome = outcomes
                .remove(&slot.id)
                .unwrap_or(ProbeOutcome::TransientError {
                    error: "no_result".to_owned(),
                    retryable: false,
                    is_busy: false,
                });

            let was_restricted = st_rec.restricted;
            let held = manual_hold(&st_rec);
            let held_state = held.then(|| st_rec.clone());
            let prior = st_rec.last_signals.clone().unwrap_or(Value::Null);
            let review = prior.get("manual_review").cloned();
            // Counts from older releases combined unrelated passive and audio
            // events. Only continue an explicit streak for this probe model.
            if self.native_only || st_rec.detection_source.as_deref() == Some("passive") {
                st_rec.consecutive_degraded = prior.get("audio_streak")
                    .and_then(Value::as_u64)
                    .and_then(|n| i32::try_from(n).ok())
                    .filter(|_| st_rec.last_model.as_deref() == Some(cfg.model.as_str()))
                    .unwrap_or(0);
            }
            let mut newly_restricted = false;
            let mut rotate = false;
            let (result_label, detail_str, mut action_str) = match outcome {
                ProbeOutcome::Inconclusive { detail } => {
                    // Existing reporting schema counts all unsuccessful probes as errors.
                    error_count += 1;
                    inconclusive_count += 1;
                    // Incompatible audio says nothing about earlier signals.
                    st_rec.last_probe_result = Some("inconclusive".to_owned());
                    st_rec.last_probe_detail = Some(detail.clone());
                    st_rec.detection_source = Some("audio_probe".to_owned());
                    st_rec.last_signals = Some(json!({
                        "source": "audio_probe", "degraded": null, "detail": detail,
                    }));
                    st_rec.last_error = None;
                    st_rec.last_error_at = None;
                    ("inconclusive", detail, "OBSERVE_ONLY".to_owned())
                }
                ProbeOutcome::Normal { detail } => {
                    normal_count += 1;
                    st_rec.status = "normal".to_owned();
                    st_rec.consecutive_degraded = 0;
                    st_rec.last_probe_result = Some("normal".to_owned());
                    st_rec.last_probe_detail = Some(detail.clone());
                    st_rec.detection_source = Some("audio_probe".to_owned());
                    st_rec.last_signals = Some(json!({
                        "source": "audio_probe",
                        "degraded": false,
                        "detail": detail,
                    }));
                    st_rec.last_error = None;
                    st_rec.last_error_at = None;
                    // A verified audio probe pass lifts an existing openai_degraded restriction (same path as
                    // manual recovery); the slot's schedule_level is left exactly as configured.
                    let action = if was_restricted && !held {
                        st_rec.restricted = false;
                        st_rec.restricted_at = None;
                        st_rec.restricted_reason = None;
                        "AUTO_RECOVER".to_owned()
                    } else {
                        "-".to_owned()
                    };
                    ("normal", detail, action)
                }
                ProbeOutcome::Degraded { detail } => {
                    degraded_count += 1;
                    st_rec.status = "degraded".to_owned();
                    st_rec.consecutive_degraded = st_rec.consecutive_degraded.saturating_add(1);
                    st_rec.last_probe_result = Some("degraded".to_owned());
                    st_rec.last_probe_detail = Some(detail.clone());
                    st_rec.detection_source = Some("audio_probe".to_owned());
                    st_rec.last_signals = Some(json!({
                        "source": "audio_probe",
                        "degraded": true,
                        "detail": detail,
                    }));
                    st_rec.last_error = None;
                    st_rec.last_error_at = None;
                    let reached_threshold = !held
                        && st_rec.consecutive_degraded as u32 >= cfg.degraded_threshold;
                    let mut action = "-".to_owned();
                    rotate = reached_threshold && cfg.auto_switch_proxy;
                    if reached_threshold && cfg.restrict_on_degraded {
                        st_rec.restricted = true;
                        if st_rec.restricted_at.is_none() {
                            st_rec.restricted_at = Some(ts.clone());
                        }
                        st_rec.restricted_reason = Some(RESTRICT_REASON_OPENAI_DEGRADED.to_owned());
                        if !was_restricted {
                            newly_restricted = true;
                        }
                        action = "RESTRICTED".to_owned();
                    }
                    ("degraded", detail, action)
                }
                ProbeOutcome::TransientError { error, .. } => {
                    error_count += 1;
                    // Do NOT overwrite `st_rec.status` and do NOT increment `consecutive_degraded`.
                    st_rec.last_probe_result = Some("error".to_owned());
                    st_rec.last_probe_detail = None;
                    st_rec.detection_source = Some("audio_probe".to_owned());
                    st_rec.last_signals = Some(json!({"source": "audio_probe", "degraded": null}));
                    st_rec.last_error = Some(error.clone());
                    st_rec.last_error_at = Some(ts.clone());
                    (
                        "error",
                        error,
                        "TRANSIENT_ERR (streak unchanged)".to_owned(),
                    )
                }
            };

            st_rec.last_probe_at = Some(ts.clone());
            st_rec.last_model = Some(cfg.model.clone());
            st_rec.last_action = Some(action_str.clone());
            st_rec.updated_at = ts.clone();
            if let Some(original) = held_state {
                // A manual hold takes precedence over every automatic outcome.
                // An explicit re-test is still visible as independent evidence.
                st_rec = original;
                st_rec.updated_at = ts.clone();
                action_str = "MANUAL_HOLD".to_owned();
            }
            let mut signals = st_rec.last_signals.take().filter(Value::is_object).unwrap_or_else(|| json!({}));
            signals["audio_check"] = json!({"at": ts, "model": cfg.model, "result": result_label});
            signals["audio_streak"] = json!(if held { 0 } else { st_rec.consecutive_degraded });
            if let Some(review) = review { signals["manual_review"] = review; }
            if st_rec.restricted && !held {
                let origin = if newly_restricted || prior["restriction_origin"] == "audio_probe" {
                    "audio_probe"
                } else {
                    "legacy"
                };
                signals["restriction_origin"] = json!(origin);
            }
            st_rec.last_signals = Some(signals);

            if let Err(e) = self.world.save_probe_state(slot, &st_rec, current.as_ref()).await {
                tracing::warn!(
                    vm_id = %slot.id,
                    error = %e,
                    "[plugin:openai-degraded] failed to persist slot state"
                );
                match result_label {
                    "normal" => normal_count -= 1,
                    "degraded" => degraded_count -= 1,
                    "inconclusive" => { inconclusive_count -= 1; error_count -= 1; }
                    _ => error_count -= 1,
                }
                error_count += 1;
                slot_results.push(json!({
                    "vm_id": slot.id, "vm_name": slot.name, "email": slot.email,
                    "result": "error", "action": "STATE_SAVE_FAILED",
                    "detail": "保存失败，未更改调度或代理",
                }));
                continue;
            }
            // Persist the decision before any proxy mutation. Only a successful
            // proxy write starts a new streak. Do not re-run the side effect on
            // a secondary audit-write failure.
            if rotate {
                let mut proxies = self.world.list_healthy_proxies().await;
                let committed_state = st_rec.clone();
                let mut action;
                if let Some(nxt_id) = pick_next_proxy(
                    slot.proxy_id.as_deref(),
                    &proxies,
                    &st_rec.tried_proxies,
                )
                .map(|p| p.id.clone())
                {
                    let nxt_snap = proxies
                        .iter()
                        .find(|p| p.id == nxt_id)
                        .cloned()
                        .unwrap_or_default();
                    match self
                        .world
                        .switch_proxy(
                            slot,
                            (!cur_px.is_empty()).then_some(cur_px.as_str()),
                            &nxt_snap.id,
                        )
                        .await
                    {
                        Ok(()) => {
                            st_rec.consecutive_degraded = 0;
                            if let Some(sig) = &mut st_rec.last_signals {
                                sig["audio_streak"] = json!(0);
                            }
                            st_rec.tried_proxies.push(nxt_snap.id.clone());
                            if st_rec.tried_proxies.len() > MAX_TRIED_PROXIES {
                                let drop_n = st_rec.tried_proxies.len() - MAX_TRIED_PROXIES;
                                st_rec.tried_proxies.drain(..drop_n);
                            }
                            let to_host = format!("{}:{}", nxt_snap.host, nxt_snap.port);
                            st_rec.switches.push(json!({
                                "at": ts,
                                "from": cur_px,
                                "to": nxt_snap.id,
                                "to_host": to_host,
                                "to_label": nxt_snap.label,
                            }));
                            if st_rec.switches.len() > MAX_SWITCH_HISTORY {
                                let drop_n = st_rec.switches.len() - MAX_SWITCH_HISTORY;
                                st_rec.switches.drain(..drop_n);
                            }
                            let _ = self.world.refresh_openai_quota(&slot.id).await;
                            let tag = nxt_snap
                                .label
                                .as_deref()
                                .filter(|s| !s.is_empty())
                                .map(|l| format!("/{l}"))
                                .unwrap_or_default();
                            let swap_msg =
                                format!("{cur_px} -> {} ({to_host}{tag})", nxt_snap.id);
                            action = format!("SWAPPED ({swap_msg})");
                            switched.push(json!({
                                "vm_id": slot.id,
                                "from": cur_px,
                                "to": nxt_snap.id,
                                "to_host": to_host,
                                "detail": swap_msg,
                            }));
                            if let Some(p) =
                                proxies.iter_mut().find(|p| p.id == nxt_snap.id)
                            {
                                p.running_vms = p.running_vms.saturating_add(1);
                                p.bound_count = p.bound_count.saturating_add(1);
                            }
                        }
                        Err(e) => {
                            action = format!("SWAP_ERR: {}", char_prefix(&e, 120));
                        }
                    }
                } else {
                    action = "NO_ALT_PROXY".to_owned();
                }
                if st_rec.restricted { action.push_str("; RESTRICTED"); }
                st_rec.last_action = Some(action.clone());
                action_str = action;
                if let Err(e) = self.world.save_probe_state(slot, &st_rec, Some(&committed_state)).await {
                    tracing::warn!(vm_id = %slot.id, error = %e, "failed to persist proxy audit");
                    action_str.push_str("; PROXY_AUDIT_SAVE_FAILED");
                }
            }
            slot_results.push(json!({
                "vm_id": slot.id,
                "vm_name": slot.name,
                "email": slot.email,
                "result": result_label,
                "status": st_rec.status,
                "detail": detail_str,
                "consecutive_degraded": st_rec.consecutive_degraded,
                "threshold": cfg.degraded_threshold,
                "action": action_str,
                "last_error": st_rec.last_error,
            }));
        }

        let finished_at = self.now_iso();
        let summary = json!({
            "method": "audio_probe",
            "model": cfg.model,
            "total": targets.len(),
            "normal": normal_count,
            "degraded": degraded_count,
            "inconclusive": inconclusive_count,
            "error": error_count,
            "switched_count": switched.len(),
            "switched": switched,
        });
        let run_rec = PluginRunRecord {
            id: format!("prun_{}", uuid::Uuid::new_v4().simple()),
            plugin_id: PLUGIN_ID.to_owned(),
            trigger_kind: trigger_kind.to_owned(),
            vm_id: single_vm_id.map(str::to_owned),
            started_at,
            finished_at: finished_at.clone(),
            total: targets.len() as i32,
            normal_count,
            degraded_count,
            error_count,
            switched_count: switched.len() as i32,
            summary: summary.clone(),
        };

        // An empty scheduled round (every running slot is normal) only advances `last_run_at`;
        // storing it would let 5-minute rounds push manual runs out of the 168-row history.
        let saved_run = if trigger_kind == "scheduled" && targets.is_empty() {
            run_rec
        } else {
            self.world.insert_run(&run_rec).await.unwrap_or(run_rec)
        };

        // Update plugin's last_run_at for batch runs (scheduled or manual all); single-slot probes
        // leave the hourly schedule timer untouched unless no batch run has occurred yet.
        if single_vm_id.is_none() {
            let _ = self
                .world
                .update_last_run(enabled, &cfg.to_json(), &finished_at, &summary)
                .await;
        }
        self.world.on_state_changed();

        Ok(OpenAiDegradedRunResult {
            run: saved_run,
            results: slot_results,
        })
    }
}

/// Minimal `join_all` helper without extra crate dependencies.
async fn futures_join_all<F, T>(futs: Vec<F>) -> Vec<T>
where
    F: std::future::Future<Output = T>,
{
    struct JoinAll<Fut: std::future::Future> {
        elems: Vec<Option<std::pin::Pin<Box<Fut>>>>,
        out: Vec<Option<Fut::Output>>,
    }
    impl<Fut: std::future::Future> std::future::Future for JoinAll<Fut> {
        type Output = Vec<Fut::Output>;
        fn poll(
            self: std::pin::Pin<&mut Self>,
            cx: &mut std::task::Context<'_>,
        ) -> std::task::Poll<Self::Output> {
            // SAFETY: `elems` holds `Pin<Box<Fut>>`, so moving `JoinAll` never moves the futures.
            let this = unsafe { self.get_unchecked_mut() };
            let mut all_done = true;
            for (slot, res_slot) in this.elems.iter_mut().zip(this.out.iter_mut()) {
                if let Some(fut) = slot.as_mut() {
                    match fut.as_mut().poll(cx) {
                        std::task::Poll::Ready(val) => {
                            *res_slot = Some(val);
                            *slot = None;
                        }
                        std::task::Poll::Pending => {
                            all_done = false;
                        }
                    }
                }
            }
            if all_done {
                let results = this
                    .out
                    .iter_mut()
                    .map(|o| o.take().expect("completed future output"))
                    .collect();
                std::task::Poll::Ready(results)
            } else {
                std::task::Poll::Pending
            }
        }
    }
    let len = futs.len();
    let elems = futs.into_iter().map(|f| Some(Box::pin(f))).collect();
    let mut out = Vec::with_capacity(len);
    out.resize_with(len, || None);
    JoinAll { elems, out }.await
}

/// Compact projection of a [`PluginSlotStateRecord`] for VM list / detail API responses.
pub fn vm_degradation_view(rec: &PluginSlotStateRecord) -> Value {
    json!({
        "status": rec.status,
        "consecutive_degraded": rec.consecutive_degraded,
        "last_probe_at": rec.last_probe_at,
        "last_probe_result": rec.last_probe_result,
        "last_probe_detail": rec.last_probe_detail,
        "last_error": rec.last_error,
        "last_error_at": rec.last_error_at,
        "last_model": rec.last_model,
        "last_action": rec.last_action,
        "detection_source": rec.detection_source,
        "last_signals": quality::public_signals(rec),
        "restricted": rec.restricted,
        "restricted_at": rec.restricted_at,
        "restricted_reason": rec.restricted_reason,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use parking_lot::Mutex;
    use std::collections::VecDeque;

    #[test]
    fn minimal_wav_matches_16khz_mono_16bit_silent_pcm_spec() {
        let wav = build_minimal_wav_bytes();
        assert_eq!(wav.len(), 3244);
        assert_eq!(&wav[0..4], b"RIFF");
        assert_eq!(u32::from_le_bytes(wav[4..8].try_into().unwrap()), 3236);
        assert_eq!(&wav[8..12], b"WAVE");
        assert_eq!(&wav[12..16], b"fmt ");
        assert_eq!(u16::from_le_bytes(wav[20..22].try_into().unwrap()), 1); // PCM
        assert_eq!(u16::from_le_bytes(wav[22..24].try_into().unwrap()), 1); // mono
        assert_eq!(u32::from_le_bytes(wav[24..28].try_into().unwrap()), 16_000); // 16kHz
        assert_eq!(u16::from_le_bytes(wav[34..36].try_into().unwrap()), 16); // 16-bit
        assert_eq!(&wav[36..40], b"data");
        assert_eq!(u32::from_le_bytes(wav[40..44].try_into().unwrap()), 3200);
        assert!(wav[44..].iter().all(|&b| b == 0));

        let url = wav_data_url();
        assert!(url.starts_with("data:audio/wav;base64,UklGR"));
        let blk = audio_probe_content_block();
        assert_eq!(blk["type"], "input_audio");
        assert_eq!(blk["audio_url"], url);
    }

    #[test]
    fn config_defaults_and_validation_match_script() {
        let def = OpenAiDegradedConfig::default();
        assert_eq!(def.interval_sec, 3600);
        assert_eq!(def.model, "gpt-6.3-astra");
        assert_eq!(def.degraded_threshold, 3);
        assert_eq!(def.max_busy_retries, 2);
        assert!(def.auto_switch_proxy);
        assert!(def.passive_detect_enabled);
        assert!(def.scheduled_probe_enabled);
        // Auto-promotion is retired: the keys are no longer emitted.
        assert!(def.to_json().get("auto_promote_enabled").is_none());
        assert!(def.to_json().get("auto_promote_level").is_none());

        let patched = OpenAiDegradedConfig::apply_patch(
            &def,
            &json!({
                "interval_sec": 1800,
                "degraded_threshold": 4,
                "auto_switch_proxy": false,
                "scheduled_probe_enabled": false,
            }),
        )
        .unwrap();
        assert_eq!(patched.interval_sec, 1800);
        assert_eq!(patched.degraded_threshold, 4);
        assert!(!patched.auto_switch_proxy);
        assert!(!patched.scheduled_probe_enabled);

        assert!(OpenAiDegradedConfig::apply_patch(&def, &json!({ "interval_sec": 10 })).is_err());
        assert!(
            OpenAiDegradedConfig::apply_patch(&def, &json!({ "scheduled_probe_enabled": "no" }))
                .is_err()
        );
        assert!(
            OpenAiDegradedConfig::apply_patch(&def, &json!({ "model": "claude-opus" })).is_err()
        );
        assert!(
            OpenAiDegradedConfig::apply_patch(&def, &json!({ "degraded_threshold": 0 })).is_err()
        );
        // Stored configs and older panels may still carry the retired keys: read and patch both
        // tolerate them without effect.
        let legacy =
            json!({ "interval_sec": 900, "auto_promote_enabled": true, "auto_promote_level": 10 });
        let parsed = OpenAiDegradedConfig::from_stored(Some(&legacy));
        assert_eq!(parsed.interval_sec, 900);
        assert!(parsed.to_json().get("auto_promote_level").is_none());
        assert_eq!(
            OpenAiDegradedConfig::apply_patch(&def, &legacy).unwrap(),
            OpenAiDegradedConfig {
                interval_sec: 900,
                ..def.clone()
            }
        );
    }

    #[test]
    fn probe_outcome_classification_covers_normal_degraded_and_transient() {
        assert_eq!(
            classify_probe_outcome(&json!({ "ok": true, "status": 200, "duration_ms": 321 })),
            ProbeOutcome::Normal {
                detail: "200/OK (321ms)".into()
            }
        );
        assert_eq!(
            classify_probe_outcome(&json!({
                "ok": false,
                "status": 400,
                "duration_ms": 110,
                "error": { "type": "upstream_error", "message": "audio unsupported" }
            })),
            ProbeOutcome::Degraded {
                detail: "上游明确拒绝音频输入 (HTTP 400, 110ms)".into()
            }
        );
        assert_eq!(
            classify_probe_outcome(&json!({
                "ok": false,
                "status": 400,
                "duration_ms": 12,
                "error": { "type": "invalid_request_error", "code": "unsupported_audio_source", "message": "unsupported_audio_source" }
            })),
            ProbeOutcome::Inconclusive {
                detail: "探针本地校验拒绝，无法判定模型质量 (HTTP 400, 12ms)".into()
            }
        );
        assert_eq!(
            classify_probe_outcome(&json!({
                "ok": false,
                "status": 200,
                "duration_ms": 210,
                "error": { "type": "upstream_error", "code": "upstream_error", "message": "response.failed" }
            })),
            ProbeOutcome::Inconclusive {
                detail: "探测流失败，未确认音频能力 (HTTP 200, 210ms)".into()
            }
        );
        assert_eq!(
            classify_probe_outcome(&json!({
                "ok": false,
                "status": 200,
                "duration_ms": 3002,
                "error": { "type": "server_error", "code": "native_turn_failed", "message": "native_turn_failed" }
            })),
            ProbeOutcome::TransientError {
                error: "SSE native_turn_failed (3002ms)".into(),
                retryable: false,
                is_busy: false,
            }
        );
        assert_eq!(
            classify_probe_outcome(&json!({
                "ok": false,
                "status": 200,
                "duration_ms": 150,
                "error": { "type": "server_error", "code": "app_server_disconnected", "message": "disconnected" }
            })),
            ProbeOutcome::TransientError {
                error: "SSE app_server_disconnected (150ms)".into(),
                retryable: false,
                is_busy: false,
            }
        );
        assert_eq!(
            classify_probe_outcome(&json!({
                "ok": false,
                "status": 200,
                "duration_ms": 280,
                "error": { "type": "invalid_request_error", "code": "upstream_audio_rejected", "message": "audio rejected" }
            })),
            ProbeOutcome::Degraded {
                detail: "上游明确拒绝音频输入 (HTTP 200, 280ms)".into()
            }
        );
        assert_eq!(
            classify_probe_outcome(&json!({
                "ok": false,
                "status": 200,
                "duration_ms": 220,
                "error": { "type": "terminal_error", "code": "no_terminal_event", "message": "ended" }
            })),
            ProbeOutcome::TransientError {
                error: "incomplete SSE (220ms)".into(),
                retryable: false,
                is_busy: false,
            }
        );
        assert_eq!(
            classify_probe_outcome(&json!({
                "ok": false,
                "status": 503,
                "duration_ms": 40,
                "error": { "code": "node_busy", "message": "pinned node vm-03 is busy" }
            })),
            ProbeOutcome::TransientError {
                error: "BUSY(503)".into(),
                retryable: true,
                is_busy: true,
            }
        );
        assert_eq!(
            classify_probe_outcome(&json!({
                "ok": false,
                "status": 0,
                "duration_ms": 45_000,
                "error": { "code": "aborted", "message": "loopback /v1/responses timed out" }
            })),
            ProbeOutcome::TransientError {
                error: "loopback /v1/responses timed out".into(),
                retryable: true,
                is_busy: false,
            }
        );
    }

    #[test]
    fn pick_next_proxy_prefers_untried_then_least_recently_tried_and_least_loaded() {
        let proxies = vec![
            ProxyCandidate {
                id: "px-1".into(),
                host: "1.1.1.1".into(),
                port: 1080,
                running_vms: 0,
                bound_count: 1,
                bind_limit: 5,
                ..Default::default()
            },
            ProxyCandidate {
                id: "px-2".into(),
                host: "2.2.2.2".into(),
                port: 1080,
                running_vms: 2,
                bound_count: 2,
                bind_limit: 5,
                ..Default::default()
            },
            ProxyCandidate {
                id: "px-3".into(),
                host: "3.3.3.3".into(),
                port: 1080,
                running_vms: 1,
                bound_count: 1,
                bind_limit: 5,
                ..Default::default()
            },
            ProxyCandidate {
                id: "px-full".into(),
                host: "0.0.0.1".into(),
                port: 1080,
                running_vms: 0,
                bound_count: 5,
                bind_limit: 5,
                ..Default::default()
            },
        ];
        // px-1 is current, px-full is at bind_limit, px-3 has fewer running_vms than px-2.
        let picked = pick_next_proxy(Some("px-1"), &proxies, &["px-1".into()]).unwrap();
        assert_eq!(picked.id, "px-3");

        // Once px-3 is tried, untried px-2 wins even though px-2 has more running_vms.
        let picked2 =
            pick_next_proxy(Some("px-1"), &proxies, &["px-1".into(), "px-3".into()]).unwrap();
        assert_eq!(picked2.id, "px-2");

        // When all are tried, oldest-tried (px-3 at index 1 vs px-2 at index 2) wins.
        let picked3 = pick_next_proxy(
            Some("px-1"),
            &proxies,
            &["px-1".into(), "px-3".into(), "px-2".into()],
        )
        .unwrap();
        assert_eq!(picked3.id, "px-3");
    }

    #[derive(Default)]
    struct FakeWorldState {
        slots: Vec<OpenAiSlotInfo>,
        proxies: Vec<ProxyCandidate>,
        plugin: Option<PluginRecord>,
        slot_states: HashMap<String, PluginSlotStateRecord>,
        runs: Vec<PluginRunRecord>,
        probe_replies: HashMap<String, VecDeque<Value>>,
        pause_probe: Option<Arc<tokio::sync::Barrier>>,
        fail_slot_save: bool,
        seen_sessions: Vec<(String, String)>,
        level_calls: Vec<(String, Option<u8>)>,
        switch_calls: Vec<(String, Option<String>, String)>,
        /// Proxies that refuse every switch.
        refusing_proxies: Vec<String>,
        quota_refresh_calls: Vec<String>,
        restrict_calls: Vec<(String, bool, Option<String>)>,
        changes: usize,
    }

    struct FakeWorld {
        decisions: SlotDecisions,
        st: Mutex<FakeWorldState>,
    }

    impl FakeWorld {
        fn new(st: FakeWorldState) -> Arc<Self> {
            Arc::new(Self { decisions: SlotDecisions::default(), st: Mutex::new(st) })
        }
    }

    impl OpenAiDegradedWorld for FakeWorld {
        fn decisions(&self) -> &SlotDecisions { &self.decisions }
        fn binding_matches(&self, slot: &OpenAiSlotInfo) -> bool {
            self.st
                .lock()
                .slots
                .iter()
                .any(|s| s.id == slot.id && s.binding == slot.binding)
        }

        fn save_probe_state<'a>(
            &'a self,
            slot: &'a OpenAiSlotInfo,
            rec: &'a PluginSlotStateRecord,
            expected: Option<&'a PluginSlotStateRecord>,
        ) -> BoxFut<'a, Result<(), String>> {
            assert!(self.binding_matches(slot));
            assert_eq!(self.st.lock().slot_states.get(&slot.id), expected);
            Box::pin(async move {
                self.save_slot_state(rec).await?;
                if rec.restricted != expected.is_some_and(|r| r.restricted) {
                    self.set_degraded_restricted(
                        &slot.id,
                        rec.restricted,
                        rec.restricted_reason.as_deref(),
                    )
                    .await?;
                }
                Ok(())
            })
        }

        fn list_openai_slots(&self) -> BoxFut<'_, Vec<OpenAiSlotInfo>> {
            let v = self.st.lock().slots.clone();
            Box::pin(async move { v })
        }

        fn list_healthy_proxies(&self) -> BoxFut<'_, Vec<ProxyCandidate>> {
            let v = self.st.lock().proxies.clone();
            Box::pin(async move { v })
        }

        fn probe_slot_audio<'a>(
            &'a self,
            vm_id: &'a str,
            _model: &'a str,
            session_id: &'a str,
            _timeout_ms: u64,
        ) -> BoxFut<'a, Value> {
            let mut st = self.st.lock();
            st.seen_sessions
                .push((vm_id.to_owned(), session_id.to_owned()));
            let reply = st
                .probe_replies
                .get_mut(vm_id)
                .and_then(VecDeque::pop_front)
                .unwrap_or_else(|| json!({ "ok": true, "status": 200, "duration_ms": 50 }));
            let paused = st.pause_probe.take();
            Box::pin(async move {
                if let Some(barrier) = paused {
                    barrier.wait().await;
                    barrier.wait().await;
                }
                reply
            })
        }

        fn set_schedule_level<'a>(
            &'a self,
            vm_id: &'a str,
            level: Option<u8>,
        ) -> BoxFut<'a, Result<(), String>> {
            let mut st = self.st.lock();
            st.level_calls.push((vm_id.to_owned(), level));
            if let Some(s) = st.slots.iter_mut().find(|s| s.id == vm_id) {
                s.schedule_level = level;
            }
            Box::pin(async { Ok(()) })
        }

        fn switch_proxy<'a>(
            &'a self,
            slot: &'a OpenAiSlotInfo,
            old_proxy_id: Option<&'a str>,
            new_proxy_id: &'a str,
        ) -> BoxFut<'a, Result<(), String>> {
            let mut st = self.st.lock();
            let vm_id = slot.id.as_str();
            st.switch_calls.push((
                vm_id.to_owned(),
                old_proxy_id.map(str::to_owned),
                new_proxy_id.to_owned(),
            ));
            if st.refusing_proxies.iter().any(|id| id == new_proxy_id) {
                return Box::pin(async { Err("bind_limit".to_owned()) });
            }
            if let Some(s) = st.slots.iter_mut().find(|s| s.id == vm_id) {
                s.proxy_id = Some(new_proxy_id.to_owned());
            }
            if let Some(p) = st.proxies.iter_mut().find(|p| p.id == new_proxy_id) {
                p.running_vms += 1;
                p.bound_count += 1;
            }
            Box::pin(async { Ok(()) })
        }

        fn refresh_openai_quota<'a>(&'a self, vm_id: &'a str) -> BoxFut<'a, Result<(), String>> {
            self.st.lock().quota_refresh_calls.push(vm_id.to_owned());
            Box::pin(async { Ok(()) })
        }

        fn set_degraded_restricted<'a>(
            &'a self,
            vm_id: &'a str,
            restricted: bool,
            reason: Option<&'a str>,
        ) -> BoxFut<'a, Result<(), String>> {
            self.st.lock().restrict_calls.push((
                vm_id.to_owned(),
                restricted,
                reason.map(str::to_owned),
            ));
            Box::pin(async { Ok(()) })
        }

        fn load_plugin(&self) -> BoxFut<'_, Result<Option<PluginRecord>, String>> {
            let r = self.st.lock().plugin.clone();
            Box::pin(async move { Ok(r) })
        }

        fn save_plugin<'a>(&'a self, rec: &'a PluginRecord) -> BoxFut<'a, Result<(), String>> {
            self.st.lock().plugin = Some(rec.clone());
            Box::pin(async { Ok(()) })
        }

        fn update_last_run<'a>(
            &'a self,
            default_enabled: bool,
            default_config: &'a Value,
            last_run_at: &'a str,
            summary: &'a Value,
        ) -> BoxFut<'a, Result<(), String>> {
            let mut st = self.st.lock();
            let entry = st.plugin.get_or_insert_with(|| PluginRecord {
                id: PLUGIN_ID.to_owned(),
                enabled: default_enabled,
                config: default_config.clone(),
                ..Default::default()
            });
            entry.last_run_at = Some(last_run_at.to_owned());
            entry.last_run_summary = Some(summary.clone());
            Box::pin(async { Ok(()) })
        }

        fn load_slot_states(
            &self,
        ) -> BoxFut<'_, Result<HashMap<String, PluginSlotStateRecord>, String>> {
            let m = self.st.lock().slot_states.clone();
            Box::pin(async move { Ok(m) })
        }

        fn save_slot_state<'a>(
            &'a self,
            rec: &'a PluginSlotStateRecord,
        ) -> BoxFut<'a, Result<(), String>> {
            let mut st = self.st.lock();
            if st.fail_slot_save {
                return Box::pin(async { Err("synthetic save failure".to_owned()) });
            }
            st.slot_states.insert(rec.vm_id.clone(), rec.clone());
            Box::pin(async { Ok(()) })
        }

        fn insert_run<'a>(
            &'a self,
            rec: &'a PluginRunRecord,
        ) -> BoxFut<'a, Result<PluginRunRecord, String>> {
            let r = rec.clone();
            self.st.lock().runs.insert(0, r.clone());
            Box::pin(async move { Ok(r) })
        }

        fn list_runs(&self, limit: i64) -> BoxFut<'_, Result<Vec<PluginRunRecord>, String>> {
            let v: Vec<_> = self
                .st
                .lock()
                .runs
                .iter()
                .take(limit.max(1) as usize)
                .cloned()
                .collect();
            Box::pin(async move { Ok(v) })
        }

        fn on_state_changed(&self) {
            self.st.lock().changes += 1;
        }
    }

    #[tokio::test]
    async fn native_audio_cannot_change_routing_or_infer_quality_from_bad_requests() {
        let mut replies = HashMap::new();
        replies.insert(
            "vm-03".to_owned(),
            VecDeque::from(vec![
                // Run 1: normal -> schedule_level untouched
                json!({ "ok": true, "status": 200, "duration_ms": 100 }),
                // Run 2: 3 consecutive 503 node_busy (exhausts 2 retries) -> transient error, status stays normal!
                json!({ "ok": false, "status": 503, "duration_ms": 10, "error": { "code": "node_busy", "message": "busy" } }),
                json!({ "ok": false, "status": 503, "duration_ms": 10, "error": { "code": "node_busy", "message": "busy" } }),
                json!({ "ok": false, "status": 503, "duration_ms": 10, "error": { "code": "node_busy", "message": "busy" } }),
                // Local validation rejections must stay inconclusive and never touch routing/restrictions/levels.
                json!({ "ok": false, "status": 400, "duration_ms": 90, "error": { "code": "unsupported_audio_source", "message": "unsupported_audio_source" } }),
                json!({ "ok": false, "status": 400, "duration_ms": 80, "error": { "code": "native_input_audio_unsupported", "message": "native_input_audio_unsupported" } }),
                json!({ "ok": false, "status": 400, "duration_ms": 95, "error": { "code": "unsupported_native_content", "message": "unsupported_native_content" } }),
            ]),
        );

        let world = FakeWorld::new(FakeWorldState {
            slots: vec![OpenAiSlotInfo {
                id: "vm-03".into(),
                name: "codex-03".into(),
                email: Some("c3@example.com".into()),
                status: "running".into(),
                schedulable: true,
                proxy_id: Some("px-old".into()),
                proxy_host: Some("10.0.0.1".into()),
                proxy_port: Some(1080),
                schedule_level: Some(5),
                ..Default::default()
            }],
            proxies: vec![
                ProxyCandidate {
                    id: "px-old".into(),
                    host: "10.0.0.1".into(),
                    port: 1080,
                    running_vms: 1,
                    bound_count: 1,
                    bind_limit: 5,
                    ..Default::default()
                },
                ProxyCandidate {
                    id: "px-new".into(),
                    host: "10.0.0.2".into(),
                    port: 1080,
                    label: Some("us-east".into()),
                    running_vms: 0,
                    bound_count: 0,
                    bind_limit: 5,
                    ..Default::default()
                },
            ],
            probe_replies: replies,
            ..Default::default()
        });

        let clock_ms = Arc::new(std::sync::atomic::AtomicI64::new(1_700_000_000_000));
        let c = Arc::clone(&clock_ms);
        let mon = OpenAiDegradedMonitor::with_delays(
            world.clone(),
            Arc::new(move || c.load(Ordering::SeqCst)),
            RetryDelays {
                busy: Duration::ZERO,
                transport: Duration::ZERO,
            },
        );

        // Run 1: Normal -> status=normal, streak=0, manual schedule_level 5 untouched
        let r1 = mon.run_now(None).await.unwrap();
        assert_eq!(r1.run.normal_count, 1);
        {
            let st = world.st.lock();
            let s = st.slot_states.get("vm-03").unwrap();
            assert_eq!(s.status, "normal");
            assert_eq!(s.consecutive_degraded, 0);
            assert_eq!(s.last_action.as_deref(), Some("-"));
            assert!(
                st.level_calls.is_empty(),
                "normal probe must not write schedule_level"
            );
            assert_eq!(st.slots[0].schedule_level, Some(5));
            assert!(st.seen_sessions[0].1.starts_with("audio-probe-vm-03-"));
        }

        // Run 2: Transient 503 busy (retries 2x -> 3 total attempts) -> status STAYS normal, error stored separately
        let r2 = mon.run_now(None).await.unwrap();
        assert_eq!(r2.run.error_count, 1);
        {
            let st = world.st.lock();
            let s = st.slot_states.get("vm-03").unwrap();
            assert_eq!(
                s.status, "normal",
                "transient error must not overwrite normal status"
            );
            assert_eq!(s.consecutive_degraded, 0);
            assert_eq!(s.last_probe_result.as_deref(), Some("error"));
            assert_eq!(s.last_error.as_deref(), Some("BUSY(503)"));
            assert_eq!(st.seen_sessions.len(), 4); // 1 from run1 + 3 attempts in run2
            // Every retry used a fresh unique session id
            let unique_sids: std::collections::HashSet<_> = st
                .seen_sessions
                .iter()
                .map(|(_, sid)| sid.as_str())
                .collect();
            assert_eq!(unique_sids.len(), 4);
        }

        for _ in 0..3 {
            let r = mon.run_now(None).await.unwrap();
            assert_eq!(r.run.error_count, 1);
            assert_eq!(r.run.degraded_count, 0);
            assert_eq!(r.run.switched_count, 0);
            let st = world.st.lock();
            let s = &st.slot_states["vm-03"];
            assert_eq!(s.last_probe_result.as_deref(), Some("inconclusive"));
            assert_eq!(s.status, "normal");
            assert_eq!(s.consecutive_degraded, 0);
            assert!(!s.restricted);
            assert!(st.switch_calls.is_empty());
            assert!(st.quota_refresh_calls.is_empty());
            assert!(st.level_calls.is_empty());
            assert_eq!(st.slots[0].schedule_level, Some(5));
        }
    }

    #[tokio::test]
    async fn scheduled_run_respects_enabled_and_interval_sec() {
        let world = FakeWorld::new(FakeWorldState {
            slots: vec![OpenAiSlotInfo {
                id: "vm-04".into(),
                name: "codex-04".into(),
                status: "running".into(),
                schedulable: true,
                ..Default::default()
            }],
            ..Default::default()
        });
        let clock_ms = Arc::new(std::sync::atomic::AtomicI64::new(1_700_000_000_000));
        let c = Arc::clone(&clock_ms);
        let mon = OpenAiDegradedMonitor::with_delays(
            world.clone(),
            Arc::new(move || c.load(Ordering::SeqCst)),
            RetryDelays {
                busy: Duration::ZERO,
                transport: Duration::ZERO,
            },
        );

        // Disabled by default -> skipped.
        assert!(mon.maybe_run_scheduled().await.is_none());

        // Enable with 3600s interval -> first scheduled tick runs immediately.
        let _ = mon
            .update(&json!({ "enabled": true, "config": { "interval_sec": 3600 } }))
            .await
            .unwrap();
        assert!(mon.maybe_run_scheduled().await.is_some());

        // 1800s later -> not due yet.
        clock_ms.fetch_add(1_800_000, Ordering::SeqCst);
        assert!(mon.maybe_run_scheduled().await.is_none());

        // 3600s later -> runs again.
        clock_ms.fetch_add(1_800_000, Ordering::SeqCst);
        assert!(mon.maybe_run_scheduled().await.is_some());
    }

    #[tokio::test]
    async fn passive_three_consecutive_degraded_restricts_until_manual_recovery() {
        let world = FakeWorld::new(FakeWorldState {
            slots: vec![OpenAiSlotInfo {
                id: "vm-pass".into(),
                name: "codex-pass".into(),
                status: "running".into(),
                schedulable: true,
                ..Default::default()
            }],
            ..Default::default()
        });
        let clock_ms = Arc::new(std::sync::atomic::AtomicI64::new(1_770_000_000_000));
        let c = Arc::clone(&clock_ms);
        let mon = OpenAiDegradedMonitor::with_delays(
            world.clone(),
            Arc::new(move || c.load(Ordering::SeqCst)),
            RetryDelays {
                busy: Duration::ZERO,
                transport: Duration::ZERO,
            },
        );

        let mut mon = mon;
        mon.native_only = false;
        let mk_obs = |degraded: bool| PassiveDegradationInput {
            vm_id: "vm-pass".into(),
            degraded,
            model: "gpt-6.3-astra".into(),
            detail: if degraded {
                "top_p=0.98 + safety-buffering absent".into()
            } else {
                "safety-buffering=true + top_p=1.0".into()
            },
            signals: json!({
                "degraded": degraded,
                "safety_buffering_enabled": if degraded { Value::Null } else { Value::Bool(true) },
                "observed_top_p": if degraded { 0.98 } else { 1.0 },
            }),
        };

        // Passive detection works out of the box even while scheduled audio probe `enabled = false`.
        // Degraded #1 and #2 stay unrestricted.
        let s1 = mon
            .record_passive_observation(mk_obs(true))
            .await
            .unwrap()
            .unwrap();
        assert_eq!(s1.consecutive_degraded, 1);
        assert!(!s1.restricted);
        assert_eq!(s1.detection_source.as_deref(), Some("passive"));

        let s2 = mon
            .record_passive_observation(mk_obs(true))
            .await
            .unwrap()
            .unwrap();
        assert_eq!(s2.consecutive_degraded, 2);
        assert!(!s2.restricted);
        assert!(world.st.lock().restrict_calls.is_empty());

        // Normal observation before threshold resets streak to 0.
        let s_ok = mon
            .record_passive_observation(mk_obs(false))
            .await
            .unwrap()
            .unwrap();
        assert_eq!(s_ok.status, "normal");
        assert_eq!(s_ok.consecutive_degraded, 0);
        assert!(!s_ok.restricted);

        // 3 consecutive degraded observations -> transitions to restricted and notifies scheduler.
        for _ in 0..3 {
            let _ = mon.record_passive_observation(mk_obs(true)).await.unwrap();
        }
        {
            let st = world.st.lock();
            let rec = st.slot_states.get("vm-pass").unwrap();
            assert_eq!(rec.status, "degraded");
            assert_eq!(rec.consecutive_degraded, 3);
            assert!(rec.restricted);
            assert_eq!(rec.restricted_reason.as_deref(), Some("openai_degraded"));
            assert_eq!(
                st.restrict_calls,
                vec![("vm-pass".into(), true, Some("openai_degraded".into()))]
            );
        }

        // Subsequent normal observation (e.g. from test traffic) resets streak but preserves manual-recovery restriction!
        let s_after = mon
            .record_passive_observation(mk_obs(false))
            .await
            .unwrap()
            .unwrap();
        assert_eq!(s_after.status, "normal");
        assert_eq!(s_after.consecutive_degraded, 0);
        assert!(
            s_after.restricted,
            "active openai_degraded restriction must wait for manual recovery"
        );

        // Manual recovery clears restriction and restores scheduling.
        let recov = mon.recover_slot("vm-pass").await.unwrap();
        assert_eq!(recov["recovered"], true);
        assert_eq!(recov["was_restricted"], true);
        {
            let st = world.st.lock();
            let rec = st.slot_states.get("vm-pass").unwrap();
            assert!(!rec.restricted);
            assert_eq!(rec.restricted_reason, None);
            assert_eq!(rec.consecutive_degraded, 0);
            assert_eq!(rec.detection_source.as_deref(), Some("manual_recover"));
            assert_eq!(
                st.restrict_calls.last(),
                Some(&("vm-pass".into(), false, None))
            );
        }

        // Disabling `passive_detect_enabled` turns off passive recording.
        let _ = mon
            .update(&json!({ "config": { "passive_detect_enabled": false } }))
            .await
            .unwrap();
        assert!(
            mon.record_passive_observation(mk_obs(true))
                .await
                .unwrap()
                .is_none()
        );
    }

    #[tokio::test]
    async fn manual_hold_reaches_the_scheduler_and_only_an_administrator_lifts_it() {
        let world = FakeWorld::new(FakeWorldState {
            slots: vec![slot("vm-h", "running")],
            plugin: Some(enabled_plugin()),
            ..Default::default()
        });
        let clock = Arc::new(std::sync::atomic::AtomicI64::new(1_770_000_000_000));
        let mon = zero_delay_monitor(world.clone(), &clock);
        let hold = Some(MANUAL_RESTRICTION.to_owned());

        mon.apply_manual_review("vm-h", true).await.unwrap();
        assert_eq!(
            world.st.lock().restrict_calls,
            vec![("vm-h".into(), true, hold.clone())]
        );

        for degraded in [true, true, true, false] {
            mon.record_passive_observation(PassiveDegradationInput {
                vm_id: "vm-h".into(),
                degraded,
                model: "gpt-6.3-astra".into(),
                detail: "passive".into(),
                signals: json!({}),
            })
            .await
            .unwrap();
        }
        assert_eq!(world.st.lock().slot_states["vm-h"].restricted_reason, hold);

        let noted = mon
            .note_suspected_recovery("vm-h", "gpt-6.3-astra", "match", &json!({}), "t")
            .await
            .unwrap();
        assert!(noted);
        {
            let st = world.st.lock();
            let rec = &st.slot_states["vm-h"];
            assert!(rec.restricted);
            assert_eq!(
                crate::dubias_fingerprint::is_manual_suspected(Some(rec)),
                (true, Some("t".to_owned()))
            );
        }

        mon.apply_manual_review("vm-h", false).await.unwrap();
        let st = world.st.lock();
        assert!(!st.slot_states["vm-h"].restricted);
        assert_eq!(
            st.restrict_calls.last(),
            Some(&("vm-h".into(), false, None))
        );
    }

    fn enabled_plugin() -> PluginRecord {
        PluginRecord {
            id: PLUGIN_ID.into(),
            enabled: true,
            config: json!({}),
            ..Default::default()
        }
    }

    fn state(vm_id: &str, status: &str, restricted: bool, streak: i32) -> PluginSlotStateRecord {
        PluginSlotStateRecord {
            plugin_id: PLUGIN_ID.into(),
            vm_id: vm_id.into(),
            status: status.into(),
            consecutive_degraded: streak,
            last_signals: Some(json!({"audio_streak": streak})),
            last_model: Some(DEFAULT_MODEL.to_owned()),
            restricted,
            restricted_reason: restricted.then(|| RESTRICT_REASON_OPENAI_DEGRADED.to_owned()),
            ..Default::default()
        }
    }

    fn slot(id: &str, status: &str) -> OpenAiSlotInfo {
        OpenAiSlotInfo {
            id: id.into(),
            name: id.into(),
            status: status.into(),
            schedulable: true,
            ..Default::default()
        }
    }

    fn zero_delay_monitor(
        world: Arc<FakeWorld>,
        clock_ms: &Arc<std::sync::atomic::AtomicI64>,
    ) -> OpenAiDegradedMonitor {
        let c = Arc::clone(clock_ms);
        OpenAiDegradedMonitor::with_delays(
            world,
            Arc::new(move || c.load(Ordering::SeqCst)),
            RetryDelays {
                busy: Duration::ZERO,
                transport: Duration::ZERO,
            },
        )
    }

    fn probed_ids(world: &FakeWorld) -> Vec<String> {
        let mut ids: Vec<String> = world
            .st
            .lock()
            .seen_sessions
            .iter()
            .map(|(vid, _)| vid.clone())
            .collect();
        ids.sort();
        ids.dedup();
        ids
    }

    /// Scheduled rounds probe only degraded / restricted / never-probed running slots; manual
    /// "run all" and single-slot runs keep probing normal slots.
    #[tokio::test]
    async fn scheduled_round_targets_only_degraded_restricted_and_unprobed_slots() {
        let mut states = HashMap::new();
        for rec in [
            state("vm-normal", "normal", false, 0),
            state("vm-degraded", "degraded", false, 1),
            // Passive normal resets status but keeps the restriction: still due for a re-check.
            state("vm-restricted-normal", "normal", true, 0),
            state("vm-restricted-degraded", "degraded", true, 3),
            state("vm-unknown", "unknown", false, 0),
            state("vm-stopped-degraded", "degraded", false, 2),
        ] {
            states.insert(rec.vm_id.clone(), rec);
        }
        let world = FakeWorld::new(FakeWorldState {
            slots: vec![
                slot("vm-normal", "running"),
                slot("vm-degraded", "running"),
                slot("vm-restricted-normal", "running"),
                slot("vm-restricted-degraded", "running"),
                slot("vm-unknown", "running"),
                slot("vm-no-row", "running"),
                slot("vm-stopped-degraded", "stopped"),
            ],
            slot_states: states,
            // Every probe fails transiently so slot states (and eligibility) stay put between runs.
            probe_replies: HashMap::new(),
            ..Default::default()
        });
        {
            let mut st = world.st.lock();
            let ids: Vec<String> = st.slots.iter().map(|s| s.id.clone()).collect();
            for id in ids {
                st.probe_replies.insert(
                    id,
                    VecDeque::from(vec![
                        json!({ "ok": false, "status": 0, "error": { "code": "preflight", "message": "x" } });
                        8
                    ]),
                );
            }
        }
        let clock_ms = Arc::new(std::sync::atomic::AtomicI64::new(1_700_000_000_000));
        let mon = zero_delay_monitor(world.clone(), &clock_ms);
        let _ = mon
            .update(&json!({ "enabled": true, "config": { "interval_sec": 300 } }))
            .await
            .unwrap();

        // Detail exposes the same target set the scheduled round will probe.
        let detail = mon.detail(10).await.unwrap();
        assert_eq!(detail["scheduled_target_count"], 5);
        let eligible: HashMap<String, bool> = detail["slots"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| {
                (
                    v["vm_id"].as_str().unwrap().to_owned(),
                    v["scheduled_eligible"].as_bool().unwrap(),
                )
            })
            .collect();
        assert!(!eligible["vm-normal"]);
        assert!(!eligible["vm-stopped-degraded"]);
        assert!(eligible["vm-restricted-normal"]);
        assert!(eligible["vm-no-row"]);

        let expected_scheduled = vec![
            "vm-degraded".to_owned(),
            "vm-no-row".to_owned(),
            "vm-restricted-degraded".to_owned(),
            "vm-restricted-normal".to_owned(),
            "vm-unknown".to_owned(),
        ];
        let res = mon
            .maybe_run_scheduled()
            .await
            .expect("due scheduled round");
        assert_eq!(res.run.trigger_kind, "scheduled");
        assert_eq!(res.run.total, 5);
        assert_eq!(probed_ids(&world), expected_scheduled);

        // Manual "run all" still probes every running slot, normal included.
        world.st.lock().seen_sessions.clear();
        let manual = mon.run_now(None).await.unwrap();
        assert_eq!(manual.run.total, 6);
        assert!(probed_ids(&world).contains(&"vm-normal".to_owned()));
        assert!(!probed_ids(&world).contains(&"vm-stopped-degraded".to_owned()));

        // Single-slot manual test probes a normal slot.
        world.st.lock().seen_sessions.clear();
        let single = mon.run_now(Some("vm-normal")).await.unwrap();
        assert_eq!(single.run.total, 1);
        assert_eq!(probed_ids(&world), vec!["vm-normal".to_owned()]);
    }

    fn native_fixture(row: PluginSlotStateRecord, replies: Vec<Value>) -> (Arc<FakeWorld>, OpenAiDegradedMonitor) {
        let world = FakeWorld::new(FakeWorldState {
            slots: vec![slot("vm-a", "running")],
            slot_states: HashMap::from([("vm-a".to_owned(), row)]),
            probe_replies: HashMap::from([("vm-a".into(), VecDeque::from(replies))]),
            proxies: vec![ProxyCandidate { id: "spare".to_owned(), bind_limit: 5, ..Default::default() }],
            ..Default::default()
        });
        let clock = Arc::new(std::sync::atomic::AtomicI64::new(1_700_000_000_000));
        let mut mon = zero_delay_monitor(world.clone(), &clock);
        mon.native_only = true;
        (world, mon)
    }

    fn audio_rejection() -> Value {
        json!({"ok":false, "status":400, "error":{"code":"upstream_audio_rejected"}})
    }

    #[tokio::test]
    async fn native_sampling_and_legacy_streaks_cannot_change_audio_decisions() {
        for source in ["passive", "audio_probe"] {
            let mut legacy = state("vm-a", "degraded", false, 2);
            legacy.detection_source = Some(source.into());
            legacy.last_probe_detail = Some("200/SSE_FAIL".into());
            legacy.last_signals = Some(json!({"transport":"app-server", "observed_top_p":0.98}));
            let (world, mon) = native_fixture(legacy, vec![
                audio_rejection(),
                json!({"ok":false, "status":200, "error":{"code":"rate_limit_exceeded"}}),
                json!({"ok":false, "status":429}),
                json!({"ok":false, "status":200, "error":{"code":"upstream_stream_error"}}),
                audio_rejection(), audio_rejection(),
            ]);
            mon.update(&json!({"config":{"auto_switch_proxy":false}})).await.unwrap();
            for (idx, expected) in [1, 1, 1, 1, 2, 3].into_iter().enumerate() {
                mon.run_now(Some("vm-a")).await.unwrap();
                let before = world.st.lock().slot_states["vm-a"].clone();
                for i in 0..40 {
                    let event = PassiveDegradationInput {
                        vm_id: "vm-a".into(), model: DEFAULT_MODEL.into(), degraded: i != 39,
                        detail: "sampling".into(),
                        signals: json!({"transport":"app-server","observed_top_p": if i == 39 {1.0} else {0.98}}),
                    };
                    assert!(mon.record_passive_observation(event).await.unwrap().is_none());
                }
                let st = world.st.lock();
                assert_eq!(st.seen_sessions.len(), idx + 1, "rate limits must not cause probe retries");
                assert_eq!(st.slot_states["vm-a"], before);
                assert_eq!(before.consecutive_degraded, expected);
                assert_eq!(before.restricted, expected == 3);
                assert_eq!(st.restrict_calls.len(), usize::from(expected == 3));
                assert!(st.switch_calls.is_empty());
                assert!(st.level_calls.is_empty());
            }
        }
    }

    #[tokio::test]
    async fn manual_pelican_hold_survives_audio_pass_and_explicit_rejections() {
        let (world, mon) = native_fixture(state("vm-a", "normal", false, 0), vec![
            json!({"ok":true, "status":200}), audio_rejection(), audio_rejection(), audio_rejection(), audio_rejection(),
        ]);
        sync_pelican_review(world.as_ref(), "vm-a", true, &mon.now_iso()).await.unwrap();
        for _ in 0..4 {
            let run = mon.run_now(Some("vm-a")).await.unwrap();
            assert_eq!(run.results[0]["action"], "MANUAL_HOLD");
            let st = world.st.lock();
            let row = &st.slot_states["vm-a"];
            assert!(manual_hold(row));
            assert!(!scheduled_eligible("running", Some(row)));
            assert_eq!(row.consecutive_degraded, 0);
            assert_eq!(row.detection_source.as_deref(), Some("manual_pelican"));
            assert_eq!(st.restrict_calls.len(), 1);
            assert!(st.switch_calls.is_empty());
        }
        sync_pelican_review(world.as_ref(), "vm-a", false, &mon.now_iso()).await.unwrap();
        mon.run_now(Some("vm-a")).await.unwrap();
        let st = world.st.lock();
        let row = &st.slot_states["vm-a"];
        assert_eq!(row.consecutive_degraded, 1);
        assert!(!row.restricted);
        assert_eq!(row.last_signals.as_ref().unwrap()["manual_review"]["status"], "normal");
        assert_eq!(st.restrict_calls.len(), 2);
    }

    #[tokio::test]
    async fn stale_audio_never_overwrites_a_newer_manual_review() {
        for pelican in [false, true] {
            let (world, mon) = native_fixture(state("vm-a", "degraded", true, 3), vec![audio_rejection()]);
            mon.update(&json!({"config":{"degraded_threshold":1}})).await.unwrap();
            let paused = Arc::new(tokio::sync::Barrier::new(2));
            world.st.lock().pause_probe = Some(Arc::clone(&paused));
            let review = async {
                paused.wait().await;
                if pelican {
                    sync_pelican_review(world.as_ref(), "vm-a", false, &mon.now_iso()).await.unwrap();
                } else {
                    mon.recover_slot("vm-a").await.unwrap();
                }
                paused.wait().await;
            };
            let (probe, _) = tokio::join!(mon.run_now(Some("vm-a")), review);
            assert_eq!(probe.unwrap().results[0]["action"], "STALE_PROBE_SKIPPED");
            let st = world.st.lock();
            let rec = &st.slot_states["vm-a"];
            assert!(!rec.restricted);
            assert_eq!(rec.consecutive_degraded, 0);
            assert_eq!(st.restrict_calls, vec![("vm-a".into(), false, None)]);
            assert!(st.switch_calls.is_empty());
        }
    }

    #[tokio::test]
    async fn account_or_credential_change_during_audio_discards_the_result() {
        let (world, mon) = native_fixture(state("vm-a", "degraded", true, 3), vec![json!({"ok": true, "status": 200})]);
        let paused = Arc::new(tokio::sync::Barrier::new(2));
        world.st.lock().pause_probe = Some(Arc::clone(&paused));
        let rebind = async {
            paused.wait().await;
            world.st.lock().slots[0].binding = Some(("next-account".into(), Some(2)));
            paused.wait().await;
        };
        let (probe, _) = tokio::join!(mon.run_now(Some("vm-a")), rebind);
        assert_eq!(probe.unwrap().results[0]["action"], "STALE_PROBE_SKIPPED");
        let st = world.st.lock();
        assert!(st.slot_states["vm-a"].restricted);
        assert!(st.restrict_calls.is_empty() && st.switch_calls.is_empty());
        assert!(serde_json::to_value(&st.slots[0]).unwrap().get("binding").is_none());
    }

    #[tokio::test]
    async fn unsaved_decision_does_not_restrict_release_or_switch_a_slot() {
        for restricted in [false, true] {
            let original = state("vm-a", "degraded", restricted, 2);
            let reply = if restricted { json!({"ok":true,"status":200}) } else { audio_rejection() };
            let (world, mon) = native_fixture(original.clone(), vec![reply]);
            mon.update(&json!({"config":{"degraded_threshold":1}})).await.unwrap();
            world.st.lock().fail_slot_save = true;
            let probe = mon.run_now(Some("vm-a")).await.unwrap();
            assert_eq!(probe.run.error_count, 1);
            assert_eq!(probe.results[0]["action"], "STATE_SAVE_FAILED");
            assert!(sync_pelican_review(world.as_ref(), "vm-a", !restricted, &mon.now_iso()).await.is_err());
            assert!(mon.recover_slot("vm-a").await.is_err());
            let st = world.st.lock();
            assert_eq!(st.slot_states["vm-a"], original);
            assert!(st.switch_calls.is_empty());
            assert!(st.restrict_calls.is_empty());
        }
    }

    #[tokio::test]
    async fn native_audio_inconclusive_preserves_restriction_and_normal_auto_recovers_without_writing_levels() {
        let mut restricted = state("vm-restricted", "degraded", true, 3);
        restricted.restricted_at = Some("2026-12-20T00:00:00.000Z".into());
        let mut target = slot("vm-restricted", "running");
        target.schedule_level = Some(5);
        let world = FakeWorld::new(FakeWorldState {
            slots: vec![target],
            slot_states: HashMap::from([("vm-restricted".into(), restricted)]),
            probe_replies: HashMap::from([("vm-restricted".into(), VecDeque::from(vec![
                json!({"ok":false, "status":400, "error":{"code":"unsupported_audio_source", "message":"unsupported_audio_source"}}),
                json!({"ok":true, "status":200, "duration_ms":5}),
            ]))]),
            ..Default::default()
        });
        let clock = Arc::new(std::sync::atomic::AtomicI64::new(1_700_000_000_000));
        let mut mon = zero_delay_monitor(world.clone(), &clock);
        mon.native_only = true;
        let rejected = mon.run_now(None).await.unwrap();
        assert_eq!(rejected.run.error_count, 1);
        {
            let st = world.st.lock();
            let slot = &st.slot_states["vm-restricted"];
            assert!(slot.restricted);
            assert_eq!(slot.status, "degraded");
            assert_eq!(slot.consecutive_degraded, 3);
            assert_eq!(slot.last_probe_result.as_deref(), Some("inconclusive"));
        }
        let ok = mon.run_now(None).await.unwrap();
        assert_eq!(ok.run.normal_count, 1);
        let st = world.st.lock();
        let slot = &st.slot_states["vm-restricted"];
        assert!(!slot.restricted);
        assert!(slot.restricted_at.is_none());
        assert_eq!(slot.restricted_reason, None);
        assert_eq!(slot.last_action.as_deref(), Some("AUTO_RECOVER"));
        assert_eq!(st.restrict_calls, vec![("vm-restricted".into(), false, None)]);
        assert!(st.level_calls.is_empty());
        assert!(st.switch_calls.is_empty());
        assert_eq!(st.slots[0].schedule_level, Some(5));
    }

    /// Scheduled probe normal on a restricted slot releases the restriction (scheduler notified)
    /// and keeps the manual schedule level; the slot then leaves the scheduled rounds.
    #[tokio::test]
    async fn scheduled_probe_normal_releases_restriction_and_keeps_level() {
        let mut states = HashMap::new();
        let mut restricted = state("vm-r", "degraded", true, 3);
        restricted.restricted_at = Some("2026-12-20T00:00:00.000Z".into());
        states.insert("vm-r".to_owned(), restricted);
        states.insert("vm-d".to_owned(), state("vm-d", "degraded", false, 1));
        let mut s_r = slot("vm-r", "running");
        s_r.schedule_level = Some(5);
        let mut s_d = slot("vm-d", "running");
        s_d.schedule_level = Some(7);
        let world = FakeWorld::new(FakeWorldState {
            slots: vec![s_r, s_d],
            slot_states: states,
            ..Default::default()
        });
        let clock_ms = Arc::new(std::sync::atomic::AtomicI64::new(1_700_000_000_000));
        let mut mon = zero_delay_monitor(world.clone(), &clock_ms);
        mon.native_only = false;
        let _ = mon
            .update(&json!({ "enabled": true, "config": { "interval_sec": 300 } }))
            .await
            .unwrap();

        let res = mon
            .maybe_run_scheduled()
            .await
            .expect("due scheduled round");
        assert_eq!(res.run.normal_count, 2);
        {
            let st = world.st.lock();
            let r = &st.slot_states["vm-r"];
            assert_eq!(r.status, "normal");
            assert!(!r.restricted, "probe normal must release the restriction");
            assert_eq!(r.restricted_at, None);
            assert_eq!(r.restricted_reason, None);
            assert_eq!(r.last_action.as_deref(), Some("AUTO_RECOVER"));
            assert_eq!(st.restrict_calls, vec![("vm-r".into(), false, None)]);
            assert!(
                st.level_calls.is_empty(),
                "probe normal must not write schedule_level"
            );
            assert_eq!(st.slots[0].schedule_level, Some(5));
            assert_eq!(st.slots[1].schedule_level, Some(7));
            // The unrestricted slot recovers without a scheduler push.
            assert!(!st.slot_states["vm-d"].restricted);
        }

        // Both are normal now: the next due round has no targets and records no run row.
        let runs_before = world.st.lock().runs.len();
        world.st.lock().seen_sessions.clear();
        clock_ms.fetch_add(300_000, Ordering::SeqCst);
        let empty = mon
            .maybe_run_scheduled()
            .await
            .expect("due scheduled round");
        assert_eq!(empty.run.total, 0);
        assert!(world.st.lock().seen_sessions.is_empty());
        assert_eq!(world.st.lock().runs.len(), runs_before);
        // ...but still advances the timer so the 30s leader tick does not re-run it.
        assert!(mon.maybe_run_scheduled().await.is_none());
    }

    #[tokio::test]
    async fn ambiguous_audio_failures_neither_restrict_nor_release_at_the_threshold() {
        let failures = vec![
            json!({"ok":false,"status":400}),
            json!({"ok":false,"status":400,"error":{"code":"native_invalid_params"}}),
            json!({"ok":false,"status":400,"error":{"code":"duplicate_request_blocked"}}),
            json!({"ok":false,"status":200,"error":{"code":"upstream_error"}}),
            json!({"ok":false,"status":200,"error":{"code":"native_upstream_idle_timeout"}}),
            json!({"ok":false,"status":200,"error":{"code":"native_turn_idle_timeout"}}),
            json!({"ok":false,"status":200,"error":{"code":"missing_custom_input"}}),
            json!({"ok":false,"status":200,"error":{"message":"private provider detail"}}),
        ];
        let world = FakeWorld::new(FakeWorldState {
            slots: vec![slot("vm-a", "running"), slot("vm-b", "running")],
            slot_states: HashMap::from([
                ("vm-a".into(), state("vm-a", "degraded", false, 2)),
                ("vm-b".into(), state("vm-b", "degraded", true, 3)),
            ]),
            probe_replies: HashMap::from([
                ("vm-a".into(), VecDeque::from(failures.clone())),
                ("vm-b".into(), VecDeque::from(failures.clone())),
            ]),
            ..Default::default()
        });
        let clock = Arc::new(std::sync::atomic::AtomicI64::new(1_700_000_000_000));
        let mon = zero_delay_monitor(world.clone(), &clock);
        for _ in &failures {
            let run = mon.run_now(None).await.unwrap().run;
            assert_eq!((run.error_count, run.degraded_count, run.normal_count), (2, 0, 0));
            let st = world.st.lock();
            for (id, restricted, streak) in [("vm-a", false, 2), ("vm-b", true, 3)] {
                let row = &st.slot_states[id];
                assert_eq!((row.restricted, row.consecutive_degraded), (restricted, streak));
                assert_eq!(row.status, "degraded");
                assert!(!row.last_probe_detail.as_deref().unwrap_or_default().contains("private"));
            }
            assert!(st.restrict_calls.is_empty());
            assert!(st.level_calls.is_empty());
            assert!(st.switch_calls.is_empty());
        }
    }

    #[tokio::test]
    async fn probe_degraded_reaching_threshold_restricts_like_passive() {
        let mut states = HashMap::new();
        states.insert("vm-x".to_owned(), state("vm-x", "degraded", false, 2));
        let world = FakeWorld::new(FakeWorldState {
            slots: vec![slot("vm-x", "running")],
            slot_states: states,
            probe_replies: HashMap::from([(
                "vm-x".to_owned(),
                VecDeque::from(vec![
                    json!({ "ok": false, "status": 400, "duration_ms": 9,
                            "error": {"code": "upstream_audio_rejected"} }),
                ]),
            )]),
            ..Default::default()
        });
        let clock_ms = Arc::new(std::sync::atomic::AtomicI64::new(1_700_000_000_000));
        let mon = zero_delay_monitor(world.clone(), &clock_ms);
        let _ = mon
            .update(&json!({ "config": { "auto_switch_proxy": false } }))
            .await
            .unwrap();
        let _ = mon.run_now(Some("vm-x")).await.unwrap();
        let st = world.st.lock();
        assert!(st.slot_states["vm-x"].restricted);
        assert_eq!(
            st.restrict_calls,
            vec![("vm-x".into(), true, Some("openai_degraded".into()))]
        );
    }




    #[test]
    fn schedule_context_reports_next_run_and_image_key_availability() {
        let now = 1_700_000_000_000_i64;
        let rec = PluginRecord {
            id: PLUGIN_ID.into(),
            enabled: true,
            config: json!({ "interval_sec": 900 }),
            last_run_at: Some(vm2_slot::util::iso_from_ms(now - 300_000)),
            ..Default::default()
        };
        let ctx = ScheduleContext::from_record(Some(&rec), now);
        assert_eq!(ctx.next_run_ms, Some(now + 600_000));

        let restricted = state("vm-r", "normal", true, 0);
        let view = ctx.vm_view("running", Some(&restricted));
        assert_eq!(view["scheduled_eligible"], true);
        assert_eq!(view["image_key_available"], true);
        assert_eq!(view["degraded_threshold"], 3);
        assert_eq!(
            view["next_scheduled_probe_at"],
            json!(vm2_slot::util::iso_from_ms(now + 600_000))
        );

        let normal = state("vm-n", "normal", false, 0);
        let view = ctx.vm_view("running", Some(&normal));
        assert_eq!(view["scheduled_eligible"], false);
        assert_eq!(view["image_key_available"], false);
        assert_eq!(view["next_scheduled_probe_at"], Value::Null);

        let unprobed = ctx.vm_view("running", None);
        assert_eq!(unprobed["status"], "unknown");
        assert_eq!(unprobed["scheduled_eligible"], true);

        // Overdue or never-run rounds report "now"; disabled plugins report no next run.
        assert_eq!(ScheduleContext::from_record(None, now).next_run_ms, None);
        let never = PluginRecord {
            last_run_at: None,
            ..rec.clone()
        };
        assert_eq!(
            ScheduleContext::from_record(Some(&never), now).next_run_ms,
            Some(now)
        );
    }


}

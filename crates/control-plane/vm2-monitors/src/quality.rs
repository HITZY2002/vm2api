//! App Server capability checks. No payloads from user turns or test answers are stored.
use super::*;

#[path = "quality/checks.rs"]
mod checks;
#[path = "quality/dubias.rs"]
pub(crate) mod dubias;
#[path = "quality/policy.rs"]
mod policy;
#[path = "quality/runner.rs"]
mod runner;
#[cfg(test)]
#[path = "quality/tests.rs"]
mod tests;
use checks::{Check, Verdict};
use policy::{History, Reason};

pub const DAILY_LIMIT: usize = 6;
pub const AUTO_SLOT_LIMIT: usize = 6;
pub const COMBINED_METHOD: &str = "audio-rule+dubias-v1";
pub const MAX_COMBINED_REQUESTS: usize = 6;
const MINUTE: i64 = 60_000;
const HOUR: i64 = 60 * MINUTE;
const DAY: i64 = 24 * HOUR;
const WINDOW: i64 = 30 * MINUTE;
const AUTO_HOLD: &str = "openai_quality_rest";
const AUTO_KEY: &str = "quality_auto_enabled";

#[derive(Clone)]
struct Review {
    pair: [Check; 2],
    has_pair: bool,
    fingerprint: Option<Value>,
    requests: usize,
    verdict: Verdict,
}

impl From<[Check; 2]> for Review {
    fn from(pair: [Check; 2]) -> Self {
        Self {
            pair,
            has_pair: true,
            fingerprint: None,
            requests: pair.iter().filter(|c| **c != Check::Skipped).count(),
            verdict: Verdict::pair(pair[0], pair[1]),
        }
    }
}

impl Review {
    #[cfg(test)]
    fn scheduled() -> Self {
        Self {
            pair: [Check::Skipped; 2],
            has_pair: false,
            fingerprint: Some(dubias::empty("incomplete")),
            requests: 0,
            verdict: Verdict::Inconclusive,
        }
    }
    fn combined() -> Self {
        Self {
            pair: [Check::Skipped; 2],
            has_pair: true,
            fingerprint: Some(dubias::empty("incomplete")),
            requests: 0,
            verdict: Verdict::Inconclusive,
        }
    }
    fn cancel(&mut self, code: &'static str) {
        self.verdict = if code == "stale" {
            Verdict::Stale
        } else {
            Verdict::Inconclusive
        };
        if self.fingerprint.is_some() {
            self.fingerprint = Some(dubias::empty(code));
        }
    }
    fn detail(&self) -> &'static str {
        if self.fingerprint.is_none() {
            return self.verdict.detail();
        }
        if self.has_pair {
            return match self.verdict {
                Verdict::Pass => "音频规则与 Dubias 模型指纹均通过",
                Verdict::Failed => "音频规则与 Dubias 模型指纹存在明确异常",
                Verdict::Mixed => "音频规则与 Dubias 模型指纹结果不一致，保留原调度状态",
                Verdict::Stale => "槽位、授权、业务观测或配置已变化，本轮作废",
                _ => "音频规则与 Dubias 模型指纹未取得明确结论，保留原调度状态",
            };
        }
        match self.verdict {
            Verdict::Pass => "Dubias 三次采样与请求型号匹配",
            Verdict::Failed => "Dubias 三次采样更接近另一 GPT 型号",
            Verdict::Stale => "槽位、授权、业务观测或配置已变化，本轮作废",
            _ => "Dubias 未取得明确结论，保留原调度状态",
        }
    }
    fn describe(&self, obj: &mut Value) {
        obj["verdict"] = json!(self.verdict);
        obj["requests"] = json!(self.requests);
        obj["detail"] = json!(self.detail());
        if let Some(fp) = &self.fingerprint {
            if self.has_pair {
                obj["method"] = json!(COMBINED_METHOD);
                obj["audio"] = json!(self.pair[0]);
                obj["behavior"] = json!(self.pair[1]);
                obj["fingerprint"] = fp.clone();
            } else {
                obj["method"] = json!(dubias::METHOD);
                obj["fingerprint"] = fp.clone();
            }
        } else {
            obj["method"] = json!("audio-rule");
            obj["audio"] = json!(self.pair[0]);
            obj["behavior"] = json!(self.pair[1]);
        }
    }
}

pub struct Snapshot {
    // A hash already used by the quota ledger, never serialized to a public view.
    pub account: String,
    pub version: Option<u64>,
    pub idle: bool,
    pub samples: Vec<Value>,
    pub astra: bool,
}

pub trait ReviewPort: Send + Sync {
    fn snapshot<'a>(&'a self, id: &'a str, model: &'a str) -> BoxFut<'a, Option<Snapshot>>;
    fn ask<'a>(
        &'a self,
        id: &'a str,
        model: &'a str,
        prompt: &'a str,
        audio: Option<Value>,
        timeout: u64,
    ) -> BoxFut<'a, Value>;
    fn fingerprint<'a>(&'a self, id: &'a str, args: &'a Value) -> BoxFut<'a, Value>;
    fn persist<'a>(
        &'a self,
        row: &'a PluginSlotStateRecord,
        expected: Option<&'a PluginSlotStateRecord>,
    ) -> BoxFut<'a, Result<bool, String>>;
    fn reserve<'a>(&'a self, run: &'a PluginRunRecord) -> BoxFut<'a, Result<bool, String>>;
    fn finish<'a>(&'a self, run: &'a PluginRunRecord) -> BoxFut<'a, Result<(), String>>;
}

fn millis(s: &str) -> Option<i64> {
    crate::js::date_parse(s)
        .filter(|t| t.is_finite())
        .map(|t| t as i64)
}

pub(super) fn auto(rec: Option<&PluginRecord>) -> bool {
    rec.is_some_and(|r| r.config[AUTO_KEY] == true)
}

pub(super) fn stored(cfg: &OpenAiDegradedConfig, enabled: bool) -> Value {
    let mut raw = cfg.to_json();
    raw[AUTO_KEY] = json!(enabled);
    raw
}

pub(super) fn active_mode(rec: Option<&PluginRecord>) -> bool {
    rec.is_some_and(|r| r.config.get(AUTO_KEY).is_some())
        || std::env::var("VM2_NATIVE_ONLY").as_deref() == Ok("1")
}

pub(super) fn threshold(cfg: &OpenAiDegradedConfig) -> u32 {
    cfg.degraded_threshold.clamp(3, 20)
}

/// Share the exact scheduler window with the panel without disclosing samples or the owner.
pub fn passive_progress(samples: &[Value], astra: bool, view: &Value, now: i64) -> Value {
    let last = view["last_probe_at"]
        .as_str()
        .and_then(millis)
        .unwrap_or_default();
    let since = view["last_signals"]["quality"]["consumed_ms"]
        .as_i64()
        .unwrap_or_default()
        .max(last);
    let count = policy::streak(samples, astra, since, now);
    let expiry = (count > 0).then(|| {
        samples[samples.len() - count]["at_ms"]
            .as_i64()
            .unwrap_or(now)
            .saturating_add(WINDOW)
    });
    json!({"consecutive": count,"valid_until_ms":expiry})
}

pub(super) fn manual_history(rec: &PluginSlotStateRecord, at: &str, held: bool) -> Value {
    let mut h = History::from_record(rec);
    h.suspected_recovered = false;
    h.suspected_recovered_at = None;
    h.confirmations = 0;
    h.uncertain = 0;
    h.suspect_rounds = 0;
    h.reason = "manual".into();
    if let Some(now) = millis(at) {
        h.consumed_ms = now;
        h.last_review_ms = now;
        if held {
            h.rest_start_ms = Some(now);
            h.rest_level = h.rest_level.max(1);
            h.next_review_ms = Some(now + 6 * HOUR);
        } else {
            h.close_rest(now);
            h.next_review_ms = None;
        }
    } else {
        h.next_review_ms = None;
    }
    json!(h)
}

pub(super) fn mark_manual_suspected_recovery(
    rec: &mut PluginSlotStateRecord,
    model: &str,
    detail: &str,
    fingerprint: &Value,
    at: &str,
) -> bool {
    if !policy::manual_pelican_hold(rec) {
        return false;
    }
    let mut h = History::from_record(rec);
    let now = millis(at).unwrap_or(0);
    h.model = model.to_owned();
    h.last_review_ms = now;
    h.consumed_ms = now;
    h.uncertain = 0;
    h.suspect_rounds = 0;
    h.suspected_recovered = true;
    h.suspected_recovered_at = Some(at.to_owned());
    h.next_review_ms = None;
    h.last = json!({
        "at": at,
        "method": dubias::METHOD,
        "verdict": "pass",
        "requests": 3,
        "detail": detail,
        "fingerprint": fingerprint,
    });
    let mut signals = rec
        .last_signals
        .take()
        .filter(Value::is_object)
        .unwrap_or_else(|| json!({}));
    signals["quality"] = json!(h);
    rec.last_signals = Some(signals);
    rec.last_probe_at = Some(at.to_owned());
    rec.last_probe_result = Some("normal".to_owned());
    rec.last_probe_detail = Some(detail.to_owned());
    rec.last_model = Some(model.to_owned());
    rec.last_action = Some("MANUAL_SUSPECT_RECOVER".into());
    rec.updated_at = at.to_owned();
    true
}

pub(super) fn public_signals(rec: &PluginSlotStateRecord) -> Option<Value> {
    let mut raw = rec.last_signals.clone()?;
    if let Some(obj) = raw.get_mut("quality").and_then(Value::as_object_mut) {
        obj.remove("account");
        obj.remove("version");
    }
    Some(raw)
}

pub(super) fn fields(
    st: Option<&PluginSlotStateRecord>,
    vm_status: &str,
    enabled: bool,
    cfg: &OpenAiDegradedConfig,
) -> Value {
    let automatic = st.is_some_and(policy::automatic_hold);
    let manual_pelican = st.is_some_and(policy::manual_pelican_hold);
    let manual = st.is_some_and(|s| s.restricted && !automatic);
    let suspected = st.is_some_and(policy::is_suspected_recovered);
    let suspected_at = st
        .filter(|_| suspected)
        .and_then(|s| History::from_record(s).suspected_recovered_at);
    let next = st.and_then(|s| {
        let h = History::from_record(s);
        if automatic {
            (h.model == cfg.model && h.rest_start_ms.is_some())
                .then_some(h.next_review_ms)
                .flatten()
        } else if manual_pelican && !suspected {
            (h.model.is_empty() || h.model == cfg.model)
                .then(|| policy::effective_manual_next_review_ms(s, &h))
                .flatten()
        } else {
            None
        }
    });
    let restricted = st.is_some_and(|s| s.restricted);
    let eligible = enabled
        && vm_status == "running"
        && ((automatic && next.is_some())
            || (manual_pelican && !suspected && next.is_some())
            || (!restricted && cfg.passive_detect_enabled));
    json!({
        "review_mode":"on_demand", "automatic_rest":automatic, "manual_hold":manual,
        "suspected_recovered":suspected, "suspected_recovered_at":suspected_at,
        "scheduled_eligible":eligible, "next_scheduled_probe_at":next.filter(|_| eligible).map(vm2_slot::util::iso_from_ms),
        "degraded_threshold":threshold(cfg), "image_key_available":restricted,
    })
}

fn recent(runs: &[PluginRunRecord], now: i64) -> Vec<(i64, &PluginRunRecord)> {
    runs.iter()
        .filter(|r| r.plugin_id == PLUGIN_ID && r.id.starts_with("qrev_"))
        .filter_map(|r| {
            millis(&r.started_at)
                .filter(|ts| *ts > now - DAY)
                .map(|ts| (ts, r))
        })
        .collect()
}

pub(super) fn budget(runs: &[PluginRunRecord], slot_count: usize, now: i64) -> Value {
    let entries = recent(runs, now);
    let mut grouped: HashMap<&str, Vec<i64>> = HashMap::new();
    for (at, r) in &entries {
        let key = r.vm_id.as_deref().filter(|s| !s.is_empty()).unwrap_or("__unknown__");
        grouped.entry(key).or_default().push(*at);
    }
    let known_slots = grouped.keys().filter(|k| **k != "__unknown__").count();
    let total_slots = slot_count.max(known_slots).max(1);
    let fleet_limit = DAILY_LIMIT * total_slots;
    let mut by_slot = serde_json::Map::new();
    let mut remaining_total = total_slots.saturating_sub(grouped.len()) * DAILY_LIMIT;
    let mut earliest_exhausted: Option<i64> = None;
    for (vm_id, ts_list) in &grouped {
        let used = ts_list.len();
        let rem = DAILY_LIMIT.saturating_sub(used);
        remaining_total = remaining_total.saturating_add(rem);
        let first_ts = ts_list.iter().copied().min();
        if used >= DAILY_LIMIT {
            if let Some(t) = first_ts {
                earliest_exhausted = Some(earliest_exhausted.map_or(t, |cur| cur.min(t)));
            }
        }
        if *vm_id != "__unknown__" {
            by_slot.insert(
                (*vm_id).to_owned(),
                json!({
                    "used": used,
                    "limit": DAILY_LIMIT,
                    "remaining": rem,
                    "next_release_at": first_ts.map(|t| vm2_slot::util::iso_from_ms(t.saturating_add(DAY))),
                }),
            );
        }
    }
    let auto_used = entries.iter().filter(|(_, r)| r.trigger_kind == "scheduled").count();
    let first = earliest_exhausted.or_else(|| entries.iter().map(|(at, _)| *at).min());
    json!({
        "scope":"per_slot",
        "per_slot_limit":DAILY_LIMIT,
        "slot_count":total_slots,
        "limit":fleet_limit,
        "used":entries.len(),
        "remaining":remaining_total,
        "auto_limit":AUTO_SLOT_LIMIT,
        "auto_used":auto_used,
        "auto_remaining":remaining_total,
        "next_release_at":first.map(|t| vm2_slot::util::iso_from_ms(t.saturating_add(DAY))),
        "window_hours":24,
        "max_requests":MAX_COMBINED_REQUESTS,
        "manual_max_requests":MAX_COMBINED_REQUESTS,
        "auto_method":COMBINED_METHOD,
        "manual_method":COMBINED_METHOD,
        "min_confidence":dubias::CONFIDENCE,
        "bank":dubias::BANK,
        "sample_minutes":30,
        "min_passes":2,
        "auto_slot_limit":AUTO_SLOT_LIMIT,
        "by_slot":Value::Object(by_slot),
    })
}

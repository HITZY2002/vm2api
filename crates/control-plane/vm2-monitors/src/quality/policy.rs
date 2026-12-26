use super::*;

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub(super) struct History {
    pub account: String,
    pub version: Option<u64>,
    pub model: String,
    pub consumed_ms: i64,
    pub last_review_ms: i64,
    pub next_review_ms: Option<i64>,
    pub rest_start_ms: Option<i64>,
    pub rest_count: u32,
    pub total_rest_ms: i64,
    pub rest_level: u32,
    pub last_clear_ms: i64,
    pub confirmations: u32,
    pub uncertain: u32,
    pub suspect_rounds: u32,
    pub reason: String,
    pub suspected_recovered: bool,
    pub suspected_recovered_at: Option<String>,
    pub last: Value,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum Reason {
    Manual,
    Streak,
    FollowUp,
}

impl Reason {
    pub fn label(self) -> &'static str {
        match self {
            Self::Manual => "manual",
            Self::Streak => "consecutive",
            Self::FollowUp => "rest_due",
        }
    }
}

pub(super) fn automatic_hold(rec: &PluginSlotStateRecord) -> bool {
    rec.restricted && rec.restricted_reason.as_deref() == Some(AUTO_HOLD)
}

pub(super) fn manual_pelican_hold(rec: &PluginSlotStateRecord) -> bool {
    rec.restricted && rec.restricted_reason.as_deref() == Some(MANUAL_RESTRICTION)
}

pub(super) fn is_suspected_recovered(rec: &PluginSlotStateRecord) -> bool {
    manual_pelican_hold(rec) && History::from_record(rec).suspected_recovered
}

pub(super) fn effective_manual_next_review_ms(
    rec: &PluginSlotStateRecord,
    h: &History,
) -> Option<i64> {
    if !manual_pelican_hold(rec) || h.suspected_recovered {
        return None;
    }
    if h.next_review_ms.is_some() {
        return h.next_review_ms;
    }
    let anchor = h
        .last_review_ms
        .max(rec.restricted_at.as_deref().and_then(millis).unwrap_or(0))
        .max(millis(&rec.updated_at).unwrap_or(0));
    (anchor > 0).then(|| anchor.saturating_add(6 * HOUR))
}

fn anomalous(s: &Value, astra: bool) -> bool {
    let changed = s["rerouted"] == true && s["changed_target"] == true;
    let anomaly = astra
        && s["rerouted"] == false
        && s["matched_response"] == true
        && s["different_model"] == false
        && s["observed_top_p"]
            .as_f64()
            .is_some_and(|v| (v - 0.98).abs() < 0.001);
    s["inherited_route"] == false && (changed || anomaly)
}

pub(super) fn streak(samples: &[Value], astra: bool, since: i64, now: i64) -> usize {
    let mut count = 0;
    let mut later = now;
    for s in samples.iter().rev().take(20) {
        let Some(at) = s["at_ms"].as_i64() else { break };
        if at <= since || at > later || at < now - WINDOW {
            break;
        }
        if !anomalous(s, astra) {
            break;
        }
        later = at;
        count += 1;
    }
    count
}

// Active reviews do not feed passive samples. Do not overwrite business
// observations that arrived during a review. Old entries may expire in flight.
pub(super) fn same_evidence(before: &[Value], after: &[Value], now: i64) -> bool {
    let fresh = |v: &&Value| v["at_ms"].as_i64().is_none_or(|at| at >= now - WINDOW);
    before.iter().filter(fresh).eq(after.iter().filter(fresh))
}

impl History {
    pub fn from_record(rec: &PluginSlotStateRecord) -> Self {
        rec.last_signals
            .as_ref()
            .and_then(|x| x.get("quality"))
            .and_then(|v| serde_json::from_value(v.clone()).ok())
            .unwrap_or_default()
    }
    pub fn bound(rec: &PluginSlotStateRecord, snap: &Snapshot, model: &str) -> Option<Self> {
        let mut h = Self::from_record(rec);
        if snap.account.is_empty() {
            return None;
        }
        // A hold with lost or foreign ownership requires an explicit decision.
        if automatic_hold(rec)
            && (h.account != snap.account || h.rest_start_ms.is_none() || h.model != model)
        {
            return None;
        }
        if !h.account.is_empty() && h.account != snap.account {
            h = Self::default();
        }
        if manual_pelican_hold(rec) {
            if h.next_review_ms.is_none() && !h.suspected_recovered {
                h.next_review_ms = effective_manual_next_review_ms(rec, &h);
            }
            if h.rest_start_ms.is_none() {
                h.rest_start_ms = rec
                    .restricted_at
                    .as_deref()
                    .and_then(millis)
                    .or_else(|| millis(&rec.updated_at));
            }
        }
        if h.model != model || h.version != snap.version {
            h.confirmations = 0;
            h.suspect_rounds = 0;
        }
        // Even if a later ordinary sample looks typical, a new anomaly since
        // confirmation #1 invalidates that confirmation, never a manual decision.
        if h.confirmations > 0
            && snap.samples.iter().any(|s| {
                s["at_ms"].as_i64().is_some_and(|t| t > h.consumed_ms) && anomalous(s, snap.astra)
            })
        {
            h.confirmations = 0;
        }
        h.account = snap.account.clone();
        h.version = snap.version;
        h.model = model.into();
        Some(h)
    }
    pub fn reason(
        &self,
        rec: &PluginSlotStateRecord,
        snap: &Snapshot,
        cfg: &OpenAiDegradedConfig,
        now: i64,
        manual: bool,
    ) -> Option<Reason> {
        if !snap.idle {
            return None;
        }
        if manual {
            return Some(Reason::Manual);
        }
        if rec.restricted {
            let due = (automatic_hold(rec) && self.next_review_ms.is_some_and(|at| at <= now))
                || (manual_pelican_hold(rec)
                    && !self.suspected_recovered
                    && effective_manual_next_review_ms(rec, self).is_some_and(|at| at <= now));
            return due.then_some(Reason::FollowUp);
        }
        if !cfg.passive_detect_enabled || self.last_review_ms > now - HOUR {
            return None;
        }
        let since = self
            .consumed_ms
            .max(rec.last_probe_at.as_deref().and_then(millis).unwrap_or(0));
        (streak(&snap.samples, snap.astra, since, now) >= threshold(cfg) as usize)
            .then_some(Reason::Streak)
    }
    pub fn close_rest(&mut self, now: i64) {
        if let Some(start) = self.rest_start_ms.take() {
            self.total_rest_ms = self
                .total_rest_ms
                .saturating_add(now.saturating_sub(start).max(0));
            self.last_clear_ms = now;
        }
        self.confirmations = 0;
        self.uncertain = 0;
        self.next_review_ms = None;
    }
    fn extend_rest(&mut self, now: i64) {
        if self.rest_start_ms.is_none() {
            self.rest_count = self.rest_count.saturating_add(1);
            self.rest_start_ms = Some(now);
            if self.last_clear_ms > 0 {
                let quiet = now.saturating_sub(self.last_clear_ms).max(0) / (7 * DAY);
                self.rest_level = self.rest_level.saturating_sub(quiet.min(6) as u32);
            }
        }
        self.rest_level = self.rest_level.saturating_add(1).min(6);
        let elapsed = now.saturating_sub(self.rest_start_ms.unwrap_or(now));
        let level = self.rest_level.max(if elapsed >= 3 * DAY {
            5
        } else if elapsed >= DAY {
            4
        } else {
            1
        });
        let hours = [6, 12, 24, 48, 72, 168][level as usize - 1];
        self.next_review_ms = Some(now + hours * HOUR);
        self.confirmations = 0;
        self.uncertain = 0;
    }
    fn apply(
        &mut self,
        rec: &mut PluginSlotStateRecord,
        review: &Review,
        restrict: bool,
        now: i64,
    ) {
        let result = review.verdict;
        let held = automatic_hold(rec);
        let manual_held = manual_pelican_hold(rec);
        if rec.restricted && !held && !manual_held {
            return;
        }
        let iso = vm2_slot::util::iso_from_ms(now);
        if manual_held {
            // Manual holds stay restricted until an operator clears them. Background
            // passes annotate the slot as suspected_recovered and stop further polling.
            rec.last_probe_at = Some(iso.clone());
            rec.last_probe_detail = Some(review.detail().into());
            rec.last_model = Some(self.model.clone());
            rec.detection_source = Some("quality_review".into());
            rec.last_error = None;
            rec.last_error_at = None;
            rec.consecutive_degraded = 0;
            rec.last_probe_result = Some(
                match result {
                    Verdict::Pass => "normal",
                    Verdict::Failed => "degraded",
                    _ => "inconclusive",
                }
                .into(),
            );
            match result {
                Verdict::Pass => {
                    self.uncertain = 0;
                    self.suspect_rounds = 0;
                    self.suspected_recovered = true;
                    self.suspected_recovered_at = Some(iso);
                    self.next_review_ms = None;
                    rec.last_action = Some("MANUAL_SUSPECT_RECOVER".into());
                }
                Verdict::Failed => {
                    self.suspected_recovered = false;
                    self.suspected_recovered_at = None;
                    self.extend_rest(now);
                    rec.last_action = Some("MANUAL_HOLD_CONFIRMED".into());
                }
                Verdict::Mixed | Verdict::Inconclusive | Verdict::Stale => {
                    self.confirmations = 0;
                    self.suspect_rounds = 0;
                    if !self.suspected_recovered {
                        self.uncertain = self.uncertain.saturating_add(1).min(4);
                        self.next_review_ms =
                            Some(now + [2, 4, 8, 12][self.uncertain as usize - 1] * HOUR);
                    }
                    rec.last_action = Some("QUALITY_REVIEW".into());
                }
            }
            return;
        }
        rec.last_probe_at = Some(iso.clone());
        rec.last_probe_detail = Some(review.detail().into());
        rec.last_model = Some(self.model.clone());
        rec.detection_source = Some("quality_review".into());
        rec.last_error = None;
        rec.last_error_at = None;
        rec.last_action = Some("QUALITY_REVIEW".into());
        rec.consecutive_degraded = 0;
        rec.last_probe_result = Some(
            match result {
                Verdict::Pass => "normal",
                Verdict::Failed => "degraded",
                _ => "inconclusive",
            }
            .into(),
        );
        match result {
            Verdict::Pass => {
                self.uncertain = 0;
                self.suspect_rounds = 0;
                if held {
                    let last_pass = self.last["confirmed_at_ms"].as_i64().unwrap_or(0);
                    if self.confirmations == 0 || now.saturating_sub(last_pass) >= 30 * MINUTE {
                        self.confirmations = self.confirmations.saturating_add(1);
                        self.last["confirmed_at_ms"] = json!(now);
                    }
                    if self.confirmations < 2 {
                        self.next_review_ms = Some(
                            self.last["confirmed_at_ms"].as_i64().unwrap_or(now) + 30 * MINUTE,
                        );
                        rec.status = "unknown".into();
                        rec.last_action = Some("QUALITY_CONFIRM".into());
                        return;
                    }
                    self.close_rest(now);
                    rec.restricted = false;
                    rec.restricted_at = None;
                    rec.restricted_reason = None;
                    rec.last_action = Some("QUALITY_RECOVER".into());
                }
                rec.status = "normal".into();
            }
            Verdict::Failed => {
                self.suspect_rounds = self.suspect_rounds.saturating_add(1);
                rec.consecutive_degraded = self.suspect_rounds.min(20) as i32;
                rec.status = "degraded".into();
                if held || restrict {
                    self.extend_rest(now);
                    rec.restricted = true;
                    if !held {
                        rec.restricted_at = Some(iso);
                    }
                    rec.restricted_reason = Some(AUTO_HOLD.into());
                    rec.last_action = Some("QUALITY_REST".into());
                }
            }
            Verdict::Mixed | Verdict::Inconclusive | Verdict::Stale => {
                self.confirmations = 0;
                self.suspect_rounds = 0;
                rec.status = "unknown".into();
                if held {
                    self.uncertain = self.uncertain.saturating_add(1).min(4);
                    self.next_review_ms =
                        Some(now + [2, 4, 8, 12][self.uncertain as usize - 1] * HOUR);
                }
            }
        }
    }
    pub fn record(
        mut self,
        rec: &mut PluginSlotStateRecord,
        review: impl Into<Review>,
        reason: Reason,
        restrict: bool,
        now: i64,
    ) {
        let review = review.into();
        let ts = vm2_slot::util::iso_from_ms(now);
        self.last_review_ms = now;
        self.consumed_ms = now;
        self.reason = reason.label().into();
        let confirm = self.last["confirmed_at_ms"].as_i64();
        self.last = json!({"at":ts,"confirmed_at_ms":confirm});
        review.describe(&mut self.last);
        self.apply(rec, &review, restrict, now);
        let mut signals = rec
            .last_signals
            .take()
            .filter(Value::is_object)
            .unwrap_or_else(|| json!({}));
        if !rec.restricted || automatic_hold(rec) {
            for key in [
                "audio_check",
                "audio_streak",
                "manual_review",
                "degraded",
                "detail",
                "top_p",
            ] {
                signals.as_object_mut().unwrap().remove(key);
            }
            signals["source"] = json!("quality_review");
        }
        signals["quality"] = json!(self);
        rec.last_signals = Some(signals);
        rec.updated_at = ts;
    }
}

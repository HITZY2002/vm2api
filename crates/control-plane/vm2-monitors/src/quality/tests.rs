use super::*;

const NOW: i64 = 1_800_000_000_000;
const BAD: [Check; 2] = [Check::Unsupported, Check::Wrong];
const GOOD: [Check; 2] = [Check::Pass, Check::Pass];
const UNCERTAIN: [Check; 2] = [Check::Unknown, Check::Skipped];
fn snapshot() -> Snapshot {
    Snapshot { account:"openai:private".into(), version:Some(3), idle:true, astra:true,
        samples:(1..=3).map(|i|json!({"at_ms":NOW-4000+i*1000,"matched_response":true,"inherited_route":false,"different_model":false,"rerouted":false,"observed_top_p":0.98})).collect() }
}
fn initial() -> PluginSlotStateRecord {
    PluginSlotStateRecord {
        plugin_id: PLUGIN_ID.into(),
        vm_id: "vm-x".into(),
        status: "unknown".into(),
        ..Default::default()
    }
}
fn apply(rec: &mut PluginSlotStateRecord, pair: [Check; 2], t: i64) -> History {
    let h = History::bound(rec, &snapshot(), DEFAULT_MODEL).unwrap();
    let reason = if rec.restricted {
        Reason::FollowUp
    } else {
        Reason::Streak
    };
    h.record(rec, pair, reason, true, t);
    History::from_record(rec)
}
#[test]
fn quality_panel_respects_model_binding_and_missing_rest() {
    let mut rec = initial();
    let cfg = OpenAiDegradedConfig::default();
    let mut h = apply(&mut rec, BAD, NOW);
    let eligible = |row: &PluginSlotStateRecord| {
        fields(Some(row), "running", true, &cfg)["scheduled_eligible"] == true
    };
    assert!(eligible(&rec));
    h.model = "changed".into();
    rec.last_signals.as_mut().unwrap()["quality"] = json!(&h);
    assert!(!eligible(&rec));
    h.model = cfg.model.clone();
    h.rest_start_ms = None;
    rec.last_signals.as_mut().unwrap()["quality"] = json!(&h);
    assert!(!eligible(&rec));
}

#[test]
fn quality_panel_progress_ignores_old_ambiguous_and_used_events() {
    let mut s = snapshot();
    let view = json!({"last_signals":{"quality":{"consumed_ms":NOW-2500}}});
    assert_eq!(
        passive_progress(&s.samples, true, &view, NOW),
        json!({"consecutive":2,"valid_until_ms":NOW-2000+WINDOW})
    );
    assert_eq!(
        passive_progress(&s.samples, false, &view, NOW)["consecutive"],
        0
    );
    assert_eq!(
        passive_progress(&s.samples, true, &view, NOW + WINDOW)["consecutive"],
        0
    );
    s.samples[1]["observed_top_p"] = Value::Null;
    assert_eq!(
        passive_progress(&s.samples, true, &view, NOW)["consecutive"],
        1
    );
    assert_eq!(
        passive_progress(&[], true, &view, NOW),
        json!({"consecutive":0,"valid_until_ms":null})
    );
    let probe = json!({"last_probe_at":vm2_slot::util::iso_from_ms(NOW)});
    assert_eq!(
        passive_progress(&s.samples, true, &probe, NOW)["consecutive"],
        0
    );
}
#[test]
fn quality_needs_new_consecutive_matched_samples_and_idle_slot() {
    let rec = initial();
    let mut s = snapshot();
    let cfg = OpenAiDegradedConfig::default();
    let mut h = History::bound(&rec, &s, DEFAULT_MODEL).unwrap();
    let reason = |h: &History, s: &Snapshot| h.reason(&rec, s, &cfg, NOW, false);
    assert_eq!(reason(&h, &s), Some(Reason::Streak));
    for (key, value) in [
        ("at_ms", json!(NOW - WINDOW - 1)),
        ("at_ms", json!(NOW + 1)),
        ("observed_top_p", json!(1.0)),
        ("observed_top_p", Value::Null),
        ("matched_response", json!(false)),
        ("different_model", json!(true)),
        ("inherited_route", json!(true)),
        ("rerouted", json!(true)),
    ] {
        let mut other = snapshot();
        other.samples[1][key] = value;
        assert_eq!(reason(&h, &other), None, "{key}");
    }
    s.idle = false;
    assert_eq!(reason(&h, &s), None);
    assert_eq!(h.reason(&rec, &s, &cfg, NOW, true), None);
    s.idle = true;
    s.astra = false;
    assert_eq!(reason(&h, &s), None);
    for sample in &mut s.samples {
        sample["rerouted"] = json!(true);
        sample["changed_target"] = json!(true);
    }
    assert_eq!(reason(&h, &s), Some(Reason::Streak));
    h.consumed_ms = NOW - 2500;
    assert_eq!(reason(&h, &s), None);
    h.consumed_ms = 0;
    h.last_review_ms = NOW - HOUR + 1;
    assert_eq!(reason(&h, &s), None);
    h.last_review_ms = 0;
    for mut cfg in [
        OpenAiDegradedConfig {
            passive_detect_enabled: false,
            ..Default::default()
        },
        OpenAiDegradedConfig {
            degraded_threshold: 4,
            ..Default::default()
        },
    ] {
        assert_eq!(h.reason(&rec, &s, &cfg, NOW, false), None);
        cfg.degraded_threshold = 1;
        assert_eq!(threshold(&cfg), 3);
    }
}
#[test]
fn quality_review_rechecks_business_evidence_without_counting_expiry_as_traffic() {
    let original = snapshot().samples;
    let mut newer = original.clone();
    newer.push(json!({"at_ms":NOW, "observed_top_p":1.0}));
    assert!(!policy::same_evidence(&original, &newer, NOW));
    assert!(!policy::same_evidence(&original, &original[1..], NOW));
    assert!(policy::same_evidence(
        &original,
        &original[1..],
        NOW + WINDOW - 2500
    ));
    assert!(policy::same_evidence(&original, &original, NOW));
    newer = original.clone();
    newer.last_mut().unwrap()["observed_top_p"] = json!(1.0);
    assert!(!policy::same_evidence(&original, &newer, NOW));
}

#[test]
fn quality_review_new_anomaly_breaks_recovery_even_after_an_ordinary_sample() {
    let mut row = initial();
    apply(&mut row, BAD, NOW - 6 * HOUR);
    let first = apply(&mut row, GOOD, NOW);
    assert_eq!(first.confirmations, 1);
    let mut snap = snapshot();
    let retained = |s: &Snapshot| {
        History::bound(&row, s, DEFAULT_MODEL)
            .unwrap()
            .confirmations
    };
    assert_eq!(retained(&snap), 1);
    let mut sample = snap.samples.last().unwrap().clone();
    sample["at_ms"] = json!(NOW + 1);
    sample["inherited_route"] = json!(true);
    snap.samples.push(sample.clone());
    assert_eq!(retained(&snap), 1);
    sample["at_ms"] = json!(NOW + 2);
    sample["inherited_route"] = json!(false);
    snap.samples.push(sample.clone());
    sample["at_ms"] = json!(NOW + 3);
    sample["observed_top_p"] = json!(1.0);
    snap.samples.push(sample);
    assert_eq!(retained(&snap), 0);
    assert!(row.restricted);
}

#[test]
fn quality_no_single_or_ambiguous_failure_can_change_dispatch() {
    for a in [
        Check::Pass,
        Check::Wrong,
        Check::Unsupported,
        Check::Unknown,
        Check::Skipped,
    ] {
        for b in [Check::Pass, Check::Wrong, Check::Unknown, Check::Skipped] {
            let mut rec = initial();
            apply(&mut rec, [a, b], NOW);
            assert_eq!(
                rec.restricted,
                matches!(a, Check::Wrong | Check::Unsupported) && b == Check::Wrong
            );
            assert_eq!(rec.status == "normal", [a, b] == GOOD);
        }
    }
    let mut rec = initial();
    History::bound(&rec, &snapshot(), DEFAULT_MODEL)
        .unwrap()
        .record(&mut rec, BAD, Reason::Streak, false, NOW);
    assert!(!rec.restricted);
}
#[test]
fn quality_rest_requires_two_separate_confirmations_and_rechecks_uncertainty() {
    let mut rec = initial();
    let s = snapshot();
    let mut cfg = OpenAiDegradedConfig::default();
    cfg.passive_detect_enabled = false;
    let h = apply(&mut rec, BAD, NOW);
    assert_eq!(h.next_review_ms, Some(NOW + 6 * HOUR));
    assert_eq!(h.rest_count, 1);
    let due = h.next_review_ms.unwrap();
    assert_eq!(h.reason(&rec, &s, &cfg, due - 1, false), None);
    assert_eq!(h.reason(&rec, &s, &cfg, due, false), Some(Reason::FollowUp));
    assert_eq!(
        fields(Some(&rec), "running", true, &cfg)["automatic_rest"],
        true
    );
    assert_eq!(
        fields(Some(&rec), "running", false, &cfg)["next_scheduled_probe_at"],
        Value::Null
    );
    let h = apply(&mut rec, GOOD, due);
    assert!(rec.restricted);
    assert_eq!(h.confirmations, 1);
    assert_eq!(h.next_review_ms, Some(due + WINDOW));
    let h = apply(&mut rec, GOOD, due + 10 * MINUTE);
    assert!(rec.restricted);
    assert_eq!(h.next_review_ms, Some(due + WINDOW));
    let mut t = due + WINDOW;
    for hours in [2, 4, 8, 12, 12] {
        let h = apply(&mut rec, UNCERTAIN, t);
        assert!(rec.restricted);
        assert_eq!(h.confirmations, 0);
        t += hours * HOUR;
        assert_eq!(h.next_review_ms, Some(t));
    }
    apply(&mut rec, GOOD, t);
    assert!(rec.restricted);
    let h = apply(&mut rec, GOOD, t + WINDOW);
    assert!(!rec.restricted);
    assert_eq!(rec.status, "normal");
    assert_eq!(h.total_rest_ms, t + WINDOW - NOW);
    assert_eq!(h.next_review_ms, None);
    assert_eq!(h.rest_start_ms, None);
    assert_eq!(rec.last_action.as_deref(), Some("QUALITY_RECOVER"));
}
#[test]
fn quality_backoff_is_bounded_and_decays_after_healthy_time() {
    let mut rec = initial();
    let mut t = NOW;
    for hours in [6, 12, 24, 48, 72, 168, 168] {
        let h = apply(&mut rec, BAD, t);
        assert_eq!(h.rest_count, 1);
        t += hours * HOUR;
        assert_eq!(h.next_review_ms, Some(t));
    }
    apply(&mut rec, GOOD, t);
    t += WINDOW;
    apply(&mut rec, GOOD, t);
    let h = apply(&mut rec, BAD, t + 42 * DAY);
    assert_eq!(h.rest_count, 2);
    assert_eq!(h.rest_level, 1);
    assert_eq!(h.next_review_ms, Some(t + 42 * DAY + 6 * HOUR));
    let h = apply(&mut rec, BAD, t + 46 * DAY);
    assert_eq!(h.next_review_ms, Some(t + 46 * DAY + 72 * HOUR));
}
#[test]
fn quality_manual_hold_and_legacy_hold_are_never_released_by_review() {
    let cfg = OpenAiDegradedConfig::default();
    // 1. Generic/legacy holds are never auto-scheduled, never released, and never tagged suspected_recovered.
    {
        let mut rec = initial();
        mark_review(&mut rec, Some(true), &vm2_slot::util::iso_from_ms(NOW));
        rec.restricted_reason = Some("legacy".into());
        let prior = rec.last_probe_at.clone();
        for pair in [GOOD, GOOD, BAD, UNCERTAIN] {
            let h = apply(&mut rec, pair, NOW + HOUR);
            assert_eq!(h.reason(&rec, &snapshot(), &cfg, NOW + DAY, false), None);
            let view = fields(Some(&rec), "running", true, &cfg);
            assert_eq!(view["manual_hold"], true);
            assert_eq!(view["suspected_recovered"], false);
            assert_eq!(rec.restricted_reason.as_deref(), Some("legacy"));
            assert!(rec.restricted);
            assert_eq!(rec.status, "degraded");
            assert_eq!(prior, rec.last_probe_at);
        }
    }
    // 2. manual_pelican_degraded holds may be reviewed after rest, NEVER release restricted,
    //    annotate suspected_recovered on pass, pause polling, and clear on failure.
    {
        let mut rec = initial();
        mark_review(&mut rec, Some(true), &vm2_slot::util::iso_from_ms(NOW));
        let view0 = fields(Some(&rec), "running", true, &cfg);
        assert_eq!(view0["manual_hold"], true);
        assert_eq!(view0["scheduled_eligible"], true);
        assert_eq!(view0["suspected_recovered"], false);
        let h0 = History::bound(&rec, &snapshot(), DEFAULT_MODEL).unwrap();
        assert_eq!(h0.next_review_ms, Some(NOW + 6 * HOUR));
        assert_eq!(h0.reason(&rec, &snapshot(), &cfg, NOW + HOUR, false), None);
        assert_eq!(
            h0.reason(&rec, &snapshot(), &cfg, NOW + 6 * HOUR, false),
            Some(Reason::FollowUp)
        );
        let h_pass = apply(&mut rec, GOOD, NOW + 6 * HOUR);
        assert!(rec.restricted);
        assert_eq!(rec.restricted_reason.as_deref(), Some(MANUAL_RESTRICTION));
        assert_eq!(rec.status, "degraded");
        assert!(h_pass.suspected_recovered);
        assert_eq!(h_pass.next_review_ms, None);
        assert_eq!(h_pass.reason(&rec, &snapshot(), &cfg, NOW + 2 * DAY, false), None);
        let view_pass = fields(Some(&rec), "running", true, &cfg);
        assert_eq!(view_pass["suspected_recovered"], true);
        assert_eq!(view_pass["scheduled_eligible"], false);
        let h_fail = apply(&mut rec, BAD, NOW + DAY);
        assert!(rec.restricted);
        assert_eq!(rec.restricted_reason.as_deref(), Some(MANUAL_RESTRICTION));
        assert!(!h_fail.suspected_recovered);
        assert!(h_fail.next_review_ms.is_some());
    }
    // 3. Pre-existing DB row with manual_pelican_degraded and next_review_ms=null still schedules.
    {
        let mut rec = initial();
        mark_review(&mut rec, Some(true), &vm2_slot::util::iso_from_ms(NOW));
        rec.last_signals.as_mut().unwrap()["quality"]["next_review_ms"] = Value::Null;
        let view_legacy_manual = fields(Some(&rec), "running", true, &cfg);
        assert_eq!(view_legacy_manual["scheduled_eligible"], true);
        let h = apply(&mut rec, GOOD, NOW + 6 * HOUR);
        assert!(rec.restricted && h.suspected_recovered);
    }
}
#[test]
fn quality_refresh_restarts_confirmation_and_other_accounts_cannot_inherit() {
    let mut rec = initial();
    apply(&mut rec, BAD, NOW);
    apply(&mut rec, GOOD, NOW + 6 * HOUR);
    let mut s = snapshot();
    s.version = Some(4);
    let h = History::bound(&rec, &s, DEFAULT_MODEL).unwrap();
    assert_eq!(h.confirmations, 0);
    assert_eq!(h.rest_count, 1);
    let view = public_signals(&rec).unwrap();
    assert!(view["quality"].get("account").is_none());
    assert!(view["quality"].get("version").is_none());
    assert!(History::bound(&rec, &s, "other").is_none());
    s.account.push('2');
    assert!(History::bound(&rec, &s, DEFAULT_MODEL).is_none());
    mark_review(
        &mut rec,
        Some(false),
        &vm2_slot::util::iso_from_ms(NOW + 8 * HOUR),
    );
    assert!(!rec.restricted);
    let h = History::from_record(&rec);
    assert_eq!(h.consumed_ms, NOW + 8 * HOUR);
    assert_eq!(h.total_rest_ms, 8 * HOUR);
    assert_eq!(
        History::bound(&rec, &s, DEFAULT_MODEL).unwrap().rest_count,
        0
    );
}
#[test]
fn quality_budget_includes_pending_cancelled_and_manual_rounds_until_exact_expiry() {
    let mut rows: Vec<_> = (0..6)
        .map(|n| PluginRunRecord {
            id: format!("qrev_{n}"),
            plugin_id: PLUGIN_ID.into(),
            vm_id: Some("gpt-slot-02".into()),
            trigger_kind: if n % 2 == 0 { "scheduled" } else { "single" }.into(),
            started_at: vm2_slot::util::iso_from_ms(NOW - n * HOUR),
            summary: json!({"pending":n==1}),
            ..Default::default()
        })
        .collect();
    let mut unrelated = rows[0].clone();
    unrelated.plugin_id = "other".into();
    rows.push(unrelated);
    let mut old = rows[0].clone();
    old.id = "run_abc".into();
    rows.push(old);
    let b1 = budget(&rows, 1, NOW);
    assert_eq!(b1["scope"], "per_slot");
    assert_eq!(b1["per_slot_limit"], 6);
    assert_eq!(b1["remaining"], 0);
    assert_eq!(b1["used"], 6);
    assert_eq!(b1["by_slot"]["gpt-slot-02"]["remaining"], 0);
    assert_eq!(budget(&rows, 1, NOW + 19 * HOUR)["remaining"], 1);
    assert_eq!(budget(&rows, 1, NOW + DAY)["remaining"], 6);
    let b2 = budget(&rows, 2, NOW);
    assert_eq!(b2["limit"], 12);
    assert_eq!(b2["remaining"], 6);
    assert_eq!(b2["by_slot"]["gpt-slot-02"]["remaining"], 0);
}

#[test]
fn quality_dubias_rest_manual_and_recovery_are_independent_of_transport() {
    let mut row = initial();
    let review = |rec: &mut PluginSlotStateRecord, verdict, at| {
        let mut sample = Review::combined();
        sample.pair = match verdict {
            Verdict::Pass => [Check::Pass, Check::Pass],
            Verdict::Failed => [Check::Wrong, Check::Wrong],
            _ => [Check::Unknown, Check::Skipped],
        };
        sample.verdict = verdict;
        sample.requests = 5;
        sample.fingerprint = Some(
            json!({"code":match verdict {Verdict::Pass=>"match",Verdict::Failed=>"mismatch",_=>"low_confidence"}}),
        );
        let h = History::bound(rec, &snapshot(), DEFAULT_MODEL).unwrap();
        let reason = if rec.restricted {
            Reason::FollowUp
        } else {
            Reason::Streak
        };
        h.record(rec, sample, reason, true, at);
        let result = History::from_record(rec);
        assert_eq!(result.last["method"], COMBINED_METHOD);
        assert_eq!(result.last["requests"], 5);
        assert!(result.last.get("audio").is_some());
        assert!(result.last.get("behavior").is_some());
        assert!(result.last.get("fingerprint").is_some());
        result
    };
    review(&mut row, Verdict::Inconclusive, NOW);
    assert!(!row.restricted && row.status == "unknown");
    let h = review(&mut row, Verdict::Failed, NOW + HOUR);
    assert!(policy::automatic_hold(&row));
    assert_eq!(h.next_review_ms, Some(NOW + 7 * HOUR));
    assert!(row.last_probe_detail.as_deref().unwrap().contains("Dubias"));
    let h = review(&mut row, Verdict::Pass, NOW + 7 * HOUR);
    assert!(row.restricted && h.confirmations == 1);
    let h = review(&mut row, Verdict::Inconclusive, NOW + 8 * HOUR);
    assert!(row.restricted && h.confirmations == 0);
    review(&mut row, Verdict::Pass, NOW + 10 * HOUR);
    assert!(row.restricted);
    review(&mut row, Verdict::Pass, NOW + 10 * HOUR + WINDOW);
    assert!(!row.restricted && row.status == "normal");
    mark_review(
        &mut row,
        Some(true),
        &vm2_slot::util::iso_from_ms(NOW + 12 * HOUR),
    );
    let reason = row.restricted_reason.clone();
    let h_sus = review(&mut row, Verdict::Pass, NOW + 13 * HOUR);
    assert!(row.restricted && row.restricted_reason == reason && h_sus.suspected_recovered);
    let b = budget(&[], 21, NOW);
    assert_eq!(b["max_requests"], 6);
    assert_eq!(b["manual_max_requests"], 6);
    assert_eq!(b["auto_method"], COMBINED_METHOD);
    assert_eq!(b["manual_method"], COMBINED_METHOD);
    assert_eq!(b["limit"], 126);
    assert_eq!(b["remaining"], 126);
}

#[test]
fn quality_combined_review_verdict_and_describe() {
    assert_eq!(Verdict::combine(Verdict::Pass, Verdict::Pass), Verdict::Pass);
    assert_eq!(Verdict::combine(Verdict::Failed, Verdict::Failed), Verdict::Failed);
    assert_eq!(Verdict::combine(Verdict::Pass, Verdict::Failed), Verdict::Mixed);
    assert_eq!(Verdict::combine(Verdict::Failed, Verdict::Pass), Verdict::Mixed);
    assert_eq!(Verdict::combine(Verdict::Failed, Verdict::Inconclusive), Verdict::Failed);
    assert_eq!(Verdict::combine(Verdict::Inconclusive, Verdict::Failed), Verdict::Failed);
    assert_eq!(Verdict::combine(Verdict::Pass, Verdict::Inconclusive), Verdict::Inconclusive);
    assert_eq!(Verdict::combine(Verdict::Stale, Verdict::Pass), Verdict::Stale);
    assert_eq!(Verdict::combine(Verdict::Pass, Verdict::Stale), Verdict::Stale);
    let mut r = Review::combined();
    r.pair = [Check::Pass, Check::Pass];
    r.requests = 5;
    r.verdict = Verdict::combine(Verdict::Pass, Verdict::Pass);
    r.fingerprint = Some(json!({"code": "match", "valid": 3}));
    let mut obj = json!({});
    r.describe(&mut obj);
    assert_eq!(obj["method"], "audio-rule+dubias-v1");
    assert_eq!(obj["audio"], "pass");
    assert_eq!(obj["behavior"], "pass");
    assert_eq!(obj["fingerprint"]["valid"], 3);
    assert_eq!(obj["requests"], 5);
    assert!(obj["detail"].as_str().unwrap().contains("Dubias"));
}

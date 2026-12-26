//! Scheduled Dubias checks use the same pinned native transport as the panel.
//! Nothing from a model turn goes into the record or the tracing layer.
use super::*;
use std::process::Stdio;
use tokio::io::{AsyncReadExt, AsyncWriteExt};

pub(crate) const METHOD: &str = "dubias-v1";
pub(crate) const BANK: &str = "567fb2bf";
pub(super) const CONFIDENCE: f64 = 0.95;
pub(crate) const BANK_SIZE: u64 = SIZE;
const SIZE: u64 = 89;
const WORKER: &str = "/opt/vm2api/quality/worker.py";

fn parse_value(digits: &[u8]) -> i32 {
    let trimmed = if digits.len() > 3 {
        let first_nz = digits
            .iter()
            .position(|&b| b != b'0')
            .unwrap_or(digits.len());
        &digits[first_nz..]
    } else {
        digits
    };
    if trimmed.len() > 3 {
        return -1;
    }
    let mut val = 0i32;
    for &b in trimmed {
        val = val * 10 + i32::from(b - b'0');
    }
    val
}

/// Deterministic Rust port of `lmfpd/_features.py::parse_numbers`.
pub(crate) fn parse_numbers(text: &str) -> Vec<u16> {
    let bytes = text.as_bytes();
    let mut best: Vec<u16> = Vec::new();
    let mut current: Vec<u16> = Vec::new();
    let mut prev_end = 0usize;
    let mut i = 0usize;
    while i < bytes.len() {
        if bytes[i].is_ascii_digit() {
            let start = i;
            while i < bytes.len() && bytes[i].is_ascii_digit() {
                i += 1;
            }
            if !current.is_empty()
                && start > prev_end
                && text[prev_end..start].chars().any(char::is_alphabetic)
            {
                if current.len() > best.len() {
                    best = std::mem::take(&mut current);
                } else {
                    current.clear();
                }
            }
            let val = parse_value(&bytes[start..i]);
            if (1..=355).contains(&val) {
                current.push(val as u16);
            }
            prev_end = i;
        } else {
            i += 1;
        }
    }
    if current.len() > best.len() {
        current
    } else {
        best
    }
}

pub(crate) fn min_required_numbers(expected_count: usize) -> usize {
    ((expected_count as f64) * 0.55).ceil() as usize
}

pub(crate) fn is_retryable_sample_error(code: &str) -> bool {
    matches!(
        code,
        "too_short" | "duplicate" | "timeout" | "output_overflow" | "incomplete"
    )
}

pub(crate) async fn worker(task: Value) -> Option<Value> {
    tokio::time::timeout(Duration::from_secs(12), async {
        let data = serde_json::to_vec(&task).ok()?;
        if data.len() > 320_000 {
            return None;
        }
        let mut child = tokio::process::Command::new("/usr/bin/python3")
            .args(["-IBS", WORKER])
            .env_clear()
            .current_dir("/")
            .kill_on_drop(true)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .ok()?;
        let mut stdin = child.stdin.take()?;
        stdin.write_all(&data).await.ok()?;
        drop(stdin);
        let mut bytes = Vec::new();
        child
            .stdout
            .take()?
            .take(32_769)
            .read_to_end(&mut bytes)
            .await
            .ok()?;
        if bytes.len() > 32_768 || !child.wait().await.ok()?.success() {
            return None;
        }
        let reply: Value = serde_json::from_slice(&bytes).ok()?;
        Some(reply)
    })
    .await
    .ok()
    .flatten()
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Question {
    prompt: String,
    expected_count: usize,
}

pub(crate) struct Round {
    id: String,
    questions: [Question; 3],
    binding: Option<String>,
    reported: Option<String>,
    samples: Vec<Value>,
}

impl Round {
    pub(crate) async fn prepare(model: &str) -> Result<Self, String> {
        let ready = worker(json!({"model":model})).await.unwrap_or_default();
        Self::from_ready(ready)
            .ok_or_else(|| "Offline Dubias preflight failed or unknown model".into())
    }

    fn from_ready(mut ready: Value) -> Option<Self> {
        if ready["code"] != "ready" || ready["bank"] != BANK || ready["candidates"] != SIZE {
            return None;
        }
        let questions: [Question; 3] = serde_json::from_value(ready["challenges"].take()).ok()?;
        for (i, q) in questions.iter().enumerate() {
            if !(292..=332).contains(&q.expected_count)
                || q.prompt.len() > 4096
                || q.prompt.contains('\0')
                || !q.prompt.contains(&q.expected_count.to_string())
                || questions[..i]
                    .iter()
                    .any(|p| p.expected_count == q.expected_count || p.prompt == q.prompt)
            {
                return None;
            }
        }
        Some(Self {
            id: uuid::Uuid::new_v4().to_string(),
            questions,
            binding: None,
            reported: None,
            samples: Vec::new(),
        })
    }

    pub(crate) fn request(&self, model: &str) -> Value {
        let q = &self.questions[self.samples.len()];
        let mut args = json!({"model":model,"reasoning_effort":"low","prompt":q.prompt,
            "fingerprint":{"method":METHOD,"round":self.id}});
        if let Some(binding) = &self.binding {
            args["fingerprint"]["binding"] = json!(binding);
        }
        args
    }

    pub(crate) fn accept(&mut self, slot: &str, model: &str, mut out: Value) -> Result<(), &'static str> {
        let Some(q) = self.questions.get(self.samples.len()) else {
            return Err("invalid_sample");
        };
        if out["ok"] != true {
            return Err(match out["error"]["code"].as_str() {
                Some("fingerprint_stale") => "stale",
                Some("fingerprint_incomplete") => "incomplete",
                Some("aborted" | "fingerprint_timeout" | "fingerprint_stream_idle_timeout") => "timeout",
                Some("fingerprint_output_overflow") => "output_overflow",
                Some("fingerprint_unavailable" | "fingerprint_quota_exhausted" | "fingerprint_cooldown") => "busy",
                _ => "sample_failed",
            });
        }
        if out["vm_id"] != slot
            || out["model"] != model
            || out["round"] != self.id
            || !matches!(out["status"].as_u64(), Some(200..=299))
            || out["stop_reason"] != "completed"
            || !out["text"]
                .as_str()
                .is_some_and(|s| !s.trim().is_empty() && s.chars().count() <= 16384)
        {
            return Err("incomplete");
        }
        let binding = out["binding"].as_str().ok_or("stale")?;
        if binding.len() != 64
            || !binding
                .as_bytes()
                .iter()
                .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase())
            || self.binding.as_deref().is_some_and(|v| v != binding)
        {
            return Err("stale");
        }
        let name = |k: &str| {
            if out[k].is_null() {
                Some("")
            } else {
                out[k].as_str()
            }
        };
        let request = name("request_model").ok_or("model_changed")?;
        let reported = name("reported_model").ok_or("model_changed")?;
        if (!request.is_empty() && request != model)
            || reported.len() > 128
            || self.reported.as_deref().is_some_and(|v| v != reported)
        {
            return Err("model_changed");
        }
        self.binding = Some(binding.to_owned());
        self.reported = Some(reported.to_owned());
        self.samples
            .push(json!({"expected_count":q.expected_count,"text":out["text"].take()}));
        Ok(())
    }

    pub(crate) fn accepted_count(&self) -> u64 {
        self.samples.len() as u64
    }

    pub(crate) fn accept_checked(
        &mut self,
        slot: &str,
        model: &str,
        out: Value,
    ) -> Result<(), &'static str> {
        let Some(q) = self.questions.get(self.samples.len()) else {
            return Err("invalid_sample");
        };
        if out["ok"] != true {
            return Err(match out["error"]["code"].as_str() {
                Some("fingerprint_stale") => "stale",
                Some("fingerprint_incomplete") => "incomplete",
                Some("aborted" | "fingerprint_timeout" | "fingerprint_stream_idle_timeout") => "timeout",
                Some("fingerprint_output_overflow") => "output_overflow",
                Some("fingerprint_unavailable" | "fingerprint_quota_exhausted" | "fingerprint_cooldown") => "busy",
                _ => "sample_failed",
            });
        }
        let text = out["text"]
            .as_str()
            .filter(|s| !s.trim().is_empty() && s.chars().count() <= 16384);
        if out["vm_id"] != slot
            || out["model"] != model
            || out["round"] != self.id
            || !matches!(out["status"].as_u64(), Some(200..=299))
            || out["stop_reason"] != "completed"
            || text.is_none()
        {
            return Err("incomplete");
        }
        let binding = out["binding"].as_str().ok_or("stale")?;
        if binding.len() != 64
            || !binding
                .as_bytes()
                .iter()
                .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase())
            || self.binding.as_deref().is_some_and(|v| v != binding)
        {
            return Err("stale");
        }
        let name = |k: &str| {
            if out[k].is_null() {
                Some("")
            } else {
                out[k].as_str()
            }
        };
        let request = name("request_model").ok_or("model_changed")?;
        let reported = name("reported_model").ok_or("model_changed")?;
        if (!request.is_empty() && request != model)
            || reported.len() > 128
            || self.reported.as_deref().is_some_and(|v| v != reported)
        {
            return Err("model_changed");
        }
        let mut seq = parse_numbers(text.unwrap_or(""));
        seq.truncate(q.expected_count);
        if seq.len() < min_required_numbers(q.expected_count) {
            return Err("too_short");
        }
        for prev in &self.samples {
            let prev_exp = prev["expected_count"].as_u64().unwrap_or(0) as usize;
            let mut prev_seq = parse_numbers(prev["text"].as_str().unwrap_or(""));
            prev_seq.truncate(prev_exp);
            let n = seq.len().min(prev_seq.len());
            if seq[..n] == prev_seq[..n] {
                return Err("duplicate");
            }
        }
        self.accept(slot, model, out)
    }

    pub(super) async fn sample(
        &mut self,
        port: &dyn ReviewPort,
        id: &str,
        model: &str,
        review: &mut Review,
    ) -> bool {
        loop {
            let args = self.request(model);
            review.requests += 1;
            let result = match tokio::time::timeout(
                Duration::from_secs(370),
                port.fingerprint(id, &args),
            )
            .await
            {
                Ok(out) => self.accept_checked(id, model, out),
                Err(_) => Err("timeout"),
            };
            match result {
                Ok(()) => return true,
                Err(code)
                    if is_retryable_sample_error(code)
                        && review.requests + (3 - self.samples.len()) <= MAX_COMBINED_REQUESTS =>
                {
                    continue;
                }
                Err(code) => {
                    review.cancel(code);
                    return false;
                }
            }
        }
    }

    pub(crate) fn complete(&self) -> bool {
        self.samples.len() == 3
    }
    pub(crate) fn reported_model(&self) -> Option<&str> {
        self.reported.as_deref().filter(|s| !s.is_empty())
    }
    pub(crate) async fn score_raw(self, model: &str) -> Value {
        if self.samples.len() != 3 {
            return empty("incomplete");
        }
        worker(json!({"model": model, "samples": self.samples}))
            .await
            .unwrap_or_default()
    }
    pub(super) async fn finish(self, model: &str, review: &mut Review) {
        if self.samples.len() != 3 {
            review.cancel("incomplete");
            return;
        }
        let score = worker(json!({"model":model,"samples":self.samples}))
            .await
            .unwrap_or_default();
        let (verdict, evidence) = classify(model, &score);
        review.verdict = verdict;
        review.fingerprint = Some(evidence);
    }
}

pub(super) fn empty(code: &'static str) -> Value {
    json!({"bank":BANK,"candidates":SIZE,"valid":0,"code":code})
}

// Persist only allowlisted fields from the fixed local reference bank. The
// confidence describes a closed set, not a server-supplied routing identifier.
pub(crate) fn model_meta(id: &str) -> Option<(String, String)> {
    static MODELS: OnceLock<HashMap<String, (String, String)>> = OnceLock::new();
    let map = MODELS.get_or_init(|| {
        let mut out = HashMap::new();
        let bank = include_str!("../../../../../web/vendor/dubias/bank.json");
        if let Ok(v) = serde_json::from_str::<Value>(bank) {
            if let Some(rows) = v["models"].as_array() {
                if rows.len() == SIZE as usize {
                    for r in rows {
                        if let Some(mid) = r["id"].as_str() {
                            let display = r["display_name"].as_str().unwrap_or(mid).to_owned();
                            let family = r["family_name"]
                                .as_str()
                                .or_else(|| r["family"].as_str())
                                .unwrap_or("")
                                .to_owned();
                            out.insert(mid.to_owned(), (display, family));
                        }
                    }
                }
            }
        }
        out
    });
    map.get(id).cloned()
}

pub(crate) fn known_model(id: &str) -> bool {
    model_meta(id).is_some()
}

fn classify(model: &str, score: &Value) -> (Verdict, Value) {
    let invalid = || (Verdict::Inconclusive, empty("scorer_unavailable"));
    if score["bank"] != BANK || score["candidates"] != SIZE {
        return invalid();
    }
    let Some(valid @ 0..=3) = score["valid"].as_u64() else {
        return invalid();
    };
    match score["code"].as_str() {
        Some(code @ ("duplicate" | "too_short" | "no_ranking" | "uncalibrated")) => {
            return (
                Verdict::Inconclusive,
                json!({"bank":BANK,"candidates":SIZE,"code":code,"valid":valid}),
            );
        }
        Some("ranked") if valid == 3 => (),
        _ => return invalid(),
    }
    let (Some(top), Some(p), Some(rank @ 1..=SIZE), Some(target_p)) = (
        score["prediction"].as_str(),
        score["confidence"].as_f64(),
        score["target_rank"].as_u64(),
        score["target_probability"].as_f64(),
    ) else {
        return invalid();
    };
    if !known_model(top)
        || !known_model(model)
        || !model.starts_with("gpt-")
        || !(0.0..=1.0).contains(&p)
        || !(0.0..=p).contains(&target_p)
        || (top == model) != (rank == 1)
        || (rank == 1 && (p - target_p).abs() > 1e-6)
        || (rank > 1 && p + target_p > 1.000001)
    {
        return invalid();
    }
    let (verdict, code) = if p < CONFIDENCE {
        (Verdict::Inconclusive, "low_confidence")
    } else if top == model {
        (Verdict::Pass, "match")
    } else if top.starts_with("gpt-") {
        (Verdict::Failed, "mismatch")
    } else {
        (Verdict::Inconclusive, "other_family")
    };
    let display_name = model_meta(top).map(|(d, _)| d).unwrap_or_else(|| top.to_owned());
    (
        verdict,
        json!({"bank":BANK,"candidates":SIZE,"code":code,"valid":3,"prediction":top,
        "display_name":display_name,"confidence":p,"target_rank":rank,"target_probability":target_p}),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    fn ready() -> Value {
        json!({"bank":BANK,"candidates":SIZE,"code":"ready", "challenges":
            ([293,311,330].map(|n|json!({"expected_count":n,"prompt":format!("ask {n}")})))})
    }
    fn response(round: &Round) -> Value {
        json!({"ok":true,"round":round.id,"vm_id":"slot","model":DEFAULT_MODEL,"status":200,
            "text":"fixture-only-private-answer","binding":"a".repeat(64),"stop_reason":"completed"})
    }
    fn ranked() -> Value {
        json!({"code":"ranked","candidates":SIZE,"bank":BANK,"valid":3,
            "prediction":DEFAULT_MODEL,"confidence":0.95,"target_rank":1,"target_probability":0.95})
    }
    #[test]
    fn dubias_preflight_rejects_missing_drifted_and_repeated_questions() {
        assert!(Round::from_ready(ready()).is_some());
        for (key, bad) in [
            ("bank", json!("old")),
            ("candidates", json!(88)),
            ("challenges", json!([])),
            ("code", json!("unsupported")),
        ] {
            let mut v = ready();
            v[key] = bad;
            assert!(Round::from_ready(v).is_none());
        }
        for (key, bad) in [
            ("expected_count", json!(293)),
            ("expected_count", json!(290)),
            ("prompt", json!("incorrect")),
            ("arbitrary", json!(true)),
        ] {
            let mut v = ready();
            v["challenges"][1][key] = bad;
            assert!(Round::from_ready(v).is_none());
        }
    }
    #[test]
    fn dubias_only_complete_independent_same_grant_answers() {
        let mut round = Round::from_ready(ready()).unwrap();
        let args = round.request(DEFAULT_MODEL);
        assert!(args["fingerprint"].get("binding").is_none());
        let first = response(&round);
        round.accept("slot", DEFAULT_MODEL, first.clone()).unwrap();
        let second = round.request(DEFAULT_MODEL);
        assert_eq!(second["fingerprint"]["binding"], first["binding"]);
        assert_ne!(args["prompt"], second["prompt"]);
        for (key, bad) in [
            ("round", json!("other")),
            ("vm_id", json!("slot2")),
            ("binding", json!("b".repeat(64))),
            ("binding", json!(null)),
            ("ok", json!(false)),
            ("model", json!("other")),
            ("status", json!(429)),
            ("request_model", json!("other")),
            ("reported_model", json!("different")),
            ("text", json!("")),
            ("text", json!("z".repeat(16385))),
            ("stop_reason", json!("length")),
        ] {
            let mut v = first.clone();
            v[key] = bad;
            assert!(round.accept("slot", DEFAULT_MODEL, v).is_err(), "{key}");
            assert_eq!(round.samples.len(), 1);
        }
        for _ in 0..2 {
            round.accept("slot", DEFAULT_MODEL, first.clone()).unwrap();
        }
        assert!(round.complete());
        assert!(round.accept("slot", DEFAULT_MODEL, first).is_err());
    }
    #[test]
    fn dubias_only_calibrated_strong_gpt_rank_can_affect_dispatch() {
        let mut score = ranked();
        assert_eq!(classify(DEFAULT_MODEL, &score).0, Verdict::Pass);
        score["prediction"] = json!("gpt-6.2-sol");
        score["target_rank"] = json!(3);
        score["target_probability"] = json!(0.01);
        assert_eq!(classify(DEFAULT_MODEL, &score).0, Verdict::Failed);
        for (key, bad) in [
            ("valid", json!(2)),
            ("code", json!("uncalibrated")),
            ("code", json!("duplicate")),
            ("confidence", json!(0.949999)),
            ("confidence", json!(1.001)),
            ("target_rank", json!(1)),
            ("target_probability", json!(0.9)),
            ("target_rank", json!(90)),
            ("prediction", json!("gpt-unverified")),
            ("prediction", json!("claude-haiku-4.5")),
            ("bank", json!("unknown")),
            ("candidates", json!(90)),
        ] {
            let mut v = score.clone();
            v[key] = bad;
            assert_eq!(
                classify(DEFAULT_MODEL, &v).0,
                Verdict::Inconclusive,
                "{key}"
            );
        }
        score["prompt"] = json!("private");
        score["binding"] = json!("private");
        score["text"] = json!("private");
        let mut review = Review::scheduled();
        let (decision, fp) = classify(DEFAULT_MODEL, &score);
        review.fingerprint = Some(fp);
        review.verdict = decision;
        review.requests = 3;
        let mut out = json!({});
        review.describe(&mut out);
        assert!(!out.to_string().contains("private"));
        assert_eq!(out["method"], METHOD);
        assert!(out.get("audio").is_none() && out.get("behavior").is_none());
        review.cancel("stale");
        review.describe(&mut out);
        assert_eq!(out["verdict"], "stale");
        assert!(out["fingerprint"].get("prediction").is_none());
    }

    #[test]
    fn parse_numbers_matches_python_scorer_rules() {
        assert_eq!(min_required_numbers(300), 165);
        assert_eq!(min_required_numbers(292), 161);
        assert_eq!(parse_numbers("1, 0007, 355, 356, 0, 1234, 42"), vec![1, 7, 355, 42]);
        assert_eq!(parse_numbers("1, 2, 3 abc 10 11 12 13"), vec![10, 11, 12, 13]);

        let mut round = Round::from_ready(ready()).unwrap();
        let short_text = (1..=50).map(|n| n.to_string()).collect::<Vec<_>>().join(" ");
        let mut short_resp = response(&round);
        short_resp["text"] = json!(short_text);
        assert_eq!(round.accept_checked("slot", DEFAULT_MODEL, short_resp), Err("too_short"));
        assert_eq!(round.accepted_count(), 0);
        assert!(round.binding.is_none());

        let ok1_text = (1..=293).map(|n| n.to_string()).collect::<Vec<_>>().join(" ");
        let mut ok1 = response(&round);
        ok1["text"] = json!(ok1_text.clone());
        round.accept_checked("slot", DEFAULT_MODEL, ok1).unwrap();
        assert_eq!(round.accepted_count(), 1);

        let mut dup = response(&round);
        dup["text"] = json!(ok1_text);
        assert_eq!(round.accept_checked("slot", DEFAULT_MODEL, dup), Err("duplicate"));
        assert_eq!(round.accepted_count(), 1);

        let mut aborted = json!({"ok": false, "error": {"code": "aborted"}});
        assert_eq!(round.accept_checked("slot", DEFAULT_MODEL, aborted.take()), Err("timeout"));
        let mut ft = json!({"ok": false, "error": {"code": "fingerprint_timeout"}});
        assert_eq!(round.accept_checked("slot", DEFAULT_MODEL, ft.take()), Err("timeout"));
        let mut ov = json!({"ok": false, "error": {"code": "fingerprint_output_overflow"}});
        assert_eq!(round.accept_checked("slot", DEFAULT_MODEL, ov.take()), Err("output_overflow"));
        assert!(is_retryable_sample_error("too_short"));
        assert!(is_retryable_sample_error("timeout"));
        assert!(is_retryable_sample_error("output_overflow"));
        assert!(!is_retryable_sample_error("quota_exhausted"));
    }
}

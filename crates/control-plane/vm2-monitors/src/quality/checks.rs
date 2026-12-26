use super::*;

#[derive(Clone, Copy, PartialEq, Eq, Debug, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum Check {
    Pass,
    Wrong,
    Unsupported,
    Unknown,
    Skipped,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum Verdict {
    Pass,
    Failed,
    Mixed,
    Inconclusive,
    Stale,
}

impl Verdict {
    pub(super) fn pair(audio: Check, behavior: Check) -> Self {
        match (audio, behavior) {
            (Check::Pass, Check::Pass) => Self::Pass,
            (Check::Wrong | Check::Unsupported, Check::Wrong) => Self::Failed,
            (Check::Pass, Check::Wrong) | (Check::Wrong | Check::Unsupported, Check::Pass) => {
                Self::Mixed
            }
            _ => Self::Inconclusive,
        }
    }
    pub(super) fn combine(pair: Self, fp: Self) -> Self {
        if pair == Self::Stale || fp == Self::Stale {
            return Self::Stale;
        }
        match (pair, fp) {
            (Self::Pass, Self::Pass) => Self::Pass,
            (Self::Failed, Self::Failed) => Self::Failed,
            (Self::Pass, Self::Failed) | (Self::Failed, Self::Pass) => Self::Mixed,
            (Self::Failed, Self::Mixed | Self::Inconclusive)
            | (Self::Mixed | Self::Inconclusive, Self::Failed) => Self::Failed,
            (Self::Pass, Self::Mixed | Self::Inconclusive)
            | (Self::Mixed | Self::Inconclusive, Self::Pass) => Self::Inconclusive,
            _ if pair == Self::Mixed => Self::Mixed,
            _ => Self::Inconclusive,
        }
    }
    pub(super) fn detail(self) -> &'static str {
        match self {
            Self::Pass => "音频转写与规则题均通过",
            Self::Failed => "音频与规则题均异常",
            Self::Mixed => "两项结果不一致，保留原调度状态",
            Self::Inconclusive => "未取得两项有效结果，保留原调度状态",
            Self::Stale => "账号、配置或人工决定已变，复核作废",
        }
    }
}

pub(super) struct Challenge {
    pub prompt: String,
    pub audio: Option<Value>,
    answer: String,
}

fn recording(digits: &[u8]) -> Vec<u8> {
    const WORDS: [&[u8]; 10] = [
        include_bytes!("../audio_digits/0.pcm"),
        include_bytes!("../audio_digits/1.pcm"),
        include_bytes!("../audio_digits/2.pcm"),
        include_bytes!("../audio_digits/3.pcm"),
        include_bytes!("../audio_digits/4.pcm"),
        include_bytes!("../audio_digits/5.pcm"),
        include_bytes!("../audio_digits/6.pcm"),
        include_bytes!("../audio_digits/7.pcm"),
        include_bytes!("../audio_digits/8.pcm"),
        include_bytes!("../audio_digits/9.pcm"),
    ];
    let mut buf = build_minimal_wav_bytes();
    for &d in digits {
        buf.extend_from_slice(WORDS[d as usize]);
        buf.resize(buf.len() + 4800, 0); // 150 ms gap, 16 kHz mono s16le
    }
    let n = buf.len() as u32;
    buf[4..8].copy_from_slice(&(n - 8).to_le_bytes());
    buf[40..44].copy_from_slice(&(n - 44).to_le_bytes());
    buf
}

impl Challenge {
    pub(super) fn new(voice: bool) -> Self {
        let nonce = uuid::Uuid::new_v4();
        let bytes = nonce.as_bytes();
        let digits: Vec<u8> = bytes[..5].iter().map(|x| x % 10).collect();
        let raw: String = digits.iter().map(|d| char::from(b'0' + d)).collect();
        if voice {
            let wav = base64::engine::general_purpose::STANDARD.encode(recording(&digits));
            return Self {
                prompt:"Transcribe the five spoken digits in order. Output exactly five ASCII digits, including leading zeros, and nothing else.".into(),
                audio:Some(json!({"type":"input_audio", "audio_url":format!("data:audio/wav;base64,{wav}")})),
                answer:raw,
            };
        }
        let offset = 1 + bytes[5] % 8;
        let answer = digits
            .iter()
            .rev()
            .map(|d| char::from(b'0' + (d + offset) % 10))
            .collect();
        Self {
            prompt: format!(
                "Reverse the string {raw}. Add {offset} to each digit independently modulo 10. Output exactly the five resulting ASCII digits including leading zeros. No tools or explanation."
            ),
            audio: None,
            answer,
        }
    }

    pub(super) fn score(&self, id: &str, model: &str, out: &Value) -> Check {
        if out["vm_id"] != id
            || out["model"] != model
            || out["debug"]["hit_vm"]
                .as_str()
                .is_some_and(|x| !x.is_empty() && x != id)
            || out["debug"]["upstream_model"]
                .as_str()
                .is_some_and(|x| !x.is_empty() && !x.eq_ignore_ascii_case(model))
        {
            return Check::Unknown;
        }
        if out["ok"] != true || !matches!(out["status"].as_u64(), Some(200..=299)) {
            return if self.audio.is_some()
                && matches!(classify_probe_outcome(out), ProbeOutcome::Degraded { .. })
            {
                Check::Unsupported
            } else {
                Check::Unknown
            };
        }
        let got = out["text"].as_str().unwrap_or("").trim();
        if got.len() != 5 || !got.bytes().all(|d| d.is_ascii_digit()) {
            return Check::Unknown;
        }
        if got == self.answer {
            Check::Pass
        } else {
            Check::Wrong
        }
    }
}

#[cfg(test)]
#[test]
fn quality_audio_payload_and_scoring_are_independent() {
    let c = Challenge::new(true);
    let input = c.audio.as_ref().unwrap()["audio_url"].as_str().unwrap();
    let buf = base64::engine::general_purpose::STANDARD
        .decode(input.split_once(',').unwrap().1)
        .unwrap();
    assert_eq!(
        u32::from_le_bytes(buf[4..8].try_into().unwrap()) as usize,
        buf.len() - 8
    );
    assert_eq!(
        u32::from_le_bytes(buf[40..44].try_into().unwrap()) as usize,
        buf.len() - 44
    );
    assert!(buf.len() > 32_000 && buf.len() < 260_000 && !c.prompt.contains(&c.answer));
    let mut out = json!({"vm_id":"a","model":"m","ok":true,"status":200,"text":c.answer});
    assert_eq!(c.score("a", "m", &out), Check::Pass);
    assert_eq!(c.score("b", "m", &out), Check::Unknown);
    out["debug"] = json!({"hit_vm":"b"});
    assert_eq!(c.score("a", "m", &out), Check::Unknown);
    out["debug"] = Value::Null;
    for wrong in ["OK", "", "I can't", "12345.", "123 45", "１２３４５"] {
        out["text"] = json!(wrong);
        assert_eq!(c.score("a", "m", &out), Check::Unknown);
    }
    out["text"] = json!(if c.answer == "12345" {
        "00000"
    } else {
        "12345"
    });
    assert_eq!(c.score("a", "m", &out), Check::Wrong);
    out["ok"] = json!(false);
    out["status"] = json!(400);
    out["error"] = json!({"code":"upstream_audio_rejected"});
    assert_eq!(c.score("a", "m", &out), Check::Unsupported);
    out["status"] = json!(429);
    assert_eq!(c.score("a", "m", &out), Check::Unknown);
}

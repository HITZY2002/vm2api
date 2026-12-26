use super::*;

struct RunGuard<'a>(&'a AtomicBool);
impl Drop for RunGuard<'_> {
    fn drop(&mut self) {
        self.0.store(false, Ordering::Release);
    }
}

struct Pick {
    id: String,
    original: Option<PluginSlotStateRecord>,
    revision: u64,
    history: History,
    reason: Reason,
    samples: Vec<Value>,
}

impl Pick {
    fn initial(&self) -> PluginSlotStateRecord {
        self.original
            .clone()
            .unwrap_or_else(|| PluginSlotStateRecord {
                plugin_id: PLUGIN_ID.into(),
                vm_id: self.id.clone(),
                status: "unknown".into(),
                ..Default::default()
            })
    }
}

fn budget_error() -> PluginRunError {
    PluginRunError::conflict(
        "quality_budget",
        "该槽位过去 24 小时已完成 6 轮降级复核，请等待额度释放后再试。",
    )
}

impl OpenAiDegradedMonitor {
    pub fn with_reviews(mut self, port: Arc<dyn ReviewPort>) -> Self {
        if self.native_only {
            self.reviews = Some(port);
        }
        self
    }
    async fn choose(
        &self,
        port: &dyn ReviewPort,
        cfg: &OpenAiDegradedConfig,
        target: Option<&str>,
        runs: &[PluginRunRecord],
    ) -> Result<Option<Pick>, PluginRunError> {
        let now = self.now_ms();
        let reviews = recent(runs, now);
        let mut slots = self.world.list_openai_slots().await;
        let states = self
            .world
            .load_slot_states()
            .await
            .map_err(PluginRunError::internal)?;
        // Serve the least recently reviewed eligible account. Don't let one noisy slot consume the pool.
        slots.sort_by_key(|s| {
            let newest = reviews
                .iter()
                .filter(|(_, r)| r.vm_id.as_ref() == Some(&s.id))
                .map(|(ts, _)| *ts)
                .max()
                .unwrap_or(0);
            (
                newest,
                states
                    .get(&s.id)
                    .and_then(|r| History::from_record(r).next_review_ms)
                    .unwrap_or(i64::MAX),
            )
        });
        for slot in slots {
            if slot.status != "running"
                || target.is_some_and(|t| slot.id != t)
                || slot.id == "gpt-slot-01"
            {
                continue;
            }
            let prior = states.get(&slot.id);
            if target.is_none() {
                if !slot.schedulable
                    || prior.is_some_and(|s| {
                        s.restricted && !policy::automatic_hold(s) && !policy::manual_pelican_hold(s)
                    })
                {
                    continue;
                }
                let previous: Vec<_> = reviews
                    .iter()
                    .filter(|(_, r)| r.vm_id.as_ref() == Some(&slot.id))
                    .collect();
                if previous.len() >= DAILY_LIMIT
                    || previous.iter().any(|(at, _)| *at > now - WINDOW)
                {
                    continue;
                }
                if let Some(row) = prior.filter(|r| r.restricted) {
                    let h = History::from_record(row);
                    let due = if policy::automatic_hold(row) {
                        h.next_review_ms
                    } else {
                        policy::effective_manual_next_review_ms(row, &h)
                    };
                    if due.is_none_or(|at| at > now) {
                        continue;
                    }
                } else if !cfg.passive_detect_enabled {
                    continue;
                }
            }
            if target.is_some()
                && reviews
                    .iter()
                    .filter(|(_, r)| r.vm_id.as_ref() == Some(&slot.id))
                    .count()
                    >= DAILY_LIMIT
            {
                return Err(budget_error());
            }
            let revision = *self.world.decisions().slot(&slot.id).lock_owned().await;
            let Some(snap) = port.snapshot(&slot.id, &cfg.model).await else {
                continue;
            };
            let row = prior.cloned().unwrap_or_default();
            let Some(history) = History::bound(&row, &snap, &cfg.model) else {
                continue;
            };
            let Some(reason) = history.reason(&row, &snap, cfg, now, target.is_some()) else {
                continue;
            };
            return Ok(Some(Pick {
                id: slot.id,
                original: prior.cloned(),
                revision,
                samples: snap.samples,
                history,
                reason,
            }));
        }
        if target.is_some() {
            return Err(PluginRunError::conflict(
                "quality_unavailable",
                "该槽忙碌、有待回传工具、冷却中、未就绪或授权已变化。未发送请求。",
            ));
        }
        Ok(None)
    }
    async fn current_review(
        &self,
        port: &dyn ReviewPort,
        pick: &Pick,
        cfg: &OpenAiDegradedConfig,
        require_idle: bool,
    ) -> Result<bool, String> {
        let (enabled, current, _) = self.load_effective_record().await?;
        if (pick.reason != Reason::Manual && !enabled)
            || &current != cfg
            || self.world.get_slot_state(&pick.id).await? != pick.original
        {
            return Ok(false);
        }
        Ok(port.snapshot(&pick.id, &cfg.model).await.is_some_and(|s| {
            s.account == pick.history.account
                && s.version == pick.history.version
                && (!require_idle || s.idle)
                && policy::same_evidence(&pick.samples, &s.samples, self.now_ms())
        }))
    }
    async fn conduct_review(
        &self,
        port: &dyn ReviewPort,
        pick: &Pick,
        cfg: &OpenAiDegradedConfig,
        mut round: Option<dubias::Round>,
        review: &mut Review,
    ) -> Result<Verdict, String> {
        let timeout = cfg.timeout_ms.clamp(10_000, 180_000);
        if review.has_pair {
            for index in 0..2 {
                {
                    let guard = self.world.decisions().slot(&pick.id).lock_owned().await;
                    if *guard != pick.revision || !self.current_review(port, pick, cfg, true).await? {
                        return Ok(Verdict::Stale);
                    }
                }
                let check = &mut review.pair[index];
                review.requests += 1;
                let q = checks::Challenge::new(index == 0);
                let request = port.ask(&pick.id, &cfg.model, &q.prompt, q.audio.clone(), timeout);
                *check =
                    match tokio::time::timeout(Duration::from_millis(timeout + 5_000), request).await
                    {
                        Ok(out) => q.score(&pick.id, &cfg.model, &out),
                        Err(_) => Check::Unknown,
                    };
                if *check == Check::Unknown {
                    break;
                }
            }
        }
        let pair_verdict = Verdict::pair(review.pair[0], review.pair[1]);
        if let Some(fp) = round.as_mut() {
            for _ in 0..3 {
                {
                    let guard = self.world.decisions().slot(&pick.id).lock_owned().await;
                    if *guard != pick.revision || !self.current_review(port, pick, cfg, true).await? {
                        return Ok(Verdict::Stale);
                    }
                }
                if !fp.sample(port, &pick.id, &cfg.model, review).await {
                    if review.verdict == Verdict::Stale {
                        return Ok(Verdict::Stale);
                    }
                    break;
                }
            }
        }
        if let Some(fp) = round {
            if fp.complete() {
                fp.finish(&cfg.model, review).await;
            }
            if review.has_pair {
                review.verdict = Verdict::combine(pair_verdict, review.verdict);
            }
        } else {
            review.verdict = pair_verdict;
        }
        let verdict = review.verdict;
        let mut guard = self.world.decisions().slot(&pick.id).lock_owned().await;
        if *guard != pick.revision
            || !self
                .current_review(port, pick, cfg, verdict != Verdict::Inconclusive)
                .await?
        {
            return Ok(Verdict::Stale);
        }
        let mut row = pick.initial();
        let restricted = row.restricted;
        pick.history.clone().record(
            &mut row,
            review.clone(),
            pick.reason,
            cfg.restrict_on_degraded,
            self.now_ms(),
        );
        if !port.persist(&row, pick.original.as_ref()).await? {
            return Ok(Verdict::Stale);
        }
        *guard = guard.wrapping_add(1);
        self.world.on_state_changed();
        if restricted != row.restricted {
            self.world
                .set_degraded_restricted(&pick.id, row.restricted, row.restricted_reason.as_deref())
                .await?;
        }
        Ok(verdict)
    }
    pub(in crate::openai_degraded) async fn run_review(
        &self,
        target: Option<&str>,
    ) -> Result<Option<OpenAiDegradedRunResult>, PluginRunError> {
        let _lock = self
            .run_lock
            .try_lock()
            .map_err(|_| PluginRunError::conflict("plugin_busy", "正在复核，请稍后再试"))?;
        let port = self
            .reviews
            .as_deref()
            .ok_or_else(|| PluginRunError::internal("quality port unavailable"))?;
        let (enabled, cfg, _) = self
            .load_effective_record()
            .await
            .map_err(PluginRunError::internal)?;
        if target.is_none() && !enabled {
            return Ok(None);
        }
        let runs = self
            .world
            .list_runs(512)
            .await
            .map_err(PluginRunError::internal)?;
        let Some(pick) = self.choose(port, &cfg, target, &runs).await? else {
            return Ok(None);
        };
        self.running.store(true, Ordering::Release);
        let _flag = RunGuard(&self.running);
        // Validate the pinned scorer and reference data before charging a round (both scheduled and manual).
        let use_dubias = cfg.model.starts_with("gpt-") && dubias::known_model(&cfg.model);
        let round = if use_dubias {
            let prepared = dubias::Round::prepare(&cfg.model)
                .await
                .map_err(PluginRunError::internal)?;
            if !self
                .current_review(port, &pick, &cfg, true)
                .await
                .map_err(PluginRunError::internal)?
            {
                return Ok(None);
            }
            Some(prepared)
        } else {
            None
        };
        let mut review = if round.is_some() {
            Review::combined()
        } else {
            [Check::Skipped; 2].into()
        };
        let ts = self.now_iso();
        let mut run = PluginRunRecord {
            id: format!("qrev_{}", uuid::Uuid::new_v4().simple()),
            plugin_id: PLUGIN_ID.into(),
            trigger_kind: if target.is_some() {
                "single"
            } else {
                "scheduled"
            }
            .into(),
            vm_id: Some(pick.id.clone()),
            started_at: ts.clone(),
            finished_at: ts,
            total: 1,
            error_count: 1,
            summary: json!({"pending":true,"reason":pick.reason.label(),"method":if round.is_some(){COMBINED_METHOD}else{"audio-rule"}}),
            ..Default::default()
        };
        if !port.reserve(&run).await.map_err(PluginRunError::internal)? {
            return Err(budget_error());
        }
        let result = self
            .conduct_review(port, &pick, &cfg, round, &mut review)
            .await;
        let verdict = result.as_ref().copied().unwrap_or(Verdict::Stale);
        if verdict == Verdict::Stale {
            review.cancel("stale");
        }
        run.finished_at = self.now_iso();
        run.normal_count = i32::from(verdict == Verdict::Pass);
        run.degraded_count = i32::from(verdict == Verdict::Failed);
        run.error_count = i32::from(result.is_err());
        run.summary = json!({
            "pending":false,"reason":pick.reason.label(),"model":cfg.model,
            "total":1,"normal":run.normal_count,"degraded":run.degraded_count,
            "error":run.error_count,"inconclusive":1-run.normal_count-run.degraded_count-run.error_count,
            "switched_count":0,"switched":[],
        });
        review.describe(&mut run.summary);
        port.finish(&run).await.map_err(PluginRunError::internal)?;
        self.world
            .update_last_run(
                false,
                &stored(&cfg, enabled),
                &run.finished_at,
                &run.summary,
            )
            .await
            .map_err(PluginRunError::internal)?;
        self.world.on_state_changed();
        result.map_err(PluginRunError::internal)?;
        let mut view = run.summary.clone();
        view["vm_id"] = json!(pick.id);
        Ok(Some(OpenAiDegradedRunResult {
            run,
            results: vec![view],
        }))
    }
}

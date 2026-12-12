//! Scheduled server-side auto-finalization for idle open/resumed sessions.
//!
//! Harnesses without a native `SessionEnd` lifecycle hook (`antigravity-cli`,
//! `kiro-cli`, `pool`, `zcode`) — or, when `idle_session_all_agents = true`,
//! sessions on any harness that exited abruptly — leave `ended_at IS NULL`
//! rows in SQLite indefinitely, preventing both deterministic session pages and
//! downstream LLM consolidation / auto-improvement from running. This loop
//! scans on a bounded cadence, skips active and ancient sessions, applies
//! bounded exponential backoff to failing sessions so poison pills cannot
//! starve healthy sessions, and routes each candidate through
//! [`ai_memory_hooks::finalize_idle_session`].

use std::collections::HashMap;
use std::time::Duration;

use ai_memory_core::SessionId;
use ai_memory_hooks::{HookState, IdleFinalizeOutcome, finalize_idle_session};
use anyhow::Result;
use tokio_util::sync::CancellationToken;
use tracing::{info, warn};

use crate::config::IdleSessionFinalizePolicy;

/// Short startup grace delay so the first idle-session scan does not compete
/// with boot migrations and initial client requests.
const STARTUP_DELAY: Duration = Duration::from_secs(60);

/// Maximum failing sessions retained in memory so backoff tracking stays
/// strictly bounded.
const MAX_TRACKED_FAILURES: usize = 64;

/// Hard upper bound on rows requested per scan when over-fetching past tracked
/// failing/backing-off sessions (`MAX_IDLE_SESSIONS_PER_TICK + MAX_TRACKED_FAILURES`).
const MAX_FETCH_LIMIT: usize = 128;

/// Maximum consecutive failure attempts for one `(session_id, last_activity_at)`
/// generation before deferring until new non-`session-end` activity arrives.
const MAX_RETRY_ATTEMPTS: u32 = 3;

/// Exponential backoff delays (in seconds) after consecutive failures for the
/// same activity generation: 5m, 15m, 45m.
const RETRY_BACKOFF_SECS: [u64; 3] = [300, 900, 2_700];

/// Convert seconds to Unix microseconds with saturation at `i64::MAX`.
const fn secs_to_micros(secs: u64) -> i64 {
    let clamped = if secs > (i64::MAX as u64) / 1_000_000 {
        i64::MAX / 1_000_000
    } else {
        secs as i64
    };
    clamped * 1_000_000
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct FailureRecord {
    attempts: u32,
    next_retry_at_micros: i64,
    activity_at_micros: i64,
}

/// Tracks sessions that failed auto-finalization at a specific
/// `last_activity_at` generation using bounded exponential backoff so transient
/// errors recover while poison-pill rows cannot starve healthy sessions behind
/// them in the `last_activity_at ASC` queue.
///
/// A session resets immediately if new non-`session-end` observations advance
/// its `last_activity_at`, and entries older than the active lookback floor are
/// pruned on every tick.
#[derive(Debug, Default)]
pub(crate) struct IdleSessionFailureTracker {
    failures: HashMap<SessionId, FailureRecord>,
}

impl IdleSessionFailureTracker {
    fn prune_before(&mut self, floor_micros: Option<i64>) {
        if let Some(floor) = floor_micros {
            self.failures
                .retain(|_, record| record.activity_at_micros >= floor);
        }
    }

    fn is_deferred(&self, session_id: SessionId, last_activity_at: i64, now_micros: i64) -> bool {
        let Some(record) = self.failures.get(&session_id) else {
            return false;
        };
        if record.activity_at_micros != last_activity_at {
            return false;
        }
        record.attempts >= MAX_RETRY_ATTEMPTS || now_micros < record.next_retry_at_micros
    }

    fn record_failure(
        &mut self,
        session_id: SessionId,
        last_activity_at: i64,
        now_micros: i64,
    ) -> u32 {
        let attempts = match self.failures.get(&session_id) {
            Some(prev) if prev.activity_at_micros == last_activity_at => {
                prev.attempts.saturating_add(1)
            }
            _ => 1,
        };
        if self.failures.len() >= MAX_TRACKED_FAILURES
            && !self.failures.contains_key(&session_id)
            && let Some(oldest_id) = self
                .failures
                .iter()
                .min_by_key(|(_, record)| record.activity_at_micros)
                .map(|(id, _)| *id)
        {
            self.failures.remove(&oldest_id);
        }
        let delay_idx = usize::try_from(attempts.saturating_sub(1))
            .unwrap_or(usize::MAX)
            .min(RETRY_BACKOFF_SECS.len() - 1);
        let next_retry_at_micros =
            now_micros.saturating_add(secs_to_micros(RETRY_BACKOFF_SECS[delay_idx]));
        self.failures.insert(
            session_id,
            FailureRecord {
                attempts,
                next_retry_at_micros,
                activity_at_micros: last_activity_at,
            },
        );
        attempts
    }

    fn clear(&mut self, session_id: SessionId) {
        self.failures.remove(&session_id);
    }

    fn len(&self) -> usize {
        self.failures.len()
    }
}

/// Summary of one idle-session auto-finalization pass.
#[derive(Debug, Default, PartialEq, Eq)]
pub(crate) struct IdleSessionFinalizeOutcome {
    pub finalized: usize,
    pub already_ended: usize,
    pub missing_or_mismatched: usize,
    pub skipped_active: usize,
    pub skipped_failed: usize,
    pub errors: usize,
}

/// Spawn the background idle-session auto-finalization loop when enabled.
pub(crate) fn spawn_idle_session_finalizer(
    policy: Option<IdleSessionFinalizePolicy>,
    hook_state: HookState,
    cancel: CancellationToken,
) -> Option<tokio::task::JoinHandle<()>> {
    let policy = policy?;
    info!(
        interval_secs = policy.interval.as_secs(),
        idle_timeout_secs = policy.idle_timeout_secs,
        max_age_secs = policy.max_age_secs,
        max_per_tick = policy.max_per_tick,
        all_agents = policy.include_native_session_end_agents,
        "idle-session auto-finalizer started"
    );
    Some(tokio::spawn(run_idle_session_finalize_loop(
        hook_state, policy, cancel,
    )))
}

/// Run a single idle-session auto-finalization pass at `now_micros`.
pub(crate) async fn run_idle_session_finalize_tick(
    hook_state: &HookState,
    policy: IdleSessionFinalizePolicy,
    now_micros: i64,
    failures: &mut IdleSessionFailureTracker,
    cancel: &CancellationToken,
) -> Result<IdleSessionFinalizeOutcome> {
    let idle_before_micros = now_micros.saturating_sub(secs_to_micros(policy.idle_timeout_secs));
    let not_older_than_micros = (policy.max_age_secs > 0)
        .then(|| now_micros.saturating_sub(secs_to_micros(policy.max_age_secs)));

    failures.prune_before(not_older_than_micros);

    let fetch_limit = policy
        .max_per_tick
        .saturating_add(failures.len())
        .min(MAX_FETCH_LIMIT);
    let raw_candidates = hook_state
        .reader
        .list_idle_sessions_to_finalize(
            idle_before_micros,
            not_older_than_micros,
            policy.include_native_session_end_agents,
            fetch_limit,
        )
        .await?;

    let mut outcome = IdleSessionFinalizeOutcome::default();
    let mut attempted = 0usize;

    for candidate in raw_candidates {
        if cancel.is_cancelled() || attempted >= policy.max_per_tick {
            break;
        }
        if failures.is_deferred(candidate.session_id, candidate.last_activity_at, now_micros) {
            outcome.skipped_failed += 1;
            continue;
        }
        attempted += 1;

        match finalize_idle_session(hook_state, &candidate, idle_before_micros).await {
            Ok(IdleFinalizeOutcome::Finalized) => {
                outcome.finalized += 1;
                failures.clear(candidate.session_id);
            }
            Ok(IdleFinalizeOutcome::AlreadyEnded) => {
                outcome.already_ended += 1;
                failures.clear(candidate.session_id);
            }
            Ok(IdleFinalizeOutcome::MissingOrMismatched) => {
                outcome.missing_or_mismatched += 1;
                failures.clear(candidate.session_id);
            }
            Ok(IdleFinalizeOutcome::StillActive) => {
                outcome.skipped_active += 1;
                failures.clear(candidate.session_id);
            }
            Err(error) => {
                outcome.errors += 1;
                let attempts = failures.record_failure(
                    candidate.session_id,
                    candidate.last_activity_at,
                    now_micros,
                );
                warn!(
                    session = %candidate.session_id,
                    agent = %candidate.agent_kind.as_str(),
                    workspace = %candidate.workspace_id,
                    project = %candidate.project_id,
                    attempts,
                    max_attempts = MAX_RETRY_ATTEMPTS,
                    %error,
                    "idle-session auto-finalization failed; backing off"
                );
            }
        }
    }
    Ok(outcome)
}

async fn run_idle_session_finalize_loop(
    hook_state: HookState,
    policy: IdleSessionFinalizePolicy,
    cancel: CancellationToken,
) {
    tokio::select! {
        () = cancel.cancelled() => return,
        () = tokio::time::sleep(STARTUP_DELAY) => {}
    }
    let mut failures = IdleSessionFailureTracker::default();
    loop {
        if cancel.is_cancelled() {
            return;
        }
        let started = std::time::Instant::now();
        let now_micros = jiff::Timestamp::now().as_microsecond();
        match run_idle_session_finalize_tick(
            &hook_state,
            policy,
            now_micros,
            &mut failures,
            &cancel,
        )
        .await
        {
            Ok(outcome) if outcome != IdleSessionFinalizeOutcome::default() => {
                info!(
                    finalized = outcome.finalized,
                    already_ended = outcome.already_ended,
                    missing_or_mismatched = outcome.missing_or_mismatched,
                    skipped_active = outcome.skipped_active,
                    skipped_failed = outcome.skipped_failed,
                    errors = outcome.errors,
                    elapsed_ms = started.elapsed().as_millis(),
                    "scheduled idle-session auto-finalization completed"
                );
            }
            Ok(_) => {}
            Err(error) => {
                warn!(%error, "scheduled idle-session auto-finalization tick failed");
            }
        }
        tokio::select! {
            () = cancel.cancelled() => return,
            () = tokio::time::sleep(policy.interval) => {}
        }
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use ai_memory_core::{
        ActiveProject, AgentKind, AutoHandoff, HandoffAcceptance, HandoffState, IngestMetrics,
        MidSessionRouting, NewHandoff, NewObservation, NewSession, ObservationKind, OwnerFilter,
        PagePath, ProjectId, Sanitized, Sanitizer, SessionId, WorkspaceId,
    };
    use ai_memory_hooks::{
        DEFAULT_HOOK_INGEST_MAX_IN_FLIGHT, HookState, IngestGates, IngestRateLimiter,
        ProjectCacheStore, SubagentSessionSet,
    };
    use ai_memory_store::{IdleSessionCandidate, Store};
    use ai_memory_wiki::Wiki;
    use tempfile::TempDir;

    use super::*;

    async fn setup_fixture() -> (TempDir, Store, Wiki, WorkspaceId, ProjectId, HookState) {
        let tmp = TempDir::new().unwrap();
        let store = Store::open(tmp.path()).unwrap();
        let wiki = Wiki::new(tmp.path(), store.writer.clone())
            .unwrap()
            .with_store_reader(store.reader.clone());
        let ws = store
            .writer
            .get_or_create_workspace("default")
            .await
            .unwrap();
        let proj = store
            .writer
            .get_or_create_project(ws, "showmaker-runtime", None)
            .await
            .unwrap();
        let hook_state = HookState {
            ingest_metrics: Arc::new(IngestMetrics::default()),
            workspace_id: ws,
            project_id: proj,
            writer: store.writer.clone(),
            reader: store.reader.clone(),
            wiki: wiki.clone(),
            consolidator: None,
            sanitizer: Sanitizer::default(),
            project_cache: Arc::new(tokio::sync::Mutex::new(ProjectCacheStore::default())),
            active_project: ActiveProject::new(),
            ingest_semaphore: Arc::new(tokio::sync::Semaphore::new(
                DEFAULT_HOOK_INGEST_MAX_IN_FLIGHT,
            )),
            ingest_gates: IngestGates::default(),
            consolidate_on_session_end: false,
            session_consolidation_notify: None,
            capture_assistant_enabled: false,
            per_user_slots: false,
            subagent_sessions: Arc::new(tokio::sync::Mutex::new(SubagentSessionSet::default())),
            ingest_rate: Arc::new(tokio::sync::Mutex::new(IngestRateLimiter::new(0.0, 1.0))),
            home_dir: None,
            trusted_proxy_identity: false,
            mid_session_routing: MidSessionRouting::Sticky,
            auto_handoff: AutoHandoff::Off,
        };
        (tmp, store, wiki, ws, proj, hook_state)
    }

    fn default_policy() -> IdleSessionFinalizePolicy {
        IdleSessionFinalizePolicy {
            interval: Duration::from_secs(900),
            idle_timeout_secs: 7_200,
            max_age_secs: 259_200,
            max_per_tick: 4,
            include_native_session_end_agents: false,
        }
    }

    async fn seed_session_with(
        store: &Store,
        ws: WorkspaceId,
        proj: ProjectId,
        agent_kind: AgentKind,
        actor_user: Option<&str>,
        kind: ObservationKind,
        body: &str,
    ) -> SessionId {
        let sid = SessionId::new();
        store
            .writer
            .begin_session(NewSession {
                id: sid,
                workspace_id: ws,
                project_id: proj,
                agent_kind,
                cwd: None,
                actor_user: actor_user.map(str::to_owned),
            })
            .await
            .unwrap();
        store
            .writer
            .insert_observation(Sanitized::new(
                NewObservation {
                    session_id: sid,
                    workspace_id: ws,
                    project_id: proj,
                    kind,
                    extension: None,
                    source_event: None,
                    title: kind.as_str().into(),
                    body: body.into(),
                    importance: 5,
                },
                &Sanitizer::default(),
            ))
            .await
            .unwrap();
        sid
    }

    async fn seed_session(
        store: &Store,
        ws: WorkspaceId,
        proj: ProjectId,
        kind: ObservationKind,
        body: &str,
    ) -> SessionId {
        seed_session_with(store, ws, proj, AgentKind::AntigravityCli, None, kind, body).await
    }

    #[tokio::test]
    async fn finalizes_substantive_and_ephemeral_skips_active_ancient_late_stop_and_refinalizes_resumed()
     {
        let (_tmp, store, _wiki, ws, proj, hook_state) = setup_fixture().await;
        let policy = default_policy();
        let cancel = CancellationToken::new();
        let mut failures = IdleSessionFailureTracker::default();

        let substantive = seed_session(
            &store,
            ws,
            proj,
            ObservationKind::UserPrompt,
            "Investigate idle session finalization",
        )
        .await;
        let ephemeral = seed_session(&store, ws, proj, ObservationKind::SessionStart, "").await;

        let now = jiff::Timestamp::now().as_microsecond();

        // Still active (within 2h timeout): untouched.
        let active_tick = run_idle_session_finalize_tick(
            &hook_state,
            policy,
            now + 60_000_000,
            &mut failures,
            &cancel,
        )
        .await
        .unwrap();
        assert_eq!(active_tick.finalized, 0);

        // Beyond max_age_secs (10 days later): skipped to prevent backlog bursts.
        let ancient_tick = run_idle_session_finalize_tick(
            &hook_state,
            policy,
            now + secs_to_micros(10 * 86_400),
            &mut failures,
            &cancel,
        )
        .await
        .unwrap();
        assert_eq!(ancient_tick.finalized, 0);

        // 3 hours later: both finalize; substantive gets a page, ephemeral does not.
        let three_hours_later = now + secs_to_micros(3 * 3_600);
        let outcome = run_idle_session_finalize_tick(
            &hook_state,
            policy,
            three_hours_later,
            &mut failures,
            &cancel,
        )
        .await
        .unwrap();
        assert_eq!(outcome.finalized, 2);
        assert_eq!(outcome.errors, 0);

        assert!(
            store
                .reader
                .page_meta_by_path(&format!("sessions/{substantive}.md"))
                .await
                .unwrap()
                .is_some(),
            "substantive idle session must synthesize a session page"
        );
        assert!(
            store
                .reader
                .page_meta_by_path(&format!("sessions/{ephemeral}.md"))
                .await
                .unwrap()
                .is_none(),
            "ephemeral idle session must close without a session page"
        );
        assert!(
            store
                .reader
                .open_sessions_for_scope_agent(
                    ws,
                    proj,
                    AgentKind::AntigravityCli,
                    OwnerFilter::Any,
                    None,
                )
                .await
                .unwrap()
                .is_empty()
        );

        // Next tick is an idempotent no-op.
        let second_tick = run_idle_session_finalize_tick(
            &hook_state,
            policy,
            three_hours_later + 60_000_000,
            &mut failures,
            &cancel,
        )
        .await
        .unwrap();
        assert_eq!(second_tick, IdleSessionFinalizeOutcome::default());

        // A late non-substantive Stop arriving after finalization must NOT
        // trigger a redundant re-finalization pass.
        store
            .writer
            .insert_observation(Sanitized::new(
                NewObservation {
                    session_id: substantive,
                    workspace_id: ws,
                    project_id: proj,
                    kind: ObservationKind::Stop,
                    extension: None,
                    source_event: None,
                    title: "late stop".into(),
                    body: String::new(),
                    importance: 2,
                },
                &Sanitizer::default(),
            ))
            .await
            .unwrap();
        let after_late_stop = jiff::Timestamp::now().as_microsecond() + secs_to_micros(3 * 3_600);
        let late_stop_tick = run_idle_session_finalize_tick(
            &hook_state,
            policy,
            after_late_stop,
            &mut failures,
            &cancel,
        )
        .await
        .unwrap();
        assert_eq!(
            late_stop_tick,
            IdleSessionFinalizeOutcome::default(),
            "late Stop alone must not re-finalize an already-ended session"
        );

        // Resuming the finalized session with substantive work re-finalizes once idle again.
        store
            .writer
            .insert_observation(Sanitized::new(
                NewObservation {
                    session_id: substantive,
                    workspace_id: ws,
                    project_id: proj,
                    kind: ObservationKind::UserPrompt,
                    extension: None,
                    source_event: None,
                    title: "resumed follow-up".into(),
                    body: "Second turn after idle finalization".into(),
                    importance: 5,
                },
                &Sanitizer::default(),
            ))
            .await
            .unwrap();
        let after_resume = jiff::Timestamp::now().as_microsecond() + secs_to_micros(3 * 3_600);
        let reend_tick = run_idle_session_finalize_tick(
            &hook_state,
            policy,
            after_resume,
            &mut failures,
            &cancel,
        )
        .await
        .unwrap();
        assert_eq!(reend_tick.finalized, 1);
        assert_eq!(reend_tick.errors, 0);

        let third_tick = run_idle_session_finalize_tick(
            &hook_state,
            policy,
            after_resume + 60_000_000,
            &mut failures,
            &cancel,
        )
        .await
        .unwrap();
        assert_eq!(third_tick, IdleSessionFinalizeOutcome::default());
    }

    #[tokio::test]
    async fn scopes_default_to_non_native_session_end_agents_and_honors_opt_in() {
        let (_tmp, store, _wiki, ws, proj, hook_state) = setup_fixture().await;
        let cancel = CancellationToken::new();
        let mut failures = IdleSessionFailureTracker::default();

        let agy = seed_session_with(
            &store,
            ws,
            proj,
            AgentKind::AntigravityCli,
            None,
            ObservationKind::UserPrompt,
            "antigravity work",
        )
        .await;
        let claude = seed_session_with(
            &store,
            ws,
            proj,
            AgentKind::ClaudeCode,
            None,
            ObservationKind::UserPrompt,
            "long-lived claude session",
        )
        .await;

        let future = jiff::Timestamp::now().as_microsecond() + secs_to_micros(3 * 3_600);
        let default_tick = run_idle_session_finalize_tick(
            &hook_state,
            default_policy(),
            future,
            &mut failures,
            &cancel,
        )
        .await
        .unwrap();
        assert_eq!(default_tick.finalized, 1);
        assert!(
            store
                .reader
                .page_meta_by_path(&format!("sessions/{agy}.md"))
                .await
                .unwrap()
                .is_some()
        );
        assert!(
            store
                .reader
                .page_meta_by_path(&format!("sessions/{claude}.md"))
                .await
                .unwrap()
                .is_none(),
            "native SessionEnd harness must remain open under default policy"
        );

        let opt_in_policy = IdleSessionFinalizePolicy {
            include_native_session_end_agents: true,
            ..default_policy()
        };
        let opt_in_tick = run_idle_session_finalize_tick(
            &hook_state,
            opt_in_policy,
            future,
            &mut failures,
            &cancel,
        )
        .await
        .unwrap();
        assert_eq!(opt_in_tick.finalized, 1);
        assert!(
            store
                .reader
                .page_meta_by_path(&format!("sessions/{claude}.md"))
                .await
                .unwrap()
                .is_some()
        );
    }

    #[tokio::test]
    async fn retries_transient_failure_with_backoff_caps_persistent_failure_and_resumes_post_admission_key()
     {
        let (_tmp, store, wiki, ws, proj, hook_state) = setup_fixture().await;
        let policy = IdleSessionFinalizePolicy {
            max_per_tick: 2,
            ..default_policy()
        };
        let cancel = CancellationToken::new();
        let mut failures = IdleSessionFailureTracker::default();

        // 1. Transient post-admission failure: place a directory at
        //    `sessions/<transient>.md` so `admit_idle_session_end` commits once
        //    and `wiki.write_page` fails with EISDIR. The healthy session behind
        //    it must still finalize, backoff must defer immediate re-attempts,
        //    and removing the blocker must resume cleanly via `ResumePending`
        //    with zero duplicate synthetic `SessionEnd` observations (M1).
        let transient =
            seed_session(&store, ws, proj, ObservationKind::UserPrompt, "transient").await;
        let healthy = seed_session(&store, ws, proj, ObservationKind::UserPrompt, "healthy").await;
        let transient_blocker = wiki.abs_path(
            ws,
            proj,
            &PagePath::new(format!("sessions/{transient}.md")).unwrap(),
        );
        std::fs::create_dir_all(&transient_blocker).unwrap();

        let t0 = jiff::Timestamp::now().as_microsecond() + secs_to_micros(3 * 3_600);
        let tick1 = run_idle_session_finalize_tick(&hook_state, policy, t0, &mut failures, &cancel)
            .await
            .unwrap();
        assert_eq!(tick1.errors, 1);
        assert_eq!(
            tick1.finalized, 1,
            "healthy session behind failing row must still finalize"
        );
        assert!(
            store
                .reader
                .page_meta_by_path(&format!("sessions/{healthy}.md"))
                .await
                .unwrap()
                .is_some()
        );

        // Within the 5-minute backoff window: deferred without re-erroring.
        let tick2 = run_idle_session_finalize_tick(
            &hook_state,
            policy,
            t0 + secs_to_micros(120),
            &mut failures,
            &cancel,
        )
        .await
        .unwrap();
        assert_eq!(tick2.skipped_failed, 1);
        assert_eq!(tick2.errors, 0);

        // Clear the transient fault and advance past the 5-minute backoff.
        std::fs::remove_dir(&transient_blocker).unwrap();
        let tick3 = run_idle_session_finalize_tick(
            &hook_state,
            policy,
            t0 + secs_to_micros(360),
            &mut failures,
            &cancel,
        )
        .await
        .unwrap();
        assert_eq!(
            tick3.finalized, 1,
            "transient post-admission failure must recover once backoff elapses"
        );
        assert_eq!(tick3.errors, 0);
        assert_eq!(failures.len(), 0);
        assert!(
            store
                .reader
                .page_meta_by_path(&format!("sessions/{transient}.md"))
                .await
                .unwrap()
                .is_some()
        );
        let transient_end_obs = store
            .reader
            .observations_for_session(transient)
            .await
            .unwrap()
            .into_iter()
            .filter(|obs| obs.kind == ObservationKind::SessionEnd)
            .count();
        assert_eq!(
            transient_end_obs, 1,
            "resuming a post-admission failure must not duplicate synthetic SessionEnd observations"
        );

        // 2. Persistent post-admission failure stops retrying after
        //    MAX_RETRY_ATTEMPTS (3) and never duplicates SessionEnd rows across
        //    the 3 attempts.
        let poison = seed_session(&store, ws, proj, ObservationKind::UserPrompt, "poison").await;
        let poison_blocker = wiki.abs_path(
            ws,
            proj,
            &PagePath::new(format!("sessions/{poison}.md")).unwrap(),
        );
        std::fs::create_dir_all(&poison_blocker).unwrap();

        let p0 = jiff::Timestamp::now().as_microsecond() + secs_to_micros(3 * 3_600);
        for offset_secs in [0_u64, 360, 1_320] {
            let tick = run_idle_session_finalize_tick(
                &hook_state,
                policy,
                p0 + secs_to_micros(offset_secs),
                &mut failures,
                &cancel,
            )
            .await
            .unwrap();
            assert_eq!(tick.errors, 1);
        }
        let poison_end_obs = store
            .reader
            .observations_for_session(poison)
            .await
            .unwrap()
            .into_iter()
            .filter(|obs| obs.kind == ObservationKind::SessionEnd)
            .count();
        assert_eq!(
            poison_end_obs, 1,
            "repeated post-admission failures must reuse the deterministic ingest_key"
        );

        // Even 2 hours later (past the 45m delay), attempt cap keeps it deferred.
        let capped_tick = run_idle_session_finalize_tick(
            &hook_state,
            policy,
            p0 + secs_to_micros(7_200),
            &mut failures,
            &cancel,
        )
        .await
        .unwrap();
        assert_eq!(capped_tick.skipped_failed, 1);
        assert_eq!(capped_tick.errors, 0);
    }

    struct PanicLlm;

    impl ai_memory_llm::LlmProvider for PanicLlm {
        fn name(&self) -> &'static str {
            "panic-test"
        }

        fn model(&self) -> &str {
            "panic-test"
        }

        fn complete<'life0, 'async_trait>(
            &'life0 self,
            _request: ai_memory_llm::ChatRequest,
        ) -> std::pin::Pin<
            Box<
                dyn std::future::Future<
                        Output = ai_memory_llm::LlmResult<ai_memory_llm::ChatResponse>,
                    > + Send
                    + 'async_trait,
            >,
        >
        where
            'life0: 'async_trait,
            Self: 'async_trait,
        {
            Box::pin(async move {
                panic!(
                    "idle finalization must enqueue consolidation without invoking the LLM inline"
                )
            })
        }

        fn complete_structured_raw<'life0, 'async_trait>(
            &'life0 self,
            _request: ai_memory_llm::ChatRequest,
            _schema: serde_json::Value,
        ) -> std::pin::Pin<
            Box<
                dyn std::future::Future<Output = ai_memory_llm::LlmResult<serde_json::Value>>
                    + Send
                    + 'async_trait,
            >,
        >
        where
            'life0: 'async_trait,
            Self: 'async_trait,
        {
            Box::pin(async move {
                panic!(
                    "idle finalization must enqueue consolidation without invoking the LLM inline"
                )
            })
        }
    }

    #[tokio::test]
    async fn preserves_owner_attribution_enqueues_consolidation_and_keeps_accepted_handoffs_closed()
    {
        let (_tmp, store, wiki, ws, proj, mut hook_state) = setup_fixture().await;
        let notify = Arc::new(tokio::sync::Notify::new());
        hook_state.consolidator = Some(Arc::new(ai_memory_consolidate::Consolidator::new(
            store.reader.clone(),
            store.writer.clone(),
            wiki.clone(),
            Arc::new(PanicLlm),
            ws,
            proj,
        )));
        hook_state.consolidate_on_session_end = true;
        hook_state.session_consolidation_notify = Some(notify);

        // Substantive owned session: must stamp `last_modified_by.username = "alice"`
        // and enqueue a durable `session_consolidation_jobs` row.
        let owned = seed_session_with(
            &store,
            ws,
            proj,
            AgentKind::AntigravityCli,
            Some("user:alice"),
            ObservationKind::UserPrompt,
            "Build feature X",
        )
        .await;

        // Ephemeral session that accepted an open handoff: idle finalization
        // must NOT reopen that handoff (invariant #16).
        let handoff_id = store
            .writer
            .insert_handoff(NewHandoff {
                workspace_id: ws,
                project_id: proj,
                from_agent: AgentKind::ClaudeCode,
                from_session_id: None,
                to_agent: None,
                cwd: None,
                summary: "existing baton".into(),
                open_questions: vec![],
                next_steps: vec!["continue".into()],
                files_touched: vec![],
                owner_user: None,
            })
            .await
            .unwrap();
        let ephemeral = seed_session(&store, ws, proj, ObservationKind::SessionStart, "").await;
        assert!(
            store
                .writer
                .accept_handoff(HandoffAcceptance {
                    handoff_id,
                    workspace_id: ws,
                    project_id: proj,
                    accepting_agent: AgentKind::AntigravityCli,
                    accepting_session: Some(ephemeral),
                    accepting_user: None,
                    owner_filter: OwnerFilter::Any,
                    receiving_cwd: None,
                })
                .await
                .unwrap()
        );

        let future = jiff::Timestamp::now().as_microsecond() + secs_to_micros(3 * 3_600);
        let mut failures = IdleSessionFailureTracker::default();
        let cancel = CancellationToken::new();
        let tick = run_idle_session_finalize_tick(
            &hook_state,
            default_policy(),
            future,
            &mut failures,
            &cancel,
        )
        .await
        .unwrap();
        assert_eq!(tick.finalized, 2);

        let page = wiki
            .read_page(
                ws,
                proj,
                &PagePath::new(format!("sessions/{owned}.md")).unwrap(),
            )
            .unwrap();
        assert_eq!(
            page.frontmatter["last_modified_by"]["username"], "alice",
            "idle-finalized session page must preserve persisted session owner"
        );

        let now = jiff::Timestamp::now().as_microsecond();
        let job = store
            .writer
            .claim_session_consolidation(now + 1_000_000, now - 1_000_000)
            .await
            .unwrap()
            .expect("substantive idle finalization must enqueue consolidation job");
        assert_eq!(job.session_id(), owned);

        let open_handoffs = store
            .reader
            .list_handoffs(ws, proj, Some(HandoffState::Open), OwnerFilter::Any, 10)
            .await
            .unwrap();
        assert!(
            open_handoffs.is_empty(),
            "idle lifecycle-only close must not reopen an accepted handoff"
        );

        // Disabled policy returns None without spawning a task.
        assert!(spawn_idle_session_finalizer(None, hook_state, cancel).is_none());
    }

    #[tokio::test]
    async fn direct_finalize_guards_still_active_and_missing_scope_without_recreating() {
        let (_tmp, store, _wiki, ws, proj, hook_state) = setup_fixture().await;

        // 1. Atomic StillActive guard rejects a session whose activity is newer
        //    than `idle_before_micros`.
        let active = seed_session(&store, ws, proj, ObservationKind::UserPrompt, "live work").await;
        let now = jiff::Timestamp::now().as_microsecond();
        let active_candidate = IdleSessionCandidate {
            session_id: active,
            workspace_id: ws,
            project_id: proj,
            agent_kind: AgentKind::AntigravityCli,
            ended_observation_count: 0,
            last_activity_at: now - secs_to_micros(3 * 3_600),
        };
        let active_result = finalize_idle_session(
            &hook_state,
            &active_candidate,
            now - secs_to_micros(2 * 3_600),
        )
        .await
        .unwrap();
        assert_eq!(active_result, IdleFinalizeOutcome::StillActive);

        // 2. Missing / purged scope fails closed without creating workspace/project rows.
        let missing_candidate = IdleSessionCandidate {
            session_id: SessionId::new(),
            workspace_id: WorkspaceId::new(),
            project_id: ProjectId::new(),
            agent_kind: AgentKind::AntigravityCli,
            ended_observation_count: 0,
            last_activity_at: now,
        };
        let missing_result = finalize_idle_session(&hook_state, &missing_candidate, now)
            .await
            .unwrap();
        assert_eq!(missing_result, IdleFinalizeOutcome::MissingOrMismatched);

        let projects = store.reader.list_all_scopes().await.unwrap();
        assert_eq!(projects.len(), 1);
    }
}

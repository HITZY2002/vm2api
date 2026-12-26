//! A native Responses client can close or immediately submit a tool result on
//! receipt of the terminal frame. Drain the private UDS (including its passive
//! tap), reserve downstream capacity, and publish only after storing the turn.
//! Never wait for EOF on ordinary progress frames or other providers.
use super::{Bytes, BytesMut, DebugResponseCapture, mpsc};
use crate::codex_ws::CancelToken;
use std::time::Duration;
use tokio::time::{Instant, sleep_until};

// The adapter writes EOF immediately after its last event. Bound this handoff
// independently of the (much longer) model and tool execution deadlines.
const EOF_GRACE: Duration = Duration::from_secs(2);

pub(super) struct DecodedDelivery<'a> {
    tx: &'a mpsc::Sender<Bytes>,
    native_responses: bool,
    deadline: Option<Instant>,
    pending: Option<Bytes>,
}

pub(super) struct PendingTerminal<'a> {
    permit: mpsc::Permit<'a, Bytes>,
    bytes: Bytes,
}

impl PendingTerminal<'_> {
    pub(super) fn publish(self, tap: Option<&mut DebugResponseCapture>) {
        if let Some(tap) = tap {
            tap.push_bytes(&self.bytes);
        }
        self.permit.send(self.bytes);
    }
}

impl<'a> DecodedDelivery<'a> {
    pub(super) fn new(
        tx: &'a mpsc::Sender<Bytes>,
        native_app_server: bool,
        record_prev: bool,
        upstream_is_sse: bool,
    ) -> Self {
        Self {
            tx,
            native_responses: native_app_server && record_prev && upstream_is_sse,
            deadline: None,
            pending: None,
        }
    }

    pub(super) fn observe(&mut self, stopped: bool, failed: bool, limited: bool) {
        if self.native_responses && (stopped || failed) && !limited && self.deadline.is_none() {
            self.deadline = Some(Instant::now() + EOF_GRACE);
        }
    }

    pub(super) async fn expired(&self) {
        if let Some(deadline) = self.deadline {
            sleep_until(deadline).await;
        } else {
            std::future::pending::<()>().await;
        }
    }

    pub(super) async fn send(
        &mut self,
        bytes: Bytes,
        tap: Option<&mut DebugResponseCapture>,
    ) -> Result<(), mpsc::error::SendError<Bytes>> {
        if self.deadline.is_none() {
            if let Some(tap) = tap {
                tap.push_bytes(&bytes);
            }
            return self.tx.send(bytes).await;
        }
        // The Responses decoder ignores frames after termination. Normally this
        // is one zero-copy move. Preserve order if EOF flushes encoder residue.
        self.pending = Some(match self.pending.take() {
            Some(first) => {
                let mut joined = BytesMut::with_capacity(first.len() + bytes.len());
                joined.extend_from_slice(&first);
                joined.extend_from_slice(&bytes);
                joined.freeze()
            }
            None => bytes,
        });
        Ok(())
    }

    pub(super) async fn reserve(
        self,
        cancel: Option<&CancelToken>,
        truncated: bool,
        failed: bool,
    ) -> Result<Option<PendingTerminal<'a>>, ()> {
        let Some(bytes) = self.pending else {
            return Ok(None);
        };
        // Never expose a success whose UDS handoff was interrupted. Preserve
        // explicit upstream failures even if the connection then reset.
        if truncated && !failed {
            return Ok(None);
        }
        let permit = tokio::select! {
            biased;
            () = async {
                match cancel {
                    Some(token) => token.cancelled().await,
                    None => std::future::pending().await,
                }
            } => return Err(()),
            result = self.tx.reserve() => result.map_err(|_| ())?,
        };
        Ok(Some(PendingTerminal { permit, bytes }))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::time::timeout;

    const FRAME: Bytes = Bytes::from_static(b"frame");

    #[tokio::test]
    async fn only_native_responses_terminal_waits_for_commit() {
        for (native, prev, sse, stop, error, limited) in [
            (false, true, true, true, false, false),
            (true, false, true, true, false, false),
            (true, true, false, true, false, false),
            (true, true, true, false, false, false),
            (true, true, true, true, false, true),
        ] {
            let (tx, mut rx) = mpsc::channel(1);
            let mut d = DecodedDelivery::new(&tx, native, prev, sse);
            d.observe(stop, error, limited);
            d.send(FRAME, None).await.unwrap();
            assert_eq!(rx.try_recv().unwrap(), FRAME);
            assert!(d.reserve(None, false, error).await.unwrap().is_none());
        }
    }

    #[tokio::test]
    async fn native_progress_flows_before_terminal_and_no_close_race_after_publish() {
        let (tx, mut rx) = mpsc::channel(1);
        let mut d = DecodedDelivery::new(&tx, true, true, true);
        d.send(FRAME, None).await.unwrap();
        assert_eq!(rx.try_recv().unwrap(), FRAME);
        d.observe(true, false, false);
        d.send(Bytes::from_static(b"done"), None).await.unwrap();
        d.send(Bytes::from_static(b"\n"), None).await.unwrap();
        assert!(rx.try_recv().is_err());
        let pending = d.reserve(None, false, false).await.unwrap().unwrap();
        assert!(rx.try_recv().is_err());
        pending.publish(None);
        assert_eq!(rx.try_recv().unwrap(), "done\n");
        drop(rx);
        assert!(tx.is_closed());
    }

    #[tokio::test]
    async fn native_closed_before_publication_is_cancelled() {
        let (tx, rx) = mpsc::channel(1);
        let mut d = DecodedDelivery::new(&tx, true, true, true);
        d.observe(true, false, false);
        d.send(FRAME, None).await.unwrap();
        drop(rx);
        assert!(d.reserve(None, false, false).await.is_err());
    }

    #[tokio::test]
    async fn native_cancel_between_polls_survives_backpressure() {
        let (tx, mut rx) = mpsc::channel(1);
        let token = CancelToken::new();
        tx.send(FRAME).await.unwrap();
        let mut d = DecodedDelivery::new(&tx, true, true, true);
        d.observe(true, false, false);
        d.send(FRAME, None).await.unwrap();
        token.cancel();
        assert!(token.is_cancelled());
        assert!(timeout(Duration::from_secs(1), d.reserve(Some(&token), false, false))
            .await.unwrap().is_err());
        assert_eq!(rx.try_recv().unwrap(), FRAME);
        assert!(rx.try_recv().is_err());
    }

    #[tokio::test]
    async fn native_tail_timeout_cannot_be_extended_or_publish_success() {
        let (tx, mut rx) = mpsc::channel(1);
        let mut d = DecodedDelivery::new(&tx, true, true, true);
        d.observe(true, false, false);
        assert!(d.deadline.is_some());
        d.send(FRAME, None).await.unwrap();
        d.deadline = Some(Instant::now());
        let initial = d.deadline;
        d.observe(true, false, false);
        assert_eq!(d.deadline, initial);
        timeout(Duration::from_secs(1), d.expired()).await.unwrap();
        assert!(d.reserve(None, true, false).await.unwrap().is_none());
        assert!(rx.try_recv().is_err());
    }

    #[tokio::test]
    async fn native_explicit_failure_survives_late_socket_reset() {
        let (tx, mut rx) = mpsc::channel(1);
        let mut d = DecodedDelivery::new(&tx, true, true, true);
        d.observe(false, true, false);
        d.send(FRAME, None).await.unwrap();
        assert!(rx.try_recv().is_err());
        d.reserve(None, true, true).await.unwrap().unwrap().publish(None);
        assert_eq!(rx.try_recv().unwrap(), FRAME);
    }
}

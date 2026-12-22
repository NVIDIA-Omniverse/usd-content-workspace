// SPDX-FileCopyrightText: Copyright 2026 NVIDIA CORPORATION & AFFILIATES
// SPDX-License-Identifier: Apache-2.0
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

use clap::Args;
use std::future::Future;
use std::pin::Pin;
use std::process::ExitCode;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::task::{Context, Poll};
use std::time::Duration;
use tokio::join;
use tokio::sync::watch;
use tokio::task::JoinHandle;
use tokio_stream::{Stream, StreamExt};

/// Timing of the graceful shutdown that starts when the service receives
/// SIGTERM or SIGINT.
#[derive(Args, Clone, Debug)]
pub struct ShutdownArgs {
    /// How long the service keeps accepting connections after a termination
    /// signal, so load balancers and clients stop routing to it first.
    #[arg(
        id = "shutdown-delay",
        long = "shutdown-delay",
        env = "SHUTDOWN_DELAY",
        default_value = "5s",
        value_parser = humantime::parse_duration,
    )]
    pub delay: Duration,

    /// Maximum time to wait for in-flight requests and open connections to
    /// finish once the service stops accepting connections.
    #[arg(
        id = "shutdown-timeout",
        long = "shutdown-timeout",
        env = "SHUTDOWN_TIMEOUT",
        default_value = "15s",
        value_parser = humantime::parse_duration,
    )]
    pub timeout: Duration,
}

/// Shutdown progress shared by the servers and background tasks.
#[derive(Clone, Debug)]
pub struct Shutdown {
    phase: Arc<watch::Sender<Phase>>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
enum Phase {
    Running,
    Terminating,
    Draining,
    Stopped,
}

impl Default for Shutdown {
    fn default() -> Self {
        let (phase, _) = watch::channel(Phase::Running);
        Self {
            phase: Arc::new(phase),
        }
    }
}

impl Shutdown {
    /// Marks the service as terminating: it keeps serving requests but reports
    /// itself as not serving to health checks.
    pub fn terminate(&self) {
        self.advance(Phase::Terminating);
    }

    fn advance(&self, phase: Phase) {
        self.phase.send_if_modified(|current| {
            let advanced = *current < phase;
            if advanced {
                *current = phase;
            }
            advanced
        });
    }

    /// Stops accepting connections and lets the open ones finish.
    pub fn drain(&self) {
        self.advance(Phase::Draining);
    }

    /// Stops waiting for open connections to finish.
    pub fn stop(&self) {
        self.advance(Phase::Stopped);
    }

    /// Resolves once the service is terminating, draining, or stopped.
    pub async fn terminating(&self) {
        self.reached(Phase::Terminating).await;
    }

    async fn reached(&self, phase: Phase) {
        let mut receiver = self.phase.subscribe();
        let _ = receiver.wait_for(|current| *current >= phase).await;
    }

    /// Resolves once the service is draining or stopped.
    pub async fn draining(&self) {
        self.reached(Phase::Draining).await;
    }

    async fn stopped(&self) {
        self.reached(Phase::Stopped).await;
    }
}

/// Waits for the first of `signals`, reports the service as terminating, keeps
/// serving for `delay` so traffic moves to other replicas, and then starts
/// draining. A second signal stops the service without waiting any longer.
pub async fn drain_after_signal(
    mut signals: impl Stream<Item = ()> + Unpin,
    shutdown: Shutdown,
    delay: Duration,
) {
    if signals.next().await.is_none() {
        return;
    }
    tracing::info!(
        "Termination signal received; draining connections in {}",
        humantime::format_duration(delay)
    );
    shutdown.terminate();

    let stop_on_second_signal = async {
        if signals.next().await.is_some() {
            tracing::warn!("Second termination signal received; closing open connections");
            shutdown.stop();
        }
    };
    join!(drain_after(&shutdown, delay), stop_on_second_signal);
}

async fn drain_after(shutdown: &Shutdown, delay: Duration) {
    tokio::select! {
        () = tokio::time::sleep(delay) => {
            tracing::info!("Draining connections");
            shutdown.drain();
        }
        () = shutdown.stopped() => {}
    }
}

/// Yields every SIGTERM and SIGINT the service receives. Yields nothing when
/// the signal handlers cannot be installed.
pub fn termination_signals() -> Pin<Box<dyn Stream<Item = ()> + Send>> {
    match listen_for_termination_signals() {
        Ok(signals) => signals,
        Err(err) => {
            tracing::error!("Failed to listen for termination signals: {}", err);
            Box::pin(tokio_stream::pending())
        }
    }
}

#[cfg(unix)]
fn listen_for_termination_signals() -> std::io::Result<Pin<Box<dyn Stream<Item = ()> + Send>>> {
    use tokio::signal::unix::{signal, SignalKind};
    use tokio_stream::wrappers::SignalStream;

    let terminate = SignalStream::new(signal(SignalKind::terminate())?);
    let interrupt = SignalStream::new(signal(SignalKind::interrupt())?);
    Ok(Box::pin(terminate.merge(interrupt)))
}

#[cfg(windows)]
fn listen_for_termination_signals() -> std::io::Result<Pin<Box<dyn Stream<Item = ()> + Send>>> {
    use tokio_stream::wrappers::CtrlCStream;

    Ok(Box::pin(
        CtrlCStream::new(tokio::signal::windows::ctrl_c()?),
    ))
}

/// Yields the connections of `incoming` until the service starts draining, and
/// then drops `incoming`, so its listener refuses further connections.
pub fn until_draining<S>(incoming: S, shutdown: Shutdown) -> impl Stream<Item = S::Item> + Send
where
    S: Stream + Send + Unpin,
{
    UntilDraining {
        incoming: Some(incoming),
        draining: Box::pin(async move { shutdown.draining().await }),
    }
}

struct UntilDraining<S> {
    incoming: Option<S>,
    draining: Pin<Box<dyn Future<Output = ()> + Send>>,
}

impl<S: Stream + Unpin> Stream for UntilDraining<S> {
    type Item = S::Item;

    fn poll_next(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<S::Item>> {
        let this = self.get_mut();
        if this.incoming.is_some() && this.draining.as_mut().poll(cx).is_ready() {
            this.incoming = None;
        }
        match this.incoming.as_mut() {
            Some(incoming) => Pin::new(incoming).poll_next(cx),
            None => Poll::Ready(None),
        }
    }
}

/// Result of a server task.
pub type ServerResult = Result<(), Box<dyn std::error::Error + Send + Sync>>;

/// Runs the HTTP and gRPC servers until both have stopped, until `timeout` has
/// passed since draining started, or until the service is stopped. The first
/// server to stop drains the service, so a failed server takes the other one
/// down with it. Fails when either server failed.
pub async fn run_servers(
    http: JoinHandle<ServerResult>,
    grpc: JoinHandle<ServerResult>,
    shutdown: &Shutdown,
    timeout: Duration,
) -> ExitCode {
    let failed = AtomicBool::new(false);
    let servers = async {
        join!(
            watch_server("HTTP", http, shutdown, &failed),
            watch_server("gRPC", grpc, shutdown, &failed),
        )
    };
    let drained = match until_drained(servers, shutdown, timeout).await {
        Ok(_) => true,
        Err(Unfinished::TimedOut) => {
            tracing::warn!(
                "Open connections did not finish within {}; closing them",
                humantime::format_duration(timeout)
            );
            false
        }
        Err(Unfinished::Stopped) => false,
    };

    if failed.into_inner() {
        ExitCode::FAILURE
    } else {
        if drained {
            tracing::info!("Shutdown complete");
        }
        ExitCode::SUCCESS
    }
}

async fn watch_server(
    name: &str,
    server: JoinHandle<ServerResult>,
    shutdown: &Shutdown,
    failed: &AtomicBool,
) {
    match server.await {
        Ok(Ok(())) => {}
        Ok(Err(err)) => {
            tracing::error!("{} server failed: {}", name, err);
            failed.store(true, Ordering::Relaxed);
        }
        Err(err) => {
            tracing::error!("{} server task failed: {}", name, err);
            failed.store(true, Ordering::Relaxed);
        }
    }
    shutdown.drain();
}

/// Runs `server` to completion, or until `timeout` has passed since draining
/// started, or until the service is stopped.
async fn until_drained<T>(
    server: impl Future<Output = T>,
    shutdown: &Shutdown,
    timeout: Duration,
) -> Result<T, Unfinished> {
    let deadline = async {
        shutdown.draining().await;
        tokio::select! {
            () = tokio::time::sleep(timeout) => Unfinished::TimedOut,
            () = shutdown.stopped() => Unfinished::Stopped,
        }
    };
    tokio::select! {
        biased;
        output = server => Ok(output),
        unfinished = deadline => Err(unfinished),
    }
}

#[derive(Debug, PartialEq, Eq)]
enum Unfinished {
    TimedOut,
    Stopped,
}

#[cfg(test)]
mod tests {
    use super::*;
    use clap::{CommandFactory, Parser};
    use std::ffi::OsStr;
    use tokio::sync::mpsc;
    use tokio::time::{timeout, Instant};
    use tokio_stream::wrappers::{ReceiverStream, UnboundedReceiverStream};

    #[test]
    fn shutdown_args_default_to_five_and_fifteen_seconds() {
        let args = parse_shutdown_args(&[]).unwrap();

        assert_eq!(args.delay, Duration::from_secs(5));
        assert_eq!(args.timeout, Duration::from_secs(15));
    }

    fn parse_shutdown_args(args: &[&str]) -> Result<ShutdownArgs, clap::Error> {
        let args = std::iter::once("permission-service").chain(args.iter().copied());
        ShutdownCommand::try_parse_from(args).map(|command| command.shutdown)
    }

    #[derive(Parser)]
    struct ShutdownCommand {
        #[command(flatten)]
        shutdown: ShutdownArgs,
    }

    #[test]
    fn shutdown_args_parse_durations_with_units() {
        let args = parse_shutdown_args(&["--shutdown-delay=0s", "--shutdown-timeout=1m"]).unwrap();
        assert_eq!(args.delay, Duration::ZERO);
        assert_eq!(args.timeout, Duration::from_secs(60));

        let args = parse_shutdown_args(&["--shutdown-delay=500ms"]).unwrap();
        assert_eq!(args.delay, Duration::from_millis(500));
    }

    #[test]
    fn shutdown_args_reject_durations_without_unit() {
        assert!(parse_shutdown_args(&["--shutdown-delay=5"]).is_err());
        assert!(parse_shutdown_args(&["--shutdown-timeout=15"]).is_err());
    }

    #[test]
    fn shutdown_args_read_their_environment_variables() {
        let command = ShutdownCommand::command();
        let env = |id: &str| {
            command
                .get_arguments()
                .find(|argument| argument.get_id() == id)
                .and_then(|argument| argument.get_env())
        };

        assert_eq!(env("shutdown-delay"), Some(OsStr::new("SHUTDOWN_DELAY")));
        assert_eq!(
            env("shutdown-timeout"),
            Some(OsStr::new("SHUTDOWN_TIMEOUT"))
        );
    }

    #[tokio::test]
    async fn phases_resolve_in_order() {
        let shutdown = Shutdown::default();
        assert!(!is_resolved(shutdown.terminating()).await);
        assert!(!is_resolved(shutdown.draining()).await);

        shutdown.terminate();
        assert!(is_resolved(shutdown.terminating()).await);
        assert!(!is_resolved(shutdown.draining()).await);

        shutdown.drain();
        assert!(is_resolved(shutdown.terminating()).await);
        assert!(is_resolved(shutdown.draining()).await);
        assert!(!is_resolved(shutdown.stopped()).await);

        shutdown.stop();
        assert!(is_resolved(shutdown.stopped()).await);
    }

    async fn is_resolved(future: impl Future<Output = ()>) -> bool {
        timeout(Duration::ZERO, future).await.is_ok()
    }

    #[tokio::test]
    async fn later_phases_imply_earlier_ones_and_are_not_undone() {
        let shutdown = Shutdown::default();
        shutdown.stop();
        shutdown.drain();
        shutdown.terminate();

        assert!(is_resolved(shutdown.terminating()).await);
        assert!(is_resolved(shutdown.draining()).await);
        assert!(is_resolved(shutdown.stopped()).await);
    }

    #[tokio::test]
    async fn clones_observe_the_same_phase() {
        let shutdown = Shutdown::default();
        let observer = shutdown.clone();
        let waiter = tokio::spawn(async move { observer.draining().await });

        shutdown.drain();

        timeout(LONG, waiter).await.unwrap().unwrap();
    }

    const LONG: Duration = Duration::from_secs(60);

    #[tokio::test(start_paused = true)]
    async fn drain_after_signal_waits_for_signal_and_delay() {
        let shutdown = Shutdown::default();
        let (signals, receiver) = mpsc::unbounded_channel();
        tokio::spawn(drain_after_signal(
            UnboundedReceiverStream::new(receiver),
            shutdown.clone(),
            DELAY,
        ));

        tokio::time::sleep(DELAY * 2).await;
        assert!(!is_resolved(shutdown.terminating()).await);

        signals.send(()).unwrap();
        timeout(TICK, shutdown.terminating()).await.unwrap();

        tokio::time::sleep(DELAY - TICK).await;
        assert!(!is_resolved(shutdown.draining()).await);

        timeout(TICK * 2, shutdown.draining()).await.unwrap();
        assert!(!is_resolved(shutdown.stopped()).await);
    }

    const DELAY: Duration = Duration::from_secs(5);
    const TICK: Duration = Duration::from_millis(10);

    #[tokio::test(start_paused = true)]
    async fn second_signal_during_delay_stops_without_waiting() {
        let shutdown = Shutdown::default();
        let (signals, receiver) = mpsc::unbounded_channel();
        tokio::spawn(drain_after_signal(
            UnboundedReceiverStream::new(receiver),
            shutdown.clone(),
            DELAY,
        ));
        signals.send(()).unwrap();
        timeout(TICK, shutdown.terminating()).await.unwrap();
        let second_signal = Instant::now();

        signals.send(()).unwrap();

        timeout(TICK, shutdown.stopped()).await.unwrap();
        assert!(is_resolved(shutdown.draining()).await);
        assert!(second_signal.elapsed() < DELAY);
    }

    #[tokio::test(start_paused = true)]
    async fn second_signal_while_draining_stops() {
        let shutdown = Shutdown::default();
        let (signals, receiver) = mpsc::unbounded_channel();
        tokio::spawn(drain_after_signal(
            UnboundedReceiverStream::new(receiver),
            shutdown.clone(),
            DELAY,
        ));
        signals.send(()).unwrap();
        timeout(LONG, shutdown.draining()).await.unwrap();
        assert!(!is_resolved(shutdown.stopped()).await);

        signals.send(()).unwrap();

        timeout(TICK, shutdown.stopped()).await.unwrap();
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn termination_signals_yield_sigterm_and_sigint() {
        let mut signals = termination_signals();

        for signal in ["-TERM", "-INT"] {
            let status = std::process::Command::new("kill")
                .args([signal, &std::process::id().to_string()])
                .status()
                .unwrap();
            assert!(status.success());
            timeout(LONG, signals.next()).await.unwrap().unwrap();
        }
    }

    #[tokio::test]
    async fn until_draining_yields_until_draining_and_then_drops_incoming() {
        let shutdown = Shutdown::default();
        let (sender, receiver) = mpsc::channel(1);
        let mut incoming = until_draining(ReceiverStream::new(receiver), shutdown.clone());

        sender.send(1).await.unwrap();
        assert_eq!(next_within_long(&mut incoming).await, Some(1));

        shutdown.drain();

        assert_eq!(next_within_long(&mut incoming).await, None);
        assert!(sender.is_closed());
        assert_eq!(next_within_long(&mut incoming).await, None);
    }

    async fn next_within_long<S: Stream + Unpin>(stream: &mut S) -> Option<S::Item> {
        timeout(LONG, stream.next())
            .await
            .expect("the stream did not yield")
    }

    #[tokio::test]
    async fn until_draining_ends_when_already_draining() {
        let shutdown = Shutdown::default();
        shutdown.drain();
        let (sender, receiver) = mpsc::channel(1);
        sender.send(1).await.unwrap();

        let mut incoming = until_draining(ReceiverStream::new(receiver), shutdown);

        assert_eq!(next_within_long(&mut incoming).await, None);
    }

    #[tokio::test(start_paused = true)]
    async fn run_servers_succeeds_when_both_servers_stop_after_draining() {
        let shutdown = Shutdown::default();
        let http = tokio::spawn(stop_when_draining(shutdown.clone(), Ok(())));
        let grpc = tokio::spawn(stop_when_draining(shutdown.clone(), Ok(())));
        shutdown.drain();

        let exit_code = timeout(LONG, run_servers(http, grpc, &shutdown, TIMEOUT))
            .await
            .expect("run_servers did not return");

        assert_eq!(exit_code, ExitCode::SUCCESS);
    }

    async fn stop_when_draining(shutdown: Shutdown, result: ServerResult) -> ServerResult {
        shutdown.draining().await;
        result
    }

    const TIMEOUT: Duration = Duration::from_secs(15);

    #[tokio::test(start_paused = true)]
    async fn run_servers_drains_and_fails_when_a_server_fails() {
        let shutdown = Shutdown::default();
        let http = tokio::spawn(async { Err("address in use".into()) });
        let grpc = tokio::spawn(stop_when_draining(shutdown.clone(), Ok(())));

        let exit_code = timeout(LONG, run_servers(http, grpc, &shutdown, TIMEOUT))
            .await
            .expect("run_servers did not return");

        assert_eq!(exit_code, ExitCode::FAILURE);
        assert!(is_resolved(shutdown.draining()).await);
    }

    #[tokio::test(start_paused = true)]
    async fn run_servers_fails_when_a_server_fails_and_the_other_does_not_drain() {
        let shutdown = Shutdown::default();
        let http = tokio::spawn(async { Err("address in use".into()) });
        let grpc = tokio::spawn(std::future::pending::<ServerResult>());
        let started = Instant::now();

        let exit_code = timeout(LONG, run_servers(http, grpc, &shutdown, TIMEOUT))
            .await
            .expect("run_servers did not return");

        assert_eq!(exit_code, ExitCode::FAILURE);
        assert_timed_out(started);
    }

    fn assert_timed_out(started: Instant) {
        let elapsed = started.elapsed();
        assert!(
            elapsed >= TIMEOUT && elapsed < TIMEOUT + TICK,
            "{elapsed:?}"
        );
    }

    #[tokio::test(start_paused = true)]
    async fn run_servers_fails_when_a_server_task_panics() {
        let shutdown = Shutdown::default();
        let http = tokio::spawn(async { panic!("server panicked") });
        let grpc = tokio::spawn(stop_when_draining(shutdown.clone(), Ok(())));

        let exit_code = timeout(LONG, run_servers(http, grpc, &shutdown, TIMEOUT))
            .await
            .expect("run_servers did not return");

        assert_eq!(exit_code, ExitCode::FAILURE);
    }

    #[tokio::test(start_paused = true)]
    async fn run_servers_succeeds_when_open_connections_time_out() {
        let shutdown = Shutdown::default();
        let http = tokio::spawn(std::future::pending::<ServerResult>());
        let grpc = tokio::spawn(std::future::pending::<ServerResult>());
        shutdown.drain();
        let started = Instant::now();

        let exit_code = timeout(LONG, run_servers(http, grpc, &shutdown, TIMEOUT))
            .await
            .expect("run_servers did not return");

        assert_eq!(exit_code, ExitCode::SUCCESS);
        assert_timed_out(started);
    }

    #[tokio::test(start_paused = true)]
    async fn run_servers_does_not_time_out_before_draining() {
        let shutdown = Shutdown::default();
        let http = tokio::spawn(std::future::pending::<ServerResult>());
        let grpc = tokio::spawn(std::future::pending::<ServerResult>());

        let result = timeout(TIMEOUT * 4, run_servers(http, grpc, &shutdown, TIMEOUT)).await;

        assert!(result.is_err());
    }

    #[tokio::test(start_paused = true)]
    async fn run_servers_stops_waiting_once_stopped() {
        let shutdown = Shutdown::default();
        let http = tokio::spawn(std::future::pending::<ServerResult>());
        let grpc = tokio::spawn(std::future::pending::<ServerResult>());
        shutdown.stop();
        let started = Instant::now();

        let exit_code = timeout(LONG, run_servers(http, grpc, &shutdown, TIMEOUT))
            .await
            .expect("run_servers did not return");

        assert_eq!(exit_code, ExitCode::SUCCESS);
        assert!(started.elapsed() < TIMEOUT);
    }

    #[tokio::test(start_paused = true)]
    async fn until_drained_lets_server_finish_within_timeout() {
        let shutdown = Shutdown::default();
        shutdown.drain();

        let output = until_drained(
            async {
                tokio::time::sleep(TIMEOUT / 2).await;
                "drained"
            },
            &shutdown,
            TIMEOUT,
        )
        .await;

        assert_eq!(output, Ok("drained"));
    }
}

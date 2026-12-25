# Live Integration Deploy Runbook

Status: credential-gated as of 2026-07-13.

## Preconditions

- `.accounts.env` exists and remains gitignored. Entry points that need a different file take it
  as an explicit argument (preflight's `--accounts-env`, the daemon's `accounts_env` parameter);
  there is no environment override, so every reader resolves the same path.
- Alpaca account blocks `ACC1..3` (Nitro, RamJet, RocketFuel) contain paper endpoints only; IDs werden aus `.accounts.env` aufgeloest, nicht hier dokumentiert.
- Discord signal ingestion was removed (maintainer decision 2026-11-26): stored `discord` deployments are retired and never trade. Discord remains only as the ops-alert webhook (`OPS_ALERT_WEBHOOK_URL`).
- cTrader credentials are demo credentials if the cTrader smoke is run.
- Deployment validity has one entry point, `live_runner/deployment_validation.py::validate_deployment`,
  run by deployment create and account re-point (the viewer API and
  `live_runner/deployments_store.py::create_live_deployment` / `live_runner/deployments_store.py::update_live_deployment_account`),
  the YAML config load and the daemon's stored-row load (see "Deployment validation and quarantine"
  below).
- Trailing stops: live support is per broker (see "Live Trailing Stops" below). Alpaca executes
  `none` and `percent`; cTrader executes `none` only. Any other combination is rejected when the
  deployment is validated and again at signal time, before anything reaches the broker — including
  a mode that only comes from the bot's own config default, which is read from the processor the
  deployment runs.

## Go-Live Criteria (#306)

Before the demo-only block (`_adapter_is_demo`) is ever lifted for real
money, the written bar in [docs/live-go-live-checklist.md](live-go-live-checklist.md)
must be fully checked: the merged safety features verified in paper, ≥ 60
days of paper evidence with daily PnL and drift review, and the staged
operator ramp (one strategy, one account, minimal size — deliberately no
capital cap in code).

## Ops Alert Channel (#304)

The daemon can push alert-worthy log records to a Discord-compatible webhook so an operator is
paged instead of only finding problems in the logs. Implementation: `shared/alerts.py`, installed
by `run_daemon()` at daemon start; importing `live_runner.daemon` does not install the alert sink
(logging file creation and Sentry setup happen explicitly via `initialize_runtime()` in
`run_daemon()`/`main()` - never on the order path, so a logging failure cannot refuse an exit -
not at import; a process that drives the order functions without those entry points, like
`scripts/live_smoke.py`, calls `initialize_runtime()` itself).

Set the variables in the environment the daemon runs with — e.g. exported before start or in the
sourced `.accounts.env` / a systemd `EnvironmentFile`.

- `OPS_ALERT_WEBHOOK_URL` — webhook URL. **Unset disables alerting entirely**; the daemon then
  behaves exactly as before. There is no other configuration needed to turn it on.
- `OPS_ALERT_MAX_PER_MINUTE` (default `12`) — alerts per sliding minute; overflow is dropped and
  the drop count is folded into the next alert that does go out.
- `OPS_ALERT_DEDUP_SECONDS` (default `300`) — alerts with the same dedup key inside this window
  send once. The key is the `data.alert` marker plus the record's `account_id`,
  `deployment_id`, `service_id` and `symbol` when present — so the same marker on a different
  deployment is a different alert, but a changed payload (e.g. new mismatch quantities) under the
  same marker and scope is still suppressed until the window expires. For records without a
  marker the key is logger + level + message template (not the formatted message) plus the same
  scope identifiers.
- `OPS_ALERT_MIN_LEVEL` (default `ERROR`) — minimum level for level-triggered alerts, as a level
  name (`CRITICAL`) or number. Raise it to `CRITICAL` to page only on emergencies; an explicit
  `data.alert` marker still bypasses the floor because it is a deliberate operator alert. An
  invalid value falls back to `ERROR` rather than muting the channel.
- `OPS_ALERT_EVENTS` (unset = everything) — comma-separated allowlist of event classes. An entry
  matches a record's `data.alert` marker (e.g. `exit_ledger_mismatch`) or its logger name; when set,
  only matching records page, so routine errors can be filtered without touching call sites. Logger
  names match the logging hierarchy: `trading.live-runner` also covers
  `trading.live-runner.<child>` but not `trading.live-runnerx`. **Markers and `CRITICAL` records
  always page regardless of the allowlist** — the allowlist exists to filter routine errors, and
  muting those two would hide real emergencies. Note that today all live modules log under the
  single logger `trading.live-runner` (`get_logger("live-runner")`), so a logger-name allowlist can
  only select "the whole live daemon", not one module inside it.
- `OPS_ALERT_IGNORE` (unset = nothing ignored) — comma-separated denylist of fnmatch patterns
  (e.g. `poll failed for *`, `*heartbeat*`) matched against the message template and the rendered
  message. Matching is `fnmatchcase`: case-sensitive, and a pattern cannot itself contain a comma
  (the comma separates entries). A match drops the record even when it is a `data.alert` marker or
  `CRITICAL`, so this is the explicit "this one routine error is noise" switch — a broad pattern
  such as `*failed*` can silently mute the known emergency markers, which is why setting it logs a
  startup warning. Use it to mute a single noisy ERROR without touching call sites; prefer it over
  a broad `OPS_ALERT_EVENTS` allowlist.

The effective filter (min level, allowlist, denylist) is logged once at startup on the
`trading.alerts` logger, and setting `OPS_ALERT_EVENTS` or `OPS_ALERT_IGNORE` additionally logs a
warning — a filter that matches nothing, or a denylist wide enough to mute the emergency markers,
would otherwise leave the channel silently dead or silently mute.

What is alerted: every `ERROR`/`CRITICAL` record (or whatever `OPS_ALERT_MIN_LEVEL` sets), plus
any record carrying `data.alert` (the explicit operator-alert marker, e.g. `exit_ledger_mismatch`)
at any level — `data.alert` markers route even when `LOG_LEVEL` would keep the record out of the
file/console output — then filtered by `OPS_ALERT_IGNORE` and, for routine errors only,
`OPS_ALERT_EVENTS`.

Guarantees: the sink is fire-and-forget on a bounded queue (256 alerts). A full queue or a slow
webhook drops and counts alerts; it can never block or raise into a trading path. A failed send
(e.g. a Discord 429 or 5xx) is counted and logged on the `trading.alerts` logger, not retried — a single
lost alert is accepted for v1 rather than risking a retry storm against a struggling webhook.
The sink's own logger (`trading.alerts`) never pages, so a failing webhook cannot feed alerts
back into the channel.
Payloads are
redacted with the same rules as the JSON log formatter before they leave the process. Only the
live daemon installs the sink today; other entry points are unaffected.

### Failed services, missed heartbeats and fail-closed refusals (#304)

The log-record sink above cannot see a daemon that is dead, hung or crash-looping, and it only pages
on `ERROR` and on explicit markers. The mechanisms below close that gap. The first two are handled locally
with systemd - no external dead-man-switch service - and all of them page through the same webhook
(`OPS_ALERT_WEBHOOK_URL`, read from the `.env` / `.accounts.env` the units already load).

**1. A unit that ends up `failed` pages (`OnFailure=`).** `scripts/setup_services.sh` generates every
platform unit (`trading-backend`, `trading-daemon`, `trading-frontend`) with
`OnFailure=trading-alert@%n.service`. That template unit runs
`scripts/ops/notify_unit_failure.py::main` with the failed unit's name: one alert, sent
synchronously with a timeout through `shared/alerts.py::send_alert_once` (the same sink and Discord
body as the daemon), carrying the unit name, the host name and the allowlisted `systemctl show`
properties `Result`, `ActiveState`, `SubState`, `ExecMainStatus`, `ExecMainCode`, `NRestarts`
(`scripts/ops/notify_unit_failure.py::SHOW_PROPERTIES`). It never reads the unit's environment,
command line or journal, so it cannot leak the database URL, broker credentials or account ids;
the message points the operator at `journalctl -u <unit>` instead. systemd runs `OnFailure=` only
when a unit ends `failed` for good, **not** on each crash that `Restart=always` absorbs. With
`RestartSec=5` systemd's default start limit (5 starts in 10 s) can never be reached, so the
generated units set `StartLimitIntervalSec=600` and `StartLimitBurst=5`
(`START_LIMIT_INTERVAL_SEC` / `START_LIMIT_BURST` in the script): a crash loop that starts the unit
five times in ten minutes ends `failed` with `Result=start-limit-hit` and pages. The unit then **stays
stopped** - that is intended, a restart loop needs a human: fix the cause, then
`systemctl reset-failed trading-daemon.service && systemctl start trading-daemon.service`. The
exit-5 start refusal (`RestartPreventExitStatus=5`) ends `failed` at once and pages the same way. A
daemon that runs longer than the interval between its crashes never trips the limit; each crash
still pages through the daemon's own `ERROR` alert (`Live daemon crashed`). The notifier exits 0
when `OPS_ALERT_WEBHOOK_URL` is unset ("alerting disabled") and 1 when the webhook did not accept the
alert, so a broken channel shows in `systemctl --failed`; the template has no `OnFailure=` of its own,
so a broken webhook cannot loop. **With no webhook configured the start limit is silent:** a crash
loop ends `failed` and stays stopped with nothing pushed (`setup_services.sh` prints a warning at
install time when `OPS_ALERT_WEBHOOK_URL` is not set in `.env` or `.accounts.env`; set it before
enabling the units).

**2. A missed daemon heartbeat pages (dead-man check).** The daemon touches one small file from its
event loop every `DAEMON_HEARTBEAT_INTERVAL_SECONDS` (default 30)
(`shared/heartbeat.py::run_heartbeat_loop`, started in
`live_runner/daemon.py::_run_daemon_locked` and stopped only after the shutdown cleanup, so a
daemon that is still draining keeps beating). The write is atomic
(`shared/heartbeat.py::write_heartbeat`), touches nothing but its own file, and a write failure is
logged once and swallowed - the heartbeat can never change a trading decision or crash the daemon.
A dead process stops beating, and so does an event loop blocked in a synchronous call. The timer
`trading-daemon-heartbeat.timer` runs the oneshot `trading-daemon-heartbeat.service` every minute
(`scripts/ops/check_daemon_heartbeat.py::main`). It compares the file's mtime with
`DAEMON_HEARTBEAT_STALE_SECONDS` (default 300, keep it several intervals wide) and keeps a state
file: it pages `daemon_heartbeat_stale` **once per stale episode** and `daemon_heartbeat_recovered`
once when the beat returns; the state changes only after the alert is delivered, so an undeliverable
page is retried on the next run. A missing or unreadable heartbeat file counts as stale (a daemon that never
started, or a path the daemon and the checker disagree on, must not look healthy). The timer's
first check is `OnBootSec=6min`, longer than the stale threshold: the file left from before a
reboot is hours old, so an earlier check would page "dead" and then "recovered" on every reboot
whose daemon start outlasts it. `DAEMON_HEARTBEAT_INTERVAL_SECONDS` has a floor of 1 second. The path is
`DAEMON_HEARTBEAT_PATH` (default `<DATA_DIR>/daemon.heartbeat`); the state file is
`DAEMON_HEARTBEAT_STATE_PATH` (default `<DATA_DIR>/daemon.heartbeat.alert-state.json`). Limits: the
heartbeat proves the daemon process and its event loop are alive, not that every trading loop is
making progress (a loop that crashes ends the daemon, which is the unit-failure path above; a loop
awaiting a hung broker call is not detected here). A **planned** stop pages too once the threshold
passes: `systemctl stop trading-daemon-heartbeat.timer` for the outage and start it again after the
daemon is back. The checker has no `OnFailure=` (a failing timer-run unit would re-fire it every
minute with no dedup); its own failures (exit 1) show in `systemctl --failed`.

**3. Fail-closed refusals logged at `WARNING` page.** The maintainer decided these must alert
without being promoted to `ERROR`: each site below keeps its `WARNING` level, its message and its
trading decision, and only gains a `data.alert` marker, which routes past the level floor (the
sink's dedup then pages at most once per marker and account/deployment/symbol per
`OPS_ALERT_DEDUP_SECONDS`). Pinned site by site by `tests/test_refusal_alert_markers.py`.

| Marker | Site | Refusal |
| --- | --- | --- |
| `entry_quote_unavailable` | `live_runner/daemon.py::_check_entry_deviation` | no live quote for the deviation gate |
| `entry_quote_unusable` | `live_runner/daemon.py::_check_entry_deviation` | quote is malformed |
| `entry_deviation_gate_rejected` | `live_runner/daemon.py::_check_entry_deviation` | deviation or freshness rule rejected the entry |
| `pending_entry_quote_unavailable` | `live_runner/daemon.py::_check_pending_entry_quote` | no live quote for a resting entry |
| `pending_entry_quote_unusable` | `live_runner/daemon.py::_check_pending_entry_quote` | quote is malformed |
| `pending_entry_quote_stale` | `live_runner/daemon.py::_check_pending_entry_quote` | freshness rule rejected the resting entry |
| `entry_pip_value_unavailable` | `live_runner/daemon.py::_resolve_live_pip_value` | no trusted pip value, sizing fails closed |
| `entry_refused_order_lock_timeout` | `live_runner/daemon.py::_refuse_account_order_lock_timeout` | account order lock not acquired in time |
| `entry_refused_signal_aged_out` | `live_runner/daemon.py::_refuse_signal_aged_out_after_lock` | signal aged out during the lock wait |
| `entry_refused_position_cap` | `live_runner/daemon.py::_prepare_claim_and_submit_signal_locked` | account or deployment position cap full |
| `entry_refused_halt_state_unreadable` | `live_runner/daemon.py::_prepare_claim_and_submit_signal_locked`, `live_runner/daemon.py::_refuse_entry_halted_with_lease` | kill-switch state unreadable (three sites) |
| `entry_refused_loss_breaker_state_unreadable` | `live_runner/daemon.py::_prepare_claim_and_submit_signal_locked`, `live_runner/daemon.py::_claim_and_submit_prepared_signal` | loss-breaker state unreadable or its configuration invalid (the second site marks only the invalid configuration) |
| `risk_refused_missing_stop` | `risk/engine.py::RiskEngine::calculate_position_size` | no stop and fallback stops disabled |
| `internal_entry_direction_unresolvable` | `live_runner/internal_strategy_runner.py::InternalStrategyRunner::_evaluate_symbol` | internal entry skipped, direction unreadable |
| `internal_entry_levels_unreadable` | `live_runner/internal_strategy_runner.py::InternalStrategyRunner::_evaluate_symbol` | internal entry skipped, levels unreadable |

Deliberately **not** marked: a kill-switch or loss-breaker refusal whose state is *readable* (the
operator set that halt, or the breaker already paged its latch; paging every blocked signal is
noise - only an *unreadable* state, which fails closed because it cannot be read, pages); the
generic "signal refused before submission" catch-all in
`live_runner/daemon.py::_prepare_claim_and_submit_signal_locked` (each refusal reaching it already
logged at its origin - a cap refusal at `ERROR` - so a marker there would page twice for one event);
the pre-submit-caps refusals (already `ERROR` with `alert=pre_submit_cap_refusal`); and refusals
that already log once at `ERROR` per episode (the STOPPED shared-account refusals).

**4. A fill far from its expected price pages.** After a fill is stored,
`live_runner/fill_deviation.py::report_fill_deviation` compares it with the expected price:
the signal bar's close for a market order, the submitted level for a resting entry. At
`OPS_ALERT_FILL_DEVIATION_BPS` basis points or more in either direction (default `100`, i.e. 1 %;
`0` turns it off; an unusable value logs a warning and falls back to the default) it logs a `WARNING` with
`alert=fill_price_deviation`. A large gap in our favour pages too, because it can mean a wrong symbol
or price scale. The check cannot change or lose the booking. Not covered: closes the broker makes
itself (a stop or target hit has no price of ours on its ledger row), fills without a usable price,
and a later growth of an already stored fill.

**5. A reconciliation pass that crashes as a whole pages.** While every pass crashes, drift between
ledger and broker is not looked for at all. `live_runner/broker_reconciliation.py::run_broker_reconciliation_loop`
marks that `WARNING` with `alert=broker_reconciliation_iteration_failed`, at most once per
`live_runner/broker_reconciliation.py::ITERATION_FAILED_PAGE_GAP_SECONDS` while the daemon runs (a
restart starts the count again). Drift the passes do find
already pages (see the broker reconciliation section).

**6. An Alpaca pending entry that filled after its expiry pages at daemon start.** Only the
running daemon enforces `pending_entry_expiry_time` on Alpaca, so an entry can fill after it while
the daemon is down. When the daemon connects, `live_runner/late_pending_fills.py::report_late_pending_fill`
compares the broker's fill time with the stored expiry for every fill that reconciliation had to
recover, partial fills included, and logs a `WARNING` with one of these markers:

| Marker | Meaning |
| --- | --- |
| `pending_entry_filled_after_expiry` | the broker's fill time is at or after the expiry |
| `pending_entry_fill_time_unknown` | the fill time or the expiry is missing or unreadable, so the fill may have been late |
| `late_pending_fill_check_failed` | the check itself failed; reconciliation went on and the next daemon start checks again |

The alert names the deployment, symbol, expiry and fill time, and what the entry order shows about
its stop. It closes, cancels and places nothing: decide yourself whether to keep the position. Each
order alerts once (`pending_entry_late_fill_alerted_at` in the signal metadata). The first start
with this check also reports older late fills that reconciliation recovered, so the position may be
closed by then. Fills recovered by a preflight run are reported at the next daemon start, because
preflight has no alert channel. cTrader enforces the expiry at the broker and is not checked.

**Operator steps.** Set `OPS_ALERT_WEBHOOK_URL`, then install and arm the units - this script
writes `/etc/systemd/system` and is never run by tests or CI:

```bash
sudo bash scripts/setup_services.sh                   # writes the units, daemon-reload
sudo systemctl enable --now trading-daemon-heartbeat.timer
sudo systemctl restart trading-daemon.service          # picks up OnFailure= and the heartbeat
sudo systemctl start trading-alert@trading-daemon.service.service   # one test alert (reports the
                                                       # unit's current state, so "Result=success")
```

`OnFailure=` needs no `enable`: it is part of each platform unit. Verify the heartbeat by stopping
the daemon (`systemctl stop trading-daemon.service`): the page arrives within about six minutes
(300 s threshold plus up to a minute of timer cadence), and a recovery page follows once the daemon
is started again.

## Deployment validation and quarantine

`live_runner/deployment_validation.py::validate_deployment` is the single validity check. Every
entry point runs it: deployment create and account re-point (the viewer API delegates to
`live_runner/deployments_store.py::create_live_deployment` and `live_runner/deployments_store.py::update_live_deployment_account`,
which compose the same rule functions (they moved here from `shared.database`,
where `shared` had to avoid importing `live_runner`), the YAML
config load (`live_runner/config_parser.py::parse_live_deployments_config`, used by preflight) and
the daemon's stored-row load (`live_runner/daemon.py::_load_db_accounts_and_deployments`).

A deployment that fails is refused at create, re-point and YAML load with the rule's reason. The
YAML load validates the **whole file**: one invalid deployment — including an `account_id` the
file's own `accounts:` list does not define — refuses the entire config parse and fails the
preflight for every deployment in it, not just the bad one. Migration note: every `account_id` a
deployment references must be declared in the file's own `accounts:` list — a config that relied on
runtime account discovery now fails to parse. (Before G05 an unknown `account_id` was only a
warning there.)

A **stored** row that fails is different: the daemon never drops it. Quarantine keeps it in
`deployment_snapshot`, the STOP/PAUSE enforcement sets and the adapter-retention sets exactly as
before — STOP flattening, strategy exits, trailing amendments, breaker scopes and reconciliation
all keep working for it — and marks it non-dispatchable for **entries** only. The entry gate's
`deployment_quarantine` step refuses each entry signal with the validation reason, recorded like
every other gate refusal. The daemon logs one ERROR with `data.alert`
`deployment_entry_quarantine` per row per reason (not every sync tick); fix the row or retire it
and the quarantine lifts on the next load. A malformed loss-breaker value in `.accounts.env` —
including a *global* `LOSS_BREAKER_*` key — quarantines every deployment for entries the same
way: nothing is disconnected or unloaded, and entries stay refused until the file parses again.

Retired `discord` rows are the one exemption: they are recognised as retired, not invalid, so they
skip `validate_deployment` entirely and keep only the legacy trailing-mode check plus their single
retirement WARNING. That is safe because nothing can dispatch their entries — Discord signal
ingestion was removed — so the settings validators that quarantine entries have nothing to protect.
Their STOP/PAUSE enforcement, exits and reconciliation work like any other row's.

**Unknown settings (#862).** A `settings` key that no live reader knows, such as a mistyped limit, is
refused at every one of these points, and a stored row with one is quarantined: the limit its
operator set would not apply. The reason names the key and the likely spelling. Allowed in a stored
row are only the notes in `live_runner/deployment_settings.py::STORED_NOTE_SETTINGS_KEYS`, for
example `paper_soak`; the create endpoint refuses those too. A new setting needs an entry in
`live_runner/deployment_settings.py::KNOWN_DEPLOYMENT_SETTINGS_KEYS`.

**Signal processor config (#800).** A `signal_config.signal_processor_config` that the deployment's
own signal processor refuses, for example `trailing_percent` together with `trailing_mode: none`, is
refused at create, re-point and YAML load
(`live_runner/deployment_validation.py::validate_deployment_write`). A stored row is not
quarantined for it, because no live order code reads the setting: it can still be paused and
resumed, and the daemon logs one WARNING per row and reason
(`live_runner/daemon.py::_warn_refused_processor_config`). Not quarantined does not mean that it
trades: the internal strategy runner skips every deployment that names a signal processor, with a
valid config too, and reports that as an ERROR
(`live_runner/internal_strategy_runner.py::InternalStrategyRunner.run_once`). Without an explicit `trailing_mode` in the
override, the processor is built to find its default mode, so a refused config quarantines the row
there as before.

## Live Trailing Stops

Per-broker facts (supported modes and timeframes): `shared/broker_facts.py::BROKER_FACTS`,
one `BrokerFacts` per broker; the adapter factories keyed by the same names live in
`live_runner/brokers/__init__.py::BROKERS`. The validation contract stays in
`shared/trailing.py`. Execution: `live_runner/trailing_stops.py`.

| Broker  | `none` | `percent` |
|---------|--------|-----------|
| Alpaca  | yes    | yes       |
| cTrader | yes    | no        |

cTrader `percent` stays off: the adapter deliberately does not declare
`supports_stop_amendment`, so the percent trail and the broker reconciler treat every cTrader
account exactly as before.

`supertrend_flip` was removed (maintainer decision 2026-11-26): the live workflow
(`live_runner/supertrend_flip.py`), its cTrader adapter primitives and its replay half are
gone. A configuration that still names the mode — a `trailing_mode: supertrend_flip` override,
a bot default, or a signal's `trailing_sl_config` — is refused at validation/load/signal time
with a "removed" error; a deployment still carrying the `settings.live_supertrend_flip`
opt-in is refused the same way. There is no path where the mode is silently ignored.

**Where an unsupported mode is rejected**

- Deployment validation: `LiveDeploymentConfig` rejects a `trailing_mode` override no live broker
  executes; `create_live_deployment`, `update_live_deployment_account` (re-point) and the YAML
  parser reject one the deployment's account broker does not execute.
- Deployment validation, bot default: the mode is a setting of the *bot*
  (`signal_bots/<bot>/config.yaml`) and the processor emits it with every signal, so a default that
  the deployment's broker cannot execute is just as fatal. Those three stages build the processor
  the deployment actually runs (bot config merged with the deployment's
  `signal_processor_config`, exactly as the daemon builds it) and ask it for the mode
  (`live_runner/deployment_validation.py::validate_live_deployment_trailing_mode`). A deployment that sets
  the override explicitly is covered by the check above; whether the processor accepts the rest of
  the override is checked when the deployment is written (see "Deployment validation and
  quarantine").
- Signal time: the signal-processor gate and the order-preparation gate both check the mode
  against the adapter that would submit the order (broker table and the adapter's own
  `supports_stop_amendment` flag). A refused signal is not traded; a requested trail is never
  dropped silently.
- Stored rows: a stored deployment that fails validation — a trailing override no live broker
  executes, a processor default one does not, or any other broken rule — is quarantined, not
  dropped (see "Deployment validation and quarantine"): it stays listed and manageable, STOP/PAUSE
  enforcement and exits keep working, and every entry signal it produces is refused by the entry
  gate before it reaches the broker.

**How `percent` is executed (Alpaca)**

- Arithmetic: `RiskEngine.apply_trailing_stop`, applied once per closed bar to the bar close. A
  stop only ever moves in the favourable direction. The broker stop is the computed stop rounded
  to Alpaca's price tick away from the market (down for a long, up for a short), so it is at most one tick
  looser than the computed stop.
- Trigger: each closed bar of the deployment's signal timeframe (`signal_config.timeframe`, else
  the deployment timeframe). The loop wakes every 15 s but only compares timestamps; it reads
  positions, orders and bars (`AlpacaLiveAdapter.get_market_data`) when a bar boundary has passed
  or a retry is due. A bar that is not published yet is re-requested with backoff (15 s doubling
  to 5 min), but only for up to 15 minutes after the boundary (at most one bar): after that the
  feed is treated as closed (night, weekend, holiday) and the next bar boundary tries again.
- Timeframes: only `1m`, `5m`, `15m`, `30m` and `1h` can be trailed
  (`shared/broker_facts.py::BROKER_FACTS`, the `alpaca` entry's
  `trailing_timeframes`). Their bars are stamped on UTC-aligned boundaries, which is what the
  manager's wake-up slots and the "closed at open + length" rule assume. `1d` is NOT trailable
  yet: Alpaca stamps equity daily bars at New-York midnight (05:00Z/04:00Z), so the trail would run
  a session late. `4h`/`1w` are not served by the adapter at all. Per #150 such an
  entry is refused, not traded untrailed: a `percent` entry on an untrailable timeframe is rejected
  at signal time (processor gate and order-preparation gate), and a deployment that sets
  `trailing_mode: percent` in `signal_processor_config` is rejected at API create and YAML parse, and
  so is a `percent` mode that only comes from the bot's own config default. Session-aligned daily
  trailing is a follow-up.
- Amendment: the protective stop order is replaced in place (`PATCH /v2/orders/{id}`). The
  previous stop keeps working until the replacement is accepted and stays if it is refused; the
  stop is never cancelled in order to move it. The replace and the adapter's order sweeps (STOP
  flatten, cancel of exposure-opening orders, orphan cleanup) are serialised per adapter, so a
  flatten never misses a stop that was replaced under it.
- Wrong side of the market: an amendment is never sent at or beyond the latest close — a long's
  stop has to sit below it and a short's above it. A catch-up (after a restart, or after the
  stop-quantity pause below) replays every close it skipped, so a peak the market has since
  fallen through would trail the stop onto the wrong side: the broker refuses it (and the retry
  loop would end in give-up) or it fills at the market on the spot. The amendment goes to the
  last trailed level that stays clear of the last close, and the closes it stops at stay
  unprocessed and are replayed on the next pass, so no close is applied to a stop that would
  cross and no trailed peak is lost — it is applied as soon as the market is back above it. That
  holds only while the deferred peak stays inside the 50-bar market-data window
  (`TRAILING_BAR_LOOKBACK`); a peak that ages out of the window during a long deferral is dropped
  silently. A stop the broker already holds on the wrong side of the market is left exactly as it
  is. This never loosens a stop: the broker's own stop stays in force until a better one is
  confirmed.
- Shutdown: an amendment that is already in flight when SIGINT/SIGTERM arrives is drained (30 s)
  before the daemon's loops are cancelled, so the daemon always learns whether the stop moved; a
  new amendment is refused once the stop flag is set and retried on the next start (the previous
  broker-side stop stays in force). See "Stopping the daemon" below.
- Failure: a refused or failed amendment, a missing or ambiguous stop, or missing market data is
  logged at ERROR (`Live trailing stop could not be updated; ...`, with account, symbol, signal,
  stop order id, current and target stop, consecutive failure count) and sent to Sentry
  (`component=live_trailing_stops`). It is retried with the same backoff; the previous
  broker-side stop stays in force meanwhile.
  A failure that repeats is not retried forever: once failures have lasted 40 minutes without a
  single success (`TRAILING_GIVE_UP_AFTER_SECONDS`, measured from the first of the consecutive
  failures, so a 1m deployment is not given up on any sooner than a 1h one) the position is given
  up on with one CRITICAL alert (`Live trailing stop given up on ...`). A failure of the
  account-wide stop listing counts once per account, not once per position. A given-up position is
  not retried at the normal pace and raises no further alerts, but it is probed every 15 minutes
  (`TRAILING_GIVEN_UP_PROBE_SECONDS`): the first pass that succeeds resumes trailing (INFO
  `Live trailing stop resumed ...`) and it catches up on the closed bars it missed (up to 50).
  Failures no retry can fix (an unservable timeframe, an adapter without market data) are never
  probed and last until the entry signal or the position changes (a daemon restart also starts
  counting again). The broker-side stop stays at its last level while given up.
  A trailed stop the market has already fallen through since the bar closed is not amended at
  all (see "Wrong side of the market" above): no replace is sent, the bars stay unprocessed and
  the old stop keeps protecting the position.
- Restart: nothing needs to be restored. The current stop is read from the broker on every pass
  and the trailing config from the persisted entry signal (`live_signals.metadata`,
  `trailing_sl_config`). After a restart the trail continues from the broker's stop, catches up on
  up to 50 closed bars, and cannot move a stop backwards. The catch-up is bounded by the "wrong
  side of the market" rule above: a peak the market has fallen through is not applied until the
  market is back above it.
- Cleanup: in-memory progress is dropped as soon as the position is gone at the broker (stop or
  take profit hit, exit signal, manual close) or its deployment is no longer ACTIVE. A partial
  exit keeps the trail on the remaining quantity — see the stop-quantity rule below for the one
  case where the stop is resized first (and the trail pauses until it is). A partially filled
  bracket *parent* is not covered: `live_runner/alpaca_adapter.py::_stop_candidates` offers a leg
  only once its parent is `filled`, so neither the resize nor the trail touches that leg while the
  entry is still working. Whether Alpaca sizes that leg to the filled or to the ordered quantity is
  unverified (#258).
- Stop quantity: an amendment moves a stop's price, never its quantity, and Alpaca refuses a
  quantity change on a bracket or OCO leg outright (paper probe 2026-12-14, #258:
  `42210000 qty cannot be changed for advanced orders`). A stop whose quantity the broker reports
  as larger than the position holds is therefore **resized by cancel and re-place** before
  anything is trailed. A partly filled take-profit does not leave such a stop: Alpaca cancels the
  stop leg at that moment and the rest of the target keeps the shares reserved (paper, 2026-12-24,
  #920). The next maintenance tick then cancels the rest of the target and puts one `oco` over the
  held shares at the recorded levels, or closes them at market when the stop is already through it
  (`live_runner/alpaca_adapter.py::_partly_filled_target`; audit outcome
  `oco_replaced_after_partial_take_profit`, alert `expired_entry_stop_reprotect`). Until that tick,
  about a minute, the shares have no stop; a blocked attempt is repeated every tick. When another
  bracket's stop or one that is `done_for_day` stands in the way, nothing is placed and an ERROR
  (`partial_target_uncovered` or `stop_already_working`) asks for a stop by hand. The resize: `live_runner/trailing_stops.py::LiveTrailingStopManager._resize_stop`
  calls `live_runner/alpaca_adapter.py::AlpacaLiveAdapter.resize_protective_stop` under the
  shutdown drain guard, which runs the protective-stop maintenance's aged-stop replacement
  (`live_runner/alpaca_adapter.py::AlpacaLiveAdapter._replace_expiring_stop`) on that one stop.
  The `held` stop leg of a working `oco` is missing from Alpaca's flat open-order listing, so it is
  looked up under its parent (`live_runner/alpaca_adapter.py::AlpacaLiveAdapter._oco_leg_rests`).
  Every safety check of the heal applies (no other stop working, no exit in flight, no pending
  exit re-protection marker, the ledger proves the position is one deployment's open lot, a usable
  quote, an open session, the stop not through the market); then a durable cancel intent is
  written, the stop is cancelled, the whole protection group (the take-profit sibling goes with it)
  is waited out of the book, the position is re-read and one GTC replacement is placed over the
  quantity held - an `oco` with the recorded stop and take-profit when a take-profit still rested,
  otherwise a plain stop. A crash after the cancel leaves a cancel the next maintenance pass reads
  as its own and heals. A cancel that has not settled after 10 s ends the resize with an alert
  (reason `replace_cancel_pending`); the first maintenance pass after the broker reports the stop
  as `canceled` heals it. That heal re-places the **stop only**: the take-profit is gone and is
  reported with reason `take_profit_dropped`, so set the exit target again by hand if it is wanted.
  Until that pass the position has no stop. A failed placement - refused by the broker, answered with a terminal
  order, or a replacement that cannot be built - puts a stop back at the recorded level.
  `done_for_day` on arrival counts as placed: the order resumes with the next session, and the
  maintenance pass places no second stop beside it. If a stop is lost while another one that is
  `done_for_day` covers too little (or its quantity cannot be read), the pass places nothing either
  and alerts with reason `stop_already_working`: fix the protection by hand. Until then the trail finds no stop to amend.
  A successful
  resize is logged at INFO (`Resized an oversized live protective stop to the quantity held`) and
  audited (`alpaca_expired_entry_stop_heal`, outcome `oco_resized_to_position` or
  `stop_resized_to_position`) without the `data.alert` marker, so it does not page; the pass
  asks for an early retry, which trails the resized stop and
  applies every close the resize pass left unprocessed.
  Until a resize goes through - deferred (closed session, unusable quote, stop through the
  market), refused by a safety check (alerted by the adapter as
  `ALERT: Alpaca protective-stop maintenance on <symbol> needs attention (<reason>)`), or on an
  adapter without `supports_protective_stop_resize` - the stop is left **untrailed**: what Alpaca
  does when an oversized stop triggers (cap, oversell, reject) has never been observed, so nothing
  about it is trusted and its price is not moved either. The loop reports the pause
  (`Protective stop quantity exceeds the open position; the stop is left untrailed until it is
  resized to the quantity held`, with account, symbol, signal, stop order id, stop quantity and
  position quantity) as an ERROR (which Sentry captures, `component=live_trailing_stops`) on every
  transition into the mismatch, and retries the resize on every bar; a repeat while the mismatch
  lasts is silent. The pause is not a failure: no give-up, and no bar is consumed, so once the
  stop matches the position (resized automatically or by hand) the trail resumes and applies every
  close it skipped (up to 50). The pause also ends any failure run that was recorded before it,
  and clears a give-up: the pass that finds the oversized stop did reach the broker, so it counts
  as a success like any other pass. A resize that raises is a failed pass like any other (reported,
  retried with backoff, and - like any repeated failure - given up on after 40 minutes).
  If the broker still reports the stop as oversized after three resizes for the same position
  quantity, the trail stops resizing and reports the pause instead. A fractional position is never
  resized, because Alpaca refuses the GTC/OCO replacement for a fraction.
  Crypto positions are never resized automatically: the quote feed the safety checks need is
  stock-only, so the resize defers for good (one WARNING per stop,
  `Alpaca protective-stop resize of <order> on <symbol> deferred ... structurally unavailable`)
  and the stop stays untrailed until it is resized by hand. Without that, Alpaca's ~90-day aged
  cancel is the eventual fallback: the lost-stop heal then re-places the stop over the held
  quantity. A stop the broker reports no quantity for is trailed as usual.
  A plain partial sell while the bracket legs rest is refused by Alpaca (`insufficient qty`: the
  legs reserve every share), and the live partial exit re-protects the remainder with an OCO of
  the exact quantity, so a signal-driven partial exit does not leave an oversized stop.
  That includes protection that is `done_for_day`: a partial or full exit cancels it too, and a
  partial exit re-places it for the remainder (#632). If it still rests 10 s after the cancel
  was sent, the exit is refused with a CRITICAL (`protection orders ... are still working`),
  nothing is sold and the old stop keeps covering the whole position. A take-profit cancelled in
  the same pass is not put back; the exit marker stays and a later replay reports it as missing.

**Limits to know when operating it**

- Only ACTIVE deployments are trailed. PAUSED leaves orders untouched and STOPPED flattens; the
  stop stays at its last broker level. Resuming continues from that level.
- A position is attributed to the newest filled entry signal for its symbol among the account's
  ACTIVE deployments. A position opened outside the platform on a symbol whose newest filled
  platform entry asked for `percent` trailing would be trailed too; keep manual trades off
  accounts that run trailing deployments.
- Exactly one working plain `stop` order on the reducing side is required per symbol. Several
  stops on one symbol (pyramided entries), a stop-limit, or no stop at all is reported as a
  failure on every pass and nothing is amended.
- Real-money accounts are never amended: the loop only receives connected demo/paper adapters,
  the same hard block that applies to orders.
**Verified on Alpaca paper (2026-11-16, parts re-checked 2026-11-20, 2026-12-03, 2026-12-04 and 2026-12-14)**

Probe on a paper account (endpoint host checked as `paper-api.alpaca.markets`): 1 share of `F`
as a market bracket entry (stop 3 % below, take profit 5 % above), then listings, a replace and a
clean-up.

- Right after the entry fills: parent `filled`; take-profit leg `new`; stop leg `held`.
- `status=open` (nested or flat) lists the take-profit leg only. **The `held` stop leg is not in
  any open listing.** `AlpacaLiveAdapter.list_protective_stops` therefore also reads filled
  parents of symbols with an open position from a `status=all`, `nested=true` listing and takes
  their `held` stop legs (fixed in this PR; before it a real bracket position reported "no stop").
- The same leg, on the same account and shape, is what the STOPPED sweeps have to cancel: the
  flatten (`close_all_positions`) and the orphan-protection sweep (`cancel_orphaned_protections`)
  now read the identical `status=all`, `nested=true` listing (the flatten for the position's
  symbol, the orphan sweep account-wide), a leg in any status the sweeps do not count as gone counts
  as resting - the boundary is `live_runner/alpaca_adapter.py::_SWEEP_GONE_LEG_STATUSES`, which keeps
  `done_for_day` because it resumes the next session while
  `live_runner/alpaca_adapter.py::_TERMINAL_ORDER_STATUSES` sends it for the order-state readers
  (paper keeps an accepted cancel's leg listed as `new` until it settles, #322) - and a
  refused cancel is excused only for an order that is no longer resting *and* left without
  executing (#245; before it the flatten returned
  `orders-still-working ... NO-STOP-RESTORED` on every bracket position and an orphaned stop leg
  could survive a stop). Cancelling one leg cancels the other at the broker, so the second cancel
  of a pair is refused for an order the broker has already removed - that is the OCO, not a
  dropped cancel.
- A flatten whose close is refused restores the stop it cancelled. A stop the flatten itself just
  cancelled can still be listed while that cancel settles; it is not counted as protection (#621):
  the reason ends in `NO-STOP-RESTORED` and no second stop is placed beside it. The adapter keeps
  the removed stop's price, ids and side, and every later abandoned flatten of the symbol retries
  the restore until it succeeds or the position is closed, flat or reopened on the other side;
  when the position cannot be read, the side is taken from the cancelled book's stops (a sell
  stop protected a long, #692) if they all agree and none is an entry's own stop trigger, and
  any other level is stored unsided - never placed, only reported (`live_runner/alpaca_adapter.py::AlpacaLiveAdapter._abandon_flatten`). The entry is written to
  `live_adapter_state` (key `alpaca_pending_stop_restores`) and read back on first use, so it
  survives a daemon restart (#686). Each write merges only the symbols it changes into that row
  inside one SQLite write transaction
  (`live_runner/accounts_store.py::update_live_adapter_state`), so a second adapter on the
  account - a rebuilt one, or an old daemon still draining - keeps the other's entries, a drop
  only deletes the entry it read (a fresher one another adapter stored survives), and the
  stale sweep drops all flat symbols' entries in one write (#692).
  A CRITICAL `Pending stop restores could not be ...` means the
  store failed: then a restart can still lose the entry, so check `NO-STOP-RESTORED` in the logs
  before restarting. The entry-cancel sweep
  (`live_runner/alpaca_adapter.py::AlpacaLiveAdapter.cancel_open_orders`) re-reads an accepted
  cancel still listed as `new` inside the same settle window before it reports it as failed (#622).
- The `status=all` listing is newest-500-rows at a time, and a mature account fills that page
  with terminal orders, so a full page pages back through the history (bounded at 20 pages)
  instead of failing: an account trading one bracket a day reaches 500 orders within two
  years, and a flatten that failed on its own order book would leave the position open. A 20th
  full page fails too: exactly 10,000 orders cannot be told apart from a longer history. The page cursor goes past the oldest row it saw by a
  microsecond, so no order at the boundary is skipped. (`status=open` still refuses a full
  page: 500 *working* orders means orders the sweep cannot see.)
- The orphan sweep's leg lookup is account-wide, bounded by the same 20-page budget: a bracket's
  take profit names the symbol a `held` stop leg rests on, but the OTO entry this platform
  submits for an unbounded take profit has a stop leg and no take-profit sibling to derive the
  symbol from.
- A stop that filled while its leg was being cancelled ends the flatten with the position already
  flat, and restoring a stop then would create the orphan these sweeps exist to remove, so the
  restore re-reads the position first and skips itself on a flat one. The same read sizes and
  sides the stop it restores: the leg that fills on its way out leaves a smaller position than
  the flatten started from, and a stop sized from the old quantity oversells it. A position the
  broker will not report is not sized either - the restore refuses and the sweep reports the
  naked position, rather than placing an order for a quantity nobody read.
- The orphan sweep re-reads the working book after its cancels, as the flatten does, and reports
  anything it cancelled that is still resting as a failure so the sweep is incomplete: Alpaca
  keeps a cancel it accepted listed - `new` on paper (#322), `pending_cancel` on an earlier
  probe - until it settles, and a leg that is still listed can still fill. The re-read is
  bounded - up to 7 reads 0.5 s apart (~3 s,
  `live_runner/alpaca_adapter.py::_CANCEL_VERIFY_ATTEMPTS`) - because paper keeps an accepted
  cancel listed for ~0.5-1.0 s, so a single immediate re-read reports legs already on their
  way out and refuses every bracket flatten (#569). A verification it cannot make is a
  failure too. (An accepted cancel that left the leg resting is *not* reported as
  `pending_cancel` here, unlike the
  entry-cancel sweep: the daemon gates the STOPPED stamp on this sweep being `complete`, and
  `pending_cancel` does not make an outcome incomplete, so it would be read as a clean sweep.)
  The same settle budget bounds the pending-entry re-protection reads too, and it is spent
  twice per cancelled pending — once for the parent, once for its legs — so one cancelled
  partial fill can hold the adapter's order-book lock
  (`live_runner/alpaca_adapter.py::_order_book_lock`) for up to ~7 s
  (2 × 7 × 0.5 s); that is the accepted cost of never sizing the
  re-protection OCO on a guess (#562).
  The named entry cancel (`live_runner/alpaca_adapter.py::AlpacaLiveAdapter.cancel_orders`,
  used by the strategy exit, expiry and supersede sweeps, the kill switch's `entries` halt and
  the scoped STOPPED sweep) re-reads its cancels inside the same bound too, adding up to ~3 s
  of lock hold per call: an order still listed `pending_cancel` afterwards is reported as
  `pending_cancel`, anything else still listed as `failed`, so none of those callers reads an
  unsettled cancel as a retirement (#562). A ref that names a working order on another symbol
  is reported `unidentified` (the sweep stays incomplete), exactly like cTrader's
  `live_runner/ctrader_adapter.py::CTraderLiveAdapter.cancel_orders_by_symbol`; the `BTC/USD`
  and `BTCUSD` spellings of one crypto pair count as the same symbol (#642).
  A bracket/OTO entry whose accepted cancel has not
  settled by then (still listed, or its read failed) is logged at ERROR ("did not settle inside
  the verify bound"; repeats on later passes log at WARNING) and remembered: the next
  `cancel_orders` on that symbol reads it by id again, and if it filled partly before settling
  `canceled` or `expired` - the cancel cascades onto its bracket legs - those shares get the
  same reducing OCO as a fill during the cancel, and the refs read `executed`
  (`live_runner/alpaca_adapter.py::AlpacaLiveAdapter._follow_up_unsettled_entry_cancels`,
  #649). Any other terminal status is logged at ERROR for a manual stop check. A pass that
  cancels the order again and settles it itself drops it from memory, and a parent's fill gets
  at most one completed re-protection per process even while the open-order listing still shows
  the settled parent (`live_runner/alpaca_adapter.py::AlpacaLiveAdapter._entry_already_reprotected`);
  an attempt that placed nothing (a failed position read, a refused submit) - on any of the three
  routes: the pre-cancel plan, a fill during the cancel, or this follow-up - is reported as a
  `reprotect:` failure, so the caller keeps retrying, logged at WARNING with its attempt count,
  and tried again on the next pass, up to 3 attempts before a CRITICAL gives up. A position
  that reads flat or opposite-sided counts as nothing left to protect (WARNING with the fill
  quantity). The memory holds at most 500 orders (past that, an
  ERROR names the one not followed up) and does not survive a restart; after one, the protective-stop maintenance
  scan's canceled-leg alert is what flags a bare position.
- That verification is scoped to the symbols the sweep cancelled, and the scope is those
  symbols however many cancels it took to clear them - both legs of one orphaned bracket, or two
  brackets on one symbol, do not widen it, because the daemon runs this sweep every sync tick
  and retries while it is incomplete, so two 20-page nested scans per pass is what turns a long
  order history into a rate limit. An order whose symbol cannot be resolved - neither it nor
  the parent it rests under names one - is never cancelled: it may be a live position's stop,
  so it is reported `unidentified` (`leg:<id>:unresolved-symbol`, or `order:<id>:...` for a
  top-level order) and the sweep stays
  incomplete (#633).
- The flatten places a held leg by the parent it rests under, in both its cancel list and its
  cancel verification: a leg that arrives without a symbol of its own is still on the symbol
  being flattened. Read as "another symbol" it survives the cancel, its stop keeps reserving the
  position's quantity, and the close is then refused for that reservation - a flatten that cannot
  finish. A leg whose parent names another symbol is still left out.
- A stop is not restored onto a working book nobody could re-read. That re-read is what proves
  no stop still works, and it is also the part that can fail now that the held-leg lookup is
  paged; restoring anyway places a second stop beside whatever the broker kept, and two stops
  reduce a position twice - the extra one an orphan the moment the first fills. The position is
  then unprotected until the next enforcement retry, which the sweep reports.
- The excusal is settled by one read of the order by id, not by re-listing the working book: a
  terminal state already proves the order is not resting, and the book is the page-limited
  nested history - up to 20 requests of 500 rows - so a sweep with several refused cancels on a
  mature account is what turns into a rate limit, and a rate limit fails the sweep closed. A
  cancelled order that partly filled does not excuse its refusal (it executed), and neither
  does one whose filled quantity cannot be read. Alpaca has no `done` order status; its
  end-of-day state is `done_for_day`, which resumes the next session and is not an excusal.
- Paper check of #245 (2026-11-20, `ACC1`, endpoint host read as
  `https://paper-api.alpaca.markets`, 1 share of `F` as a resting limit bracket, nothing left
  behind after the run). The filled-bracket shape could **not** be produced in that session: the
  equity market was closed until the next Monday 09:30 ET, and the broker refuses both `bracket
  orders do not support extended hours trading` (40310000) and crypto brackets (`crypto orders
  not allowed for advanced order_class: otoco`). Verified live instead: the `status=all,
  nested=true` request (scoped by `symbols`, and account-wide) is accepted and parsed against real
  alpaca-py objects, a `held` leg under a *not yet filled* parent is correctly not treated as a
  protection of a position, the orphan sweep cancelled a resting bracket parent on a flat symbol
  and left nothing behind, and the OCO behaviour the excusal is built on: cancelling the
  take-profit leg takes the stop leg with it, and both then read back by id as `canceled`. The
  run left no working order and no position behind. The flatten and the stop restore on the
  recorded (filled-parent) shape are pinned by `tests/test_alpaca_adapter.py`, which reproduces
  it. The sweep check was re-run on the live shape in the regular sessions of 2026-12-03,
  2026-12-04 and 2026-12-14 (#322, below).
- Paper run of the filled-bracket shape (2026-12-03, regular session, soak account with one
  deployment and no SPY exposure, symbol SPY qty 1 market brackets TP +5 % / SL -5 %, driven
  through the real `AlpacaLiveAdapter` on main `5423e05f`; account verified flat with no open
  orders before and after; #322). Confirmed again: parent `filled`, take-profit leg `new`,
  stop leg `held`; `status=open` (flat and nested) does not list the held stop leg while
  `status=all`, `nested=true` under the filled parent does; the held leg's `submitted_at`
  carries microsecond precision; cancelling the take profit cancels the stop leg at once and
  both read back `canceled` with `filled_qty == 0`; a refused close restores a stop at the
  leg's own price, sized from the live position. **`close_all_positions()` failed on both
  runs** with `refused ['SPY:orders-still-working:<TP leg id>']`: the verify re-read ran once,
  immediately after the cancels, while an accepted cancel stays listed as `new` for ~0.5-1.0 s
  on paper - every bracket flatten was refused and a stop restored instead. That fails closed
  (the position keeps a stop), but a STOPPED deployment or a kill-switch FLATTEN could not
  flatten Alpaca. Fixed by the bounded verify re-read (#569). Re-verified on paper on
  2026-12-04 (#322): the cancels and the verify re-read cleared on both runs and the symbol was
  flat with no orders 3 s later, but `close_all_positions()` still reported
  `refused ['SPY']` because its post-close position read ran before the market close filled -
  fixed by the same bounded re-read on the position listing (#591). Re-verified on paper on
  2026-12-14 (#322, 15:01-15:02 UTC regular session, SPY qty 1 brackets, two runs): `close_all_positions()` reported
  `1 completed, nothing outstanding` (`complete=True`) on both runs, the first read after the
  flatten showed no positions and no open orders, `cancel_orphaned_protections()` on the flat
  symbol was complete, and the daemon raised no ledger flag. The STOPPED / kill-switch FLATTEN
  path now closes an Alpaca bracket position in one pass. Still not exercised on paper: an
  orphaned `held` leg on a flat symbol (the OCO cancels the stop together with the take profit)
  and the refused-cancel branch (`live_runner/alpaca_adapter.py::AlpacaLiveAdapter._cancel_already_gone`).
- `PATCH /v2/orders/{id}` on the `held` stop leg is accepted: the response is a new order id,
  `held`, with the new `stop_price`; the parent's `legs` then show the new stop and the unchanged
  take-profit leg. Through the adapter the stop moved 11.35 -> 11.52 with the take profit intact.
- Verified on paper on 2026-12-14 (#258, 17:31-17:32 UTC regular session, SPY): a replace that
  carries `qty=` on a bracket stop leg or an OCO stop leg is refused
  (`42210000 qty cannot be changed for advanced orders`); price-only replaces are accepted
  repeatedly and the replacement stays `held` and linked to its parent (`replaces`). This is why
  the stop-quantity rule above resizes by cancel and re-place.
- Still **not** covered (#258): how a *partially filled* bracket parent sizes its stop leg - to the
  quantity that filled or to the quantity that was ordered. The second leaves the leg larger than
  the position, but nothing resizes or trails it until the parent is `filled`.
- Verified on paper on 2026-12-24: the resize of a bracket leg and of an `oco` leg each left one GTC
  `oco` over the held quantity at the same levels, later maintenance passes placed nothing, and the
  resized stop could still be trailed. The reduced position was simulated for the moment of the
  resize. In three real partial take-profit fills Alpaca cancelled the stop leg instead (#920).

## Internal strategy live runner (#348)

ACTIVE deployments with `signal_source`/`signal_source_type` = `internal` are
evaluated by `live_runner/internal_strategy_runner.py` (daemon task
`internal-strategy-loop`, 15 s tick). Discord signal ingestion was removed
(maintainer decision 2026-11-26): stored `discord` deployments are retired —
the daemon warns once per row at startup and never dispatches them.

**Opt-in.** An internal deployment is only evaluated when
`settings["internal_runner_enabled"]` is explicitly truthy (`true`, `1`,
`yes`, `on`). Deployments that predate the runner stay inert until an
operator sets the flag per deployment — there is no way to distinguish a
pre-existing ACTIVE row from a new one, so the flag gates all of them.

**Pausing and resuming.** A paused internal deployment can be set back to
`ACTIVE` through `PUT /api/live/deployments/{id}/status` unless the daemon could
never trade it (#785): the endpoint asks
`live_runner/internal_strategy_runner.py::internal_runner_untradeable_reason`
about the ACTIVE row the write would create (the opt-in and strategy
resolution are checked) and refuses with `409` carrying that reason when it
names a blocker. This covers only permanent blockers: the runner can still
refuse entries of a resumed deployment, for example for a timeframe the broker
does not serve, and logs why. The row then passes the same gates as the
create-and-arm flow: the one deployment validator
(`live_runner/deployment_validation.py::validate_deployment`), the fresh
broker demo re-verification
(`viewer/live_control.py::reverify_account_against_broker`) and the
promotion/real-money gate
(`viewer/live_control.py::promotion_gate_refusal`), on top of the confirmation
and unresolved broker-order-id conflict checks (#126).

Only a `PAUSED` deployment resumes; a `STOPPED` one is refused with `409`,
because the daemon may still be cancelling its orders and flattening. The checks
wait for the broker, so the row is compared once more in the transaction that
writes `ACTIVE`
(`live_runner/deployments_store.py::update_live_deployment_status`, `expected`):
a stop, pause, re-point or entry halt that landed in the meantime stays in force
and the resume gets a `409`. So does an edit of its account, or a broker order id
conflict recorded meanwhile.

Deleting an `ACTIVE` deployment pauses it first and puts `ACTIVE` back if the
delete is refused because signals or executions still reference it. The same
comparison guards that rollback: if a stop, pause or halt landed during the
delete, the deployment stays as it is now, and the `409` says so
(`status_restored: null`, `current_status`).

**Risk policy (maintainer decision 2026-11-22).**

- An entry with **no take-profit level** is allowed: it is stamped
  `take_profit_policy=unbounded_exit_on_opposite_signal`, so the strategy's
  own `exits` signals are its exit mechanism — matching the backtest. A stop
  is still required.
- An entry with **no stop loss** gets a broker stop at the engine's fallback
  distance (`fallback_stop_pct` of the entry price — the same fallback the
  engine uses for sizing). Live never runs unprotected.
- Entries per symbol are capped by `settings["internal_max_open_per_symbol"]`
  (falling back to a same-named `STRATEGY_META` parameter): **default 1 open
  position per deployment+symbol**. Integer values `1` through
  `TRADE_ENGINE_MAX_POSITIONS` (5) are accepted (#382); each entry is an
  independent lot with its own persisted fills, bracket, stop and TP. A
  strategy exit closes **every** open lot for the deployment+symbol: when
  more than one filled lot is open the runner emits one targeted exit per
  lot (`exit_target_signal_id` names the entry it closes), so a hedging
  broker can pin each close to the position its entry opened and a netting
  broker still nets the aggregate. On a *proven-hedging* cTrader account
  (`account_type() == "hedged"` - unreadable or anything else keeps the
  netted shape) **every** filled lot gets a targeted exit, a single lot
  included (#422): an untargeted close on a hedging book cannot prove which
  position is its own, so `prepare_exit_intent_order` refuses it rather
  than size off "the single row on the symbol" - which on a shared hedged
  book can be a sibling deployment's position. The daemon still self-targets
  an untargeted exit when the deployment has exactly one open lot, so the
  common lone-lot case does not depend on the runner's lot read at all.
  Any hedging exit that reaches the refusal while the ledger still claims a
  lot raises `LotPositionUnresolvedError` (a `NothingToExitError`, recorded
  by the submit path as a *refused* exit, not an ignore) and logs an ERROR
  `ALERT: ...` record with `alert=lot_position_unresolved`. The durable
  `ledger_reconciliation_required` flag with that cause is written only for
  a *targeted* exit whose position cannot be resolved, and only after the
  lot has stayed unresolved through an in-memory grace (at least 2
  consecutive refused bars spanning 60 s of wall time — the daemon
  observes once per bar of the deployment's signal timeframe, so on any
  timeframe above M1 the observations are minutes apart and that gap does
  not restart the count; only a gap far beyond the deployment's own bar
  spacing does — one bar plus a week of market-closure margin
  (`live_runner/daemon.py::_lot_unresolved_gap_bound_seconds`), so a
  refusal gone stale across a long broker read outage starts a fresh
  episode instead of flagging together with a new one; a signal
  timeframe label outside the execution vocabulary has no known bar
  spacing, so the gap reset is disabled for that deployment rather than
  narrowed below it — logged as a warning): a broker
  SL/TP close already
  booked nowhere yet resolves inside that window, and because neither this
  flag nor `lot_position_map_mismatch` carries a `deal_id` the booked-close
  resolver could never supersede it - one race-window blip would otherwise
  halt entries account-wide until `scripts.live_loss_breaker
  resolve-ledger-flag` is run. An untargeted refusal is "unproven", not
  "proven mismatched", so it alerts but never flags; a genuinely flat
  deployment's stray exit signal still ignores quietly.
  A resolved pinned exit reserves quantity only against other deployments'
  working exits pinned to the SAME broker `position_id` - a sibling's
  working exit on its own position is irrelevant to this close - and the
  daemon never stamps an unpinned `position_id` on a hedging book. Anything else — 0, negatives,
  non-integers, booleans, or values above 5 — fails closed: **entries are
  disabled for the deployment but exits keep flowing** — a bad cap must
  never suppress an exit on an open position. Open positions are counted
  from the deployment's own persisted ledger; a reducing fill is credited
  to the entry it names first — `exit_target_signal_id` on a targeted
  per-lot exit, `parent_signal_id` on a broker-side close — before any
  oldest-first FIFO pooling of unattributed reductions, and a named lot
  floors at zero rather than lending excess to siblings. An entry with
  no fills counts only while
  the broker still lists its order as working or holds a non-zero position
  in the symbol (a filled-but-unbooked entry is not working, so the
  position is what proves it open), so a canceled or expired unfilled
  order does not lock the symbol. The count is updated within a pass so
  same-pass signals cannot exceed the cap, and the deployment total is
  capped at the engine maximum of 5. If the ledger, the broker's
  working-order list or its positions cannot be read, entries fail closed
  the same way — exits still evaluate; if the per-lot ledger cannot be
  read, exits fall back to a single untargeted close (on a hedging account
  the daemon targets the deployment's single open lot itself when exactly
  one exists; otherwise the close is refused with the
  `lot_position_unresolved` ERROR alert described above, rather than guess
  which position it is). The #382 orphan guard —
  every open lot of a multi-lot symbol must resolve 1:1 to its own broker
  position before entries are allowed — extends on a proven-hedging book to
  single-lot symbols another position-holding deployment on the same
  account also covers (#422): a lone lot whose position vanished must not
  go undetected just because FIFO cannot misattribute it. Entries are
  blocked from the first proven observation, but the durable
  `lot_position_map_mismatch` flag obeys the same passes-and-seconds grace
  as `lot_position_unresolved` (2 consecutive passes spanning 60 s,
  in-memory per process): the guard runs every 15 s tick, and a broker
  SL/TP close that left `get_positions` but is not booked yet would
  otherwise flag a mismatch that the booking itself resolves seconds
  later. The gap bound is deliberately generous
  (`live_runner/internal_strategy_runner.py::_LOT_MAP_GRACE_MAX_GAP_SECONDS`,
  300 s) so slow runner passes cannot starve the flag; only an
  unobserved stretch beyond it (no open lots, a stalled pass, or a
  broker read outage longer than the bound) restarts
  the episode - logged as a warning - while a pass whose broker read
  fails neither advances nor resets it — entries stay blocked either
  way.
  **Account-shape refusals (cap > 1):** the cap above 1 is refused —
  entries disabled, exits still evaluated — on Alpaca accounts until
  #350 lands (a netted book cannot prove a per-lot exit against
  bracket-leg reservations), on cTrader accounts that cannot prove they
  hedge positions (`ProtoOAAccountType` NETTED or unreadable: a netted
  book merges several entries into one position whose per-lot exit cannot
  be sized safely). On a *hedging* cTrader book each targeted exit is
  pinned to the position its entry opened — but only when that position's
  opening orders belong exclusively to the entry's signal; a position
  shared with other openers (a netted book, or a scale-in the ledger
  cannot attribute) resolves to no pin and the exit sizes off the lot
  residual on the single broker row instead. The resolver's per-position
  order reads are cached inside the account lock only while the
  position's broker volume is unchanged — a cached read may never be the
  stale proof that pins a lot to a shared position.
  **Persisted position id and order label (#422 step 3):** every cTrader
  fill now records `deal.positionId` on `live_executions.broker_position_id`
  (nullable, additive migration; both the stream fill path and the
  reconcile path write it, and a cumulative-quantity amendment backfills a
  row stored before the column existed — only when the amendment grows the
  fill; an unchanged redelivery returns before any column is touched). On a
  proven-hedging account the exit resolver prefers that persisted id —
  provided it still names a currently open position — and resolves with no
  order-list read at all; a recorded id that is no longer open pins nothing
  (the `lot_position_unresolved` refusal above), several distinct ids on one
  entry fail closed, and every other case — rows predating the column, a
  netted or unreadable account type — keeps the order-list opener check,
  which remains the only exclusivity proof on a netted book where several
  entries share one position. Each entry order also carries
  `request.label`: the shortest deployment-id prefix of at least 8
  characters that is unique among the account's deployments (longer on
  collision) plus the strategy name, restricted to `[A-Za-z0-9._-]` and
  capped at the broker's 100-byte label limit — visibility and recovery
  only; attribution stays on `clientOrderId` and `positionId`.
  **Entry-order retirement:** a strategy exit also cancels this
  deployment's still-working *entry* orders for the symbol (by broker
  order id or client order id, inside the per-account order-placement
  lock) before the exits go out, so a late fill cannot open a lot past
  the close. Position protections are never in the cancellable set.
  A same-bar reversal (exit + new entry on one bar) emits the exit but the
  entry waits one bar: the closing position still counts against the cap
  until the next evaluation.
  **Known window:** an entry that reached `adapter.submit_order` but whose
  `broker_order_id` was never persisted (a crash between the broker accept
  and the write, or a lost submit response) carries only its signal id — no
  broker order id and no fills yet. While the broker's position in the
  symbol is flat *and* the order is no longer working, that row counts as 0
  open entries, so a same-symbol entry could be submitted in that window.
  The window closes as soon as either the fill is booked or the broker
  position goes non-zero; there is no persisted "submitted" marker on the
  signal row to close it earlier (#360 review).
- **Session-bound symbols** (anything the venue calendar does not resolve to
  24/7) are only *actioned* while the venue is open, using
  `shared.venue_calendar`. Daily-and-longer bars may be held over the market
  close; a bar whose data runs into the session close becomes actionable at
  the next session open, matching the engine's next-bar-open fill. A bar
  counts when it *overlaps* a trading interval, not when it opens inside
  one — a 09:00 ET hourly bar is regular-hours data for its 09:30-10:00
  portion. Session logic gates actionability, never the indicator input:
  intraday strategies see every nominally closed feed bar, including
  extended-hours bars, matching the unfiltered backtest dataset. Bars with
  no session overlap produce no signals, and an unresolvable venue calendar
  fails closed.

**What runs.** For each deployment symbol the runner fetches bars through the
adapter's existing `get_market_data` (no new network client; an adapter that
cannot serve bars for the timeframe fails closed and the deployment is
skipped), keeps only *closed* bars, and calls the deployment strategy's own
`generate_signals(df, params)` through the native engine's
`_call_strategy`/`_normalize_strategy_output`/`_resolve_direction`/
`_extract_levels` — the same code path a backtest uses, with
`STRATEGY_META["parameters"]` defaults (per-deployment
`settings.strategy_parameters` stays refused, exactly as the promotion gate
binds it). Up to 1000 bars of history are requested per evaluation, which
bounds indicator warmup; a strategy needing deeper history than the feed
serves cannot be evaluated faithfully.

**Timing contract.** The native engine evaluates a signal on bar T's close,
records T's `close` as the entry reference, and fills the resulting market
order at the *next* bar's open; signal exits fill at the next bar's open as
well (`signal_exit_fill="next_open"` default). Live maps this to: evaluate on
the just-closed bar T and submit immediately —
the broker fill lands at (or very near) the open of bar T+1 for entries, and
at approximately the open of bar T+1 for exits. Sizing geometry uses T's `close`, the
same reference the engine records. A signal is only actionable while bar T+1
is still forming (30 s grace plus a feed-lag allowance of
`min(120 s, 10% of the bar)`, measured from the bar's session-aware close —
never a full extra bar); an older bar is stale and is
never traded. Bars that closed while the daemon was down are stale by
definition: only the newest closed bar is actionable after a restart, and
missed bars are never backfilled with orders. Missing, malformed, unclosed or
out-of-window bars fail closed — no order is emitted.

**Orders.** Emitted intents go through the daemon's
`_submit_internal_strategy_signal` → `trade_signal_to_live_signal` →
`_prepare_claim_and_submit_signal`: live level resolution, risk sizing, the SL/TP guard, the
promotion gate, the demo/paper hard block, the submission lease and adapter
persistence all apply unchanged. A strategy `exits` row becomes a
reduce-only `FULL_EXIT` against the deployment's own ledger quantity — it can
never open or extend a position. A `SHORT` entry on a deployment without
`allow_short` is skipped (it must not be reinterpreted as an exit). Entries
carrying more than one take-profit level — or a single partial (`tp_pct` /
`fraction < 1`) level — are skipped: the live bracket carries a single
full-size TP and emitting only the first would silently drop the native
partial-exit ladder. Entries carrying engine sizing-only stop fields
(`sizing_sl_price`/`sizing_stop`/`sizing_sl`/`stop_distance`) are likewise
skipped — the live path cannot reproduce the engine's sizing math. Any other
SL/TP-shaped signal-metadata key outside the alias allowlist (`sl`,
`stopLoss`, `take_profit_price`, `tp2`, ...) is refused by the entry gate
with an ERROR alert naming the keys (N08) — the resolver would otherwise
ignore it, so a missing stop would be replaced by the 2% fallback stop
(sizing and risk on the wrong distance) and a missing TP would be refused
by the SL/TP guard anyway. A
`signal_processor` configuration is refused outright: processors belong to
the retired Discord pipeline and archive replay, never the internal path. An entry with no TP
level is emitted with the unbounded-TP policy above; an entry with no stop
gets the fallback-distance broker stop, so the daemon's SL/TP guard always
sees a real stop. A *stale* exit is skipped like a stale entry — with the
unbounded-TP policy the position is then held until the fallback stop or
the next exit signal.

**Order-placement serialization (#362).** Every broker position/quantity read
that feeds sizing, the pre-submit caps, leverage or exit quantity, and the
`adapter.submit_order` call it feeds, runs inside one per-account critical
section (`account_order_placement` in `live_runner/account_order_lock.py`;
the daemon reaches it through `_account_order_placement`). Two of this
daemon's own signal submissions of the same account — entries and exits of
any deployment — can never interleave another of this
daemon's signal submissions, or a STOPPED/kill-switch flatten, between the
read and the write; submissions of *different* accounts are unaffected. The
lock does **not** make the read→write atomic against the broker: a working
order can still fill inside the section (a resting entry, a bracket leg, a
broker-side close or a manual trade), and broker reconciliation remains the
backstop for that residual race. The wait is bounded
(`ACCOUNT_ORDER_LOCK_TIMEOUT_SECONDS`, 120 s): a submission that cannot start
inside it is refused (`decision.refused` with reason
`account_order_lock_timeout` on the leased path,
`AccountOrderLockTimeoutError` from `submit_order_with_risk`) — it never
sizes or submits on a read that may be stale. Signal age is re-checked after
the lock is acquired, so a signal that expired while queued is refused
(`signal_aged_out_during_lock_wait`). Exits still hold the per-account+symbol
`_exit_lock` first; the account lock is always the inner one, and adapter
code must not take `_exit_lock` inside it. STOPPED enforcement and
kill-switch flatten sweeps take the same account lock; adapter-internal
read→write paths outside the submit chokepoints use
`adapter.order_placement_lock()` (not re-entrant — never inside
`submit_order`). Trailing-stop amendments and broker reconciliation keep
their own adapter-level serialization and are not queued behind this lock.

**Idempotency.** Each emitted intent carries a producer-stable
`metadata.idempotency_key` derived from deployment, symbol, timeframe, bar
close and intent kind. Within a process the runner tracks the newest
processed bar per deployment+symbol; across a restart the same closed bar
re-evaluates to the same key, and the adapter's `save_live_signal` dedupe
returns the persisted row instead of placing a second broker order.

**STOPPED on a shared account (#422).** Several deployments may share one
broker account, so the STOPPED sweep cannot always flatten the whole account.
When the stopped deployment's account also holds an `ACTIVE`/`PAUSED`
deployment, the daemon first asks the adapter to prove the account hedges
(`account_type() == "hedged"`; unreadable or anything else fails closed):

- On a proven-hedged cTrader account the sweep is *scoped* to the stopped
  deployment: it cancels only that deployment's own order refs — every entry
  signal it ever persisted (a partially filled entry's resting remainder must
  still be named; refs for already-dead orders simply match nothing) plus
  every exit signal's refs — then closes only the positions whose
  opening orders resolve **exclusively** to that deployment's own entry
  signals — the same exclusive-opener rule hedged exits use, never "by
  symbol". A position that cannot be proven foreign-or-owned counts as
  outstanding: the deployment stays unstamped (`stopped_enforced_at` stays
  empty) and the sweep retries next tick. A working order a ref names but
  the broker will not let us cancel (e.g. a MARKET entry resting on a
  partial fill) is reported `unknown` and keeps the deployment unstamped
  until it resolves - fail closed, retried each tick.

  **Operator note:** any manual or unattributed position on a shared hedged
  account blocks *every* scoped stop on that account until an operator
  closes it - the sweep cannot prove it foreign, so it counts as outstanding
  and no deployment on that account gets stamped. The blockers
  (`alert=stopped_scoped_unresolved`,
  `alert=stopped_scoped_cancel_incomplete`) log a WARNING each pass and
  escalate to a single ERROR per STOPPED episode after
  `SCOPED_STOP_BLOCKED_ESCALATION_PASSES` passes, so a persistent blocker does
  not spam the log but is never silent. The orphaned-protection sweep is
  unchanged — it only touches protections whose position is already gone.
- On a proven-netted account, or one whose adapter exposes no account type
  (Alpaca), the sweep is scoped *by symbol*: the
  deployment's own symbols are every symbol it ever signalled (persisted
  signal rows, not the configured `symbols` list, so a symbol it never
  traded keeps its manual orders and positions untouched), and a symbol is
  shared when any other deployment on the account that is not itself
  `STOPPED` also trades it - `ACTIVE`/`PAUSED` hold or can open positions
  and an `UNKNOWN` status cannot be proven terminal, so both count
  (fail closed; an account with such a sibling keeps the scoped sweep rather
  than falling back to the account-wide one); a trading sibling's symbols
  are the union of its configured `symbols` and every symbol it ever
  signalled. Both sides are compared on `crypto_pair_key`, so a signal that
  spells a crypto pair `BTC/USD` and a sibling configured for `BTCUSD` are
  the one symbol - without that, an alias would survive the split as
  "exclusive" and the sweep would flatten a sibling's live position on it.
  Whether the account is shared at all is decided from a fresh read of the
  account's deployment rows, inside the account order-placement lock: this
  tick's in-memory list is older than a status write the control plane may
  have made meanwhile, and a sibling resumed through it would otherwise read
  as `STOPPED` - invisible to the gate that asks "does a sibling still trade
  here?", and contributing no symbols to the split - so the account-wide
  cancel/flatten would run on an account a sibling is actively trading. For
  each own
  symbol no sibling trades, the adapter's `flatten_symbols` cancels every
  working order on that symbol and closes its net position - the same
  cancel-then-close treatment `close_all_positions` gives each symbol on a
  lone deployment, and both halves are re-read after they run: a symbol that
  still holds a position or a working order afterwards - or a post-close
  read that could not be made - is reported
  `failed`, so the stamp is withheld. The order re-read matters because an
  order that arrives on a wanted symbol *while* the sweep is running is in
  no snapshot the sweep took - the one path that holds no account order
  lock is an operator placing an order at the broker - and a pass that only
  re-read positions would stamp a deployment stopped over it. The adapter reads the broker's order
  book on `crypto_pair_key` as well: Alpaca spells crypto orders `BTC/USD`
  while the position is `BTCUSD`, and a raw-name compare would leave the
  protective stop working (the close refused for the quantity it reserves)
  or stamp over a resting order. Shared symbols are refused: nothing on
  them is touched,
  the deployment stays unstamped, and one ERROR with
  `alert=stopped_shared_account_refused` (naming the deployment, account
  and the shared `symbols`) is logged per STOPPED episode instead of every
  tick. The stamp lands only when every exclusive symbol is flat and clear
  AND no shared symbol remains; a deployment whose own signal rows include
  a blank (unattributable) symbol also stays unstamped, since its refs can
  never be cancelled by symbol. An unreadable sibling symbol list fails
  closed the same way - nothing is touched - and so does the fresh
  account-row read itself raising (sqlite busy, an unloadable stored row):
  that deployment is refused for the tick while the sweep and the kill
  switch carry on. The symbol split also re-reads the account's rows once
  more, after its own signal query, and refuses the whole sweep when the set
  of trading siblings moved in between: a sibling resumed through the
  control plane's status write (which takes no broker lock) in that window
  is in neither the sibling list nor the symbol set, so its live exposure
  would read "exclusive" and be flattened with the sweep reporting
  complete. A sibling whose configured `symbols` changed between the two
  reads refuses the same way. The re-read narrows that resume race rather
  than closing it: a resume landing after the re-read and before the
  flatten is still unseen, but the resumed sibling cannot submit until the
  sweep releases the account order lock. On cTrader a close counts as
  closed only once the broker confirms it (#627), the same in the netted,
  hedged scoped and lone-deployment sweeps (`live_runner/ctrader_adapter.py::CTraderLiveAdapter._close_positions_confirmed`):
  `ORDER_ACCEPTED` is an acknowledgement, not a fill, so after the closes are
  sent the adapter re-reads the position book for up to
  `_CLOSE_CONFIRM_SETTLE_SECONDS` (10 s). A position still listed when the
  window ends - the broker rejected the close, filled it only partly (the
  label names the remaining volume) or never filled it - is reported
  `failed` and logged at ERROR (so the ops alert pages), and an unreadable
  confirmation read is reported `unknown`; either way the deployment is not
  stamped and the next sweep retries. Any `account_type` other than a proven
  `netted` on a broker that exposes one (cTrader) - unreadable or
  `spread_betting` - refuses rather than nets: the account type is the only proof of
  per-position ownership, and the netted sweep closes every position on an
  exclusive symbol, a sibling's separate hedged position on it included.
  Only an adapter whose broker exposes no account type at all (Alpaca holds
  one netted position per symbol) may skip that refusal, and the cTrader
  adapter negatively caches an unreadable read for 60 s
  (`_ACCOUNT_TYPE_RETRY_SECONDS`), so after a broker outage the sweep waits
  for a recovered read rather than guessing; a proven read is cached
  permanently.

A lone deployment on its account — or any non-shared account — keeps the
account-wide cancel/flatten exactly as before, and the kill switch's FLATTEN
halt is account-wide by design in every case.

## Periodic Broker Reconciliation (#303)

The daemon runs `live_runner/broker_reconciliation.py` on the deployment sync
snapshot. For every account with an ACTIVE or PAUSED deployment it compares:

- the signed ledger quantity per symbol (`live_executions` fills by deployment)
  with the broker's net position for that symbol;
- broker order ids/client order ids the ledger still expects to be working with
  the adapter's normalized working-order view (bracket legs and attached
  stop/target orders are marked as protection, not untracked entries/exits);
- protective stops with open broker positions when the adapter can list them.

Note the Alpaca aged-order policy: any GTC order - including the protective
legs and restored stops the adapter submits `GTC` - is cancelled by Alpaca
~90 days after creation. The adapter's protective-stop maintenance pass
(`AlpacaLiveAdapter.maintain_protective_stops`, driven at connect by the
exit re-protection recovery and by the daemon's
`protective-stop-maintenance` loop under the broker mutation gate) re-places
such orders before they age out (5 calendar days of lead, measured from
`expires_at` or `created_at` + 90 days) and heals ones already lost - an
`expired` leg, or a `canceled` order provably killed by the policy
(`canceled_at` landing at the computed expiry; an operator or own cancel is
alerted, never healed). The periodic loop's eligibility is its own helper -
every connected adapter regardless of money mode, because this pass only
restores or replaces protection an entry already carries; the platform's
real-money hard block is the daemon's refusal to construct a non-paper
adapter, not this filter.

When the expiring stop is one leg of a bracket/OCO protection group, the
cancel takes the whole group with it at the broker, so the heal waits for
EVERY group member to leave the book and re-places the pair as ONE `oco`
order through the same builder the exit re-protection uses - a lone stop
would silently drop the take-profit. Two different resting take-profit
prices in the group is ambiguous: alert, touch nothing. A recorded stop
already through the market closes the position at market instead of
re-placing a stop that would fill instantly; that close decision is
quote-gated, and so is the proactive replacement of a still-working stop -
with five days of lead there is no urgency, so an unusable or stale quote,
a through-market level or a closed session defers the replace to a later
pass rather than canceling working protection on a guess. On crypto that
deferral is permanent, not transient: `get_quote` is stock-only, so the
proactive replace never gets a usable quote - it logs WARNING once per
order (`live_runner/alpaca_adapter.py::_replace_expiring_stop`) and the
stop is replaced only after Alpaca's aged cancel, through the lost-stop
heal, leaving up to one maintenance interval with no working stop. For a
LOST stop the place-anyway rule still holds: an unusable quote places the
protective stop at its recorded price (a through-market placement is
rejected or triggers like the resting order would have - and on crypto,
where Alpaca takes `stop_limit` rather than plain `stop`, a triggered
stop-limit becomes a resting limit order that may stay unfilled after a
gap, so the guarantee is a working limit, not a closed position), and the
quote feed being stock-only means a lost crypto stop always lands on that
place-anyway path with a warning, never a naked position. A close submit
whose response was lost is resolved by a unique-per-attempt
`client_order_id` lookup before anything else - the answer is adopted only
when it is the market close that was submitted, and the success alert and
audit row list every order the cancel-all canceled - and no failure path
ever re-places a stop at a through-market price. Every heal event alerts
once per lost leg and writes a
`alpaca_expired_entry_stop_heal` audit row; heals only run when the ledger
proves the position is a single deployment's open lot matching the broker
quantity, no exit is in flight, and no `exit_reprotection` marker is
pending (such a marker has its own retry, see below). A position left without a working protective stop for any other
reason still surfaces as the reconciler's
`position_without_protective_stop` finding (entry halt after the
consecutive-mismatch threshold).

### A recorded stop the market has already passed (#770)

An exit cancels the position's bracket before it is sent. When the exit is then
refused, or the process dies in between, the recorded stop goes back. Alpaca
refuses that stop once the market is through it (`42210000 stop price must be
less than current price`). The position is then closed at market in the regular
session, and a CRITICAL alert says so (maintainer decision 2026-12-22). It is
what the stop would have done.

When it closes (`live_runner/alpaca_adapter.py::AlpacaLiveAdapter._settle_refused_stops`):

- Right after the refused exit, in the connect-time replay after a restart, and
  on the maintenance tick (every 60 s while the market is open, every 5 minutes
  otherwise) for as long as the stop is owed.
- A usable quote must show the market through the stop: the bid at or below a
  long's stop, the ask at or above a short's. Without a usable quote, only the
  broker's refusal with exactly that reason, in the same pass, counts. A usable
  quote on the safe side always wins over the refusal.
- With neither proof, or outside the regular session, nothing is sold. The alert
  stays and the next pass tries again. If the market came back, the stop and
  target are placed again and nothing is closed.
- It waits while the exit, another reducing order or a stop with an unknown
  outcome may still work. It also waits while the exit's own cancels settle; that
  case no longer needs a restart to be restored.
- It sells at most the shares the refused stop covered, the uncovered part of the
  broker position, and what the deployment's ledger holds beyond working
  protection. A sibling deployment's shares are not sold.
- An exit that ends short leaves more shares than the refused stop was sized for.
  They are added to it once, so the stop or the close covers them too.

The order is a DAY market order with the client order id
`{entry}-reprotect-close-...`, written to the `exit_reprotection` marker before it
is sent. A restart looks that id up first and never sends a second order beside
it. The fill is booked against the entry signal, and the marker is cleared only
when the broker reports the close filled.

Alerts carry `data.alert = stop_through_market_close` and a `reason`, once per
reason and exit for the life of the process:

| `reason` | Meaning | What to do |
|---|---|---|
| `closing_at_market` | The close is at the broker; symbol, quantity, stop and quote are in the data | Nothing |
| `waiting_for_session` | Unprotected until the regular session opens | Close by hand if you do not want to wait |
| `close_refused` | The broker refused the close; every pass retries | Read `submit_error`, close by hand if it persists |
| `close_failed` | The close was cancelled or expired before it filled | The next pass decides again |
| `close_outcome_unknown` | The broker could not say whether it took the close | Look up `client_order_id`; nothing else is sent |
| `close_unproven` | At the broker for more than a minute without a fill | Check for a halt in the symbol |
| `close_not_attributable` | The ledger does not show the shares as this deployment's | Reconcile the ledger, then protect or close by hand |
| `close_not_recorded` | The order id could not be stored, so nothing was sent | Check the database |
| `close_not_booked` | Closed, but the fill is not in the ledger | The next connect books it |
| `blocked_by_other_order` | Another order on the reducing side (a resting stop entry, for example) still works, so the stop waits | Cancel that order, or protect by hand |
| `exit_shortfall_without_level` | The exit ended short and no single stop level is recorded for the rest | Protect or close those shares by hand |
| `exit_shortfall_not_recorded` | The larger quantity could not be stored; every pass retries | Check the database |
| `protection_unreadable`, `stop_missing_beside_target` | Other protection makes the quantity unclear | Reconcile by hand |
| `retry_failed` | A pass raised | Read `error`; the next pass retries |

Confirmed on paper on 2026-12-24, long and short: a lone stop is refused with the
wording above (a buy stop with `stop price must be greater than current price`),
and the position is closed once and booked once, also when the response to the
close is lost. An `oco` is different: Alpaca **accepts** it with its stop already
through the market, and the stop leg fills at once. A position with a take-profit
is then closed by its own stop, without this close and without its alert.

Unreadable broker state is a mismatch (fail closed), but it must not flap: a
deployment's entries are halted only after
`broker_reconciliation_consecutive_mismatches` consecutive bad passes
(default `2`), and a clean pass resets the streak *and* releases the halt.

The halt is **entry-only**. It is a persisted flag on the deployment (the
`broker_reconciliation_entries_halted` settings key), re-checked atomically
inside the submission claim immediately before an entry order is submitted -
the deployment stays
`ACTIVE`, so exits, in-flight orders, trailing stops and STOPPED enforcement
keep their normal semantics. A `PAUSED` status was rejected for this on
purpose: it would also freeze exits and trailing, exactly when a broker/ledger
divergence makes them most needed. The halt and its release are written to the
live control audit trail as `broker_reconciliation_entries_halt` /
`broker_reconciliation_entries_resume` (actor `broker_reconciliation`).

To release a halt early, set the deployment `PAUSED` and back to `ACTIVE` (the
resume transition clears the flag); a still-mismatched account is re-halted on
the next pass, so this cannot hide a live divergence. To make the halt
permanent, leave the flag - or `PAUSED`/`STOPPED` the deployment.

Only signals younger than 7 days and belonging to ACTIVE/PAUSED deployments
count as orders the ledger still expects to be working, with one exception:
the newest resting pending entry (`pending_entry_order_type`) of a deployment
and symbol stays expected until its `pending_entry_expiry_time`, or without a
time limit when it has none, so one that vanishes at the broker after weeks
still raises `missing_working_order`. The expiry only extends the 7 days, it
never shortens them
(`live_runner/broker_reconciliation.py::_pending_entry_may_rest`). Once the
broker reports it cancelled, expired, rejected or filled, the signal metadata
is stamped `pending_entry_ended_at` and it is never expected again. Moving a
deployment to another account is refused while it has such an entry, because
the new broker never had the order and the missing order would halt entries
there. Cancel the order at the old broker, close the position if it already
filled, then wait for the next pass, or move with
`acknowledge_unreconciled_submissions=true`. A STOPPED deployment is not
reconciled, so waiting does not help there and only the acknowledgement does. The acknowledgement cancels
nothing: it only records the entry as ended, so an order left at the old broker
could still fill there without the platform noticing. The control audit lists
the order ids. A deployment that was moved before this rule
existed and is halted for that reason: check the old broker, then stop it and
create a new one. The other
order paths expire fast (cTrader `IMMEDIATE_OR_CANCEL`, and Alpaca market
entries fill at the open or are rejected, they never rest unfilled; the
adapter submits them `GTC` since 2026-11-25 only so the bracket/OTO SL/TP
legs survive the session close, and Alpaca's aged-order policy cancels any
GTC order after 90 days regardless - protective orders inside the lead
window are re-placed and alerted, and legs or top-level stops already
canceled by that policy are healed like expired ones), so an older
unfilled row is a cancelled/expired/rejected historical order, not a working
one. The expected quantity is the one the broker was actually asked for:
adapters persist the normalized submitted qty in the signal metadata (the
cTrader volume-grid floor and the Alpaca whole-share bracket floor), so a
filled order never leaves a phantom remainder. Rows persisted before that
normalization still carry the unrounded sized qty; for those, a remainder
below the instrument's broker volume step (`exit_qty_step` - a property of
the instrument, not the order side) is never expected either, because no
broker can work an order smaller than its own step. A remainder of one step
or more still expects a working order, and an adapter that cannot name the
step keeps the expectation (fail closed). A younger order missing from the
broker's working list is not trusted on
the age bound alone: the reconciler asks the adapter for that order's state
(`get_order_state`, bounded lookups per pass), and only a proven `terminal`
state clears the finding - IOC remainders, cancelled orders and rejected
submissions all classify terminal, while `working`, unknown, timed-out or
unreadable states keep it. Accounts holding positions or orders placed
*outside* the platform
(manual trades, another tool) will always mismatch - the ledger cannot vouch
for them; flatten or adopt them at the broker before relying on a clean
report.

On a **proven-hedging cTrader account** (`account_type()` reports `hedged`)
the reconciler additionally runs a per-deployment, per-position pass (#422),
after the halt machine (so its reads can never delay an entry halt):
the net-per-symbol check above stays the floor, and on top of it every open
ledger lot must map to exactly one open broker position. A lot resolves its
position through the `broker_position_id` its entry fills persisted (#577),
falling back to the adapter's opener resolver (the #382 order-list read,
served by its bounded cache) for rows that predate the column. The pass
reports, per deployment and position id:

- `position_lot_missing` - a ledger lot has no open broker position;
- `position_without_ledger_lot` - an open broker position no ledger lot
  claims, with the deployments its recorded fills attribute it to;
- `position_lot_qty_mismatch` - the claimed position's volume/side differs
  from the lot's residual beyond the configured tolerance;
- `position_cross_attribution` - one position claimed by several lots, or
  recorded under several deployments' fills;
- `position_attribution_ambiguous` / `position_attribution_unreadable` -
  the ledger recorded several position ids for one entry, or the opener
  resolver could not answer (fail closed).

These findings page the ops alert channel with
`alert=broker_reconciliation_position_mismatch` when the account's finding set
CHANGES - the alert carries a digest of the set's stable identity fields, so a
failing read whose message carries an elapsed time or timestamp does not read
as a change every pass.
`live_runner/broker_reconciliation.py::_FINDING_SIGNATURE_EXCLUDED_DETAIL_KEYS`
names those fields' exclusions - exception text, the quantities that drift by a
dust amount on a partial fill, the configured tolerance, and `budget_cause`
(which resolver bound - the lookup cap, the phase deadline, or a read of this
pass still in flight - tripped first is a per-pass accident): every one of them
stays in the finding detail the report serves, but none of them may move the
digest, or an unchanged set reads as changed and pages at every interval.

**A seconds-old position is re-checked before it pages** (#662). A pass can
see a new broker position before its fill is booked. A
`position_without_ledger_lot` whose broker open time (the finding's `open_ms`)
is younger than
`live_runner/broker_reconciliation.py::FRESH_POSITION_GRACE_SECONDS` (60 s) is
logged at INFO without an alert marker, and one follow-up check of that account
runs when the grace ends. If the position is still unclaimed, or the follow-up
cannot run to its end, it pages at ERROR as usual - about a minute after the
position opened (up to about two when another per-position page has just gone
out, because of the page bound below). The grace counts from the broker's open
time, so later passes and daemon restarts do not restart it. A missing or
unusable open time, one further in the future than
`live_runner/broker_reconciliation.py::FRESH_POSITION_CLOCK_SKEW_SECONDS`, or a
row without a position id is not held. Neither is any other finding of the same
pass: they page right away, subject only to the page bound below. The served
report lists the held finding from the first pass until the next regular pass
replaces it.

Two limits. A follow-up page opens the account's page window like any other, so a
different finding first seen inside that window owes its page to the next regular
pass; with the default interval of 300 s that needs several follow-ups in a row.
And if no active or paused deployment is left on the account when the follow-up is
due, the held position is dropped without a page, because the account is no longer
reconciled.

Only this page waits. The follow-up runs the per-position check alone and never
moves `consecutive_mismatches`, the entry halt or its release. The net-per-symbol
floor can lose the same race: it then counts a `position_qty_mismatch` toward the
streak and logs the below-threshold warning with
`alert=broker_reconciliation_mismatch` at once.

Pages are bounded per ACCOUNT, independent of the digest: at most one page
per account per
`live_runner/broker_reconciliation.py::POSITION_MISMATCH_MIN_PAGE_SECONDS`,
whatever set trips it. A changed set inside the window - a second
deployment's new drift, or a structurally oscillating set (the documented
mid-pass fill race, a read that sometimes misses its deadline) that would
otherwise present a fresh digest every pass - is logged at INFO with
`findings_changed: true`, the served report carries it, and its page is owed
to the next window edge rather than dropped. While a set repeats unchanged
the pass logs a plain INFO line (no alert marker - a marker would bypass the
alert sink's level floor and page every pass) and re-pages on a bounded
wall-clock cadence
(`live_runner/broker_reconciliation.py::POSITION_FINDING_REPAGE_SECONDS`,
one page per hour while the set holds) so a set nobody acts on cannot go
quiet. Disabling reconciliation for an account
clears the alert memory with the streak, so re-enabling it re-pages the first
drifted pass. They mark the report
`ok: false` / `mismatches: true`, but they deliberately do **not** feed
`consecutive_mismatches` or the entry halt: only the net-per-symbol floor
keeps that blast radius. Netted accounts, Alpaca and
accounts whose type cannot be proven reconcile per-symbol only.

A skipped per-position pass is never silent: `ok` stays the net floor's
verdict, and `position_check_verified: false` is what marks the skip. A
proven-hedging account whose per-position check was skipped serves
`position_check_verified: false` in the account's report entry (`true` also
for an account whose per-position check cannot run at all - netted, unproven,
Alpaca - because there is nothing to verify), and it pages one of
`alert=broker_reconciliation_account_type_unreadable` (an unreadable account
type), `alert=broker_reconciliation_position_check_unsupported` (an adapter
that cannot resolve exit position targets; only cTrader runs the pass today,
and it implements the resolver) or
`alert=broker_reconciliation_account_type_unknown` (a type this build does not
know, with the observed value), or
`alert=broker_reconciliation_position_check_failed` (the check itself raised).
Each marker is gated to one page per account
per `live_runner/broker_reconciliation.py::POSITION_SKIP_RELOG_SECONDS`, which
matches the cTrader adapter's own 60 s negative cache for an unreadable read. The halt-bearing report fields stay
`consecutive_mismatches` and `entries_halted_deployment_ids`; `mismatches:
true` on its own means this pass found drift and nothing more, and a pass
logs its shape (open lots, attribution rows, resolver lookups, findings) at
INFO so a growing ledger is visible.

`position_check_verified: false` also marks a pass that ran but could not
attribute a single open lot of the account: every lot is a
`position_attribution_unreadable` or `position_attribution_ambiguous` finding, the
account is `ok: false`, and the page is the ordinary
`alert=broker_reconciliation_position_mismatch`. As soon as one lot is attributed,
even to a position that is missing, the flag is `true` and the findings name the
lots that were not.

The whole per-position phase - the account-type read, both ledger reads and the
resolver lookups - shares ONE deadline, so one account cannot spend twice the
bound while later accounts' halts wait behind it; the pass's INFO line records
the phase's elapsed seconds. Within it the opener resolver may read a
position's order list at the broker, so one pass makes at most 10 resolver
calls - one call can read several positions' order lists of that symbol, each
bounded by its own broker timeout and the phase's shared deadline. Lots the budget cannot reach are reported as
`position_attribution_unreadable` - named by symbol and signal id - rather
than silently passing, and the report returns to clean once the legacy lots
close. An open position that may belong to such an unverified lot is reported
with a `reason` (`resolver_budget_exhausted`, `resolver_no_match` or
`resolver_unreadable` when one candidate explains it,
`unverified_attribution` when several do) and
`possible_owner_signal_ids`, so it cannot
be read as a phantom orphan an operator would close. The pass's INFO line records how many claims were answered by a
persisted `broker_position_id` versus by the opener resolver, so a green book
that is not opener-proven stays visible. The order is deterministic (lexicographic
by symbol, then deployment id, then signal id - a signal id is a UUID, so "earliest"
means lexicographically first, not the oldest open position), so the SAME lots are
re-tried every pass and the tail lots beyond the cap stay unverified -
and loudly reported as such - until the book shrinks. A book that shrinks
therefore frees cap slots, but only in lexicographic order: a lot that sorts
last among the survivors can stay unverified while an older one is re-tried,
which is why the unverified lot is reported by signal id rather than left to
an operator's guess about ordering.

A claim is only trusted when the position it names is an open position of the
lot's own symbol, whichever answer named it. A persisted
`broker_position_id` pointing at another symbol's position is reported as
`position_lot_missing` (a recording bug, or swapped ids): a same-symbol swap
between two lots of one deployment is the documented limit of the cost rule -
both PR body and this section name it, and an opener read is what would catch
it. Two broker rows for one position id are reported as
`position_attribution_unreadable` rather than letting one position vanish
from the pass.

The per-position pass runs outside the account order-placement lock and may
run concurrently with a live fill. On an account already proven hedged, both
ledger reads are issued right after the broker snapshot - before compare,
the terminal-order lookups and the halt machine - so the race window is the
snapshot read itself rather than the whole slow phase; the first pass (and
any account whose type is not yet proven) reads them inside the phase,
after the account-type check, and the ahead-of-the-snapshot prefetch runs
only on an account an earlier pass already proved hedged. A finding on a
book that is filling
mid-pass is a lead to verify, never an action.

`position_lot_qty_mismatch` compares the ledger's own residual attribution
with the broker's position volume: on a hedged book an unattributed
deployment-level exit reduces the OLDEST lot in the ledger while the broker
closes whichever position it closes, so such a finding is a lead to verify
with an opener read before acting, not proof on its own.

Settings live in deployment `settings` (see `live_deployments.example.yaml`).
Broker state is account-level, so the strictest values across an account's
deployments win:

- `broker_reconciliation_interval_seconds` (default `300`, bounds 30-86400)
- `broker_reconciliation_qty_tolerance` (`null` = adapter precision, strict
  default when unknown)
- `broker_reconciliation_consecutive_mismatches` (default `2`, bounds 1-10)
- `broker_reconciliation_enabled` (default `true`; the account reconciles unless
  every deployment on it opts out)

All four are validated at deployment creation: an unusable value is refused
instead of being silently defaulted. At runtime an unrecognised boolean still
fails closed to *enabled* (a typo like `"flase"` cannot disable
reconciliation).

The latest pass is written to
`$DATA_DIR/live/broker_reconciliation_report.json` and served read-only at
`GET /api/live/reconciliation`. Every mismatch logs the structured diff; the
halt threshold logs at ERROR with `alert=broker_reconciliation_mismatch`.

### Open decision

Interval, tolerance and the consecutive-mismatch count are maintainer decisions.
The shipped defaults are deliberately conservative (5-minute interval, adapter
precision or the strict 1e-9 quantity tolerance, two consecutive mismatches)
because a false halt is recoverable while a missed broker/ledger divergence is
not. Whether account-level mismatches should halt entries on *all* ACTIVE
deployments on the account (current conservative choice) or only the
deployments whose ledger rows implicate the symbol is also open; the
account-wide halt is kept because broker positions and working orders are
netted per account and cannot be attributed to one deployment safely.

## Strategy Promotion Gate (#165)

Only code a named human reviewer promoted to `production` may trade on a
**real-money** account. Paper/demo accounts run `experimental` code without
promotion. There are only these two stages.

### Relation to the demo-only block

The platform already hard-blocks real money: the daemon refuses any broker
adapter that is not provably demo/paper (`_adapter_is_demo`, "refusing
continued use"), and the viewer refuses to activate a deployment unless the
broker reports a demo account. **That block stays.** The promotion gate is an
additional layer under it, not a replacement. Today a promoted strategy on a
real-money account therefore still cannot trade: preflight passes the gate,
but the daemon will not keep a non-demo adapter. The viewer's activate path
re-verifies the account against broker discovery and will not arm the
deployment. The cTrader top-N deploy creates its deployments directly, without
that re-verification, so it never arms a non-demo account either (#261): the
rows are created `PAUSED` and a maintainer activates them by hand, which is the
path that re-verifies - and, like every path, only arms an account the broker
reports as demo. Lifting the demo-only block is a separate, deliberate step;
the acceptance criteria for it are the "Go-Live Criteria" checklist above.

### Required evidence and thresholds

| Evidence | Requirement | Default |
|---|---|---|
| Out of sample | Optimization result (#164) with `three_way.overfitting.passed == true`; untouched test segment length and trade count | ≥ 180 days, ≥ 50 trades |
| Paper trading | Paper/demo run duration and trade count, with a report file | ≥ 60 days, ≥ 30 trades |
| Parity | Cross-engine or reference parity: relative deviation of every compared metric | ≤ 2 % |

No max-drawdown bound. Defaults live in
`runner.promotion_gate.PromotionThresholds`; override them with a
`promotion_thresholds.json` at the repository root (keys
`min_test_segment_days`, `min_test_trade_count`, `min_paper_trading_days`,
`min_paper_trade_count`, `max_parity_deviation`). An unknown key or a malformed
file makes nothing `production`. The thresholds in force are applied when a
promotion is recorded **and** every time it is checked, so raising a
threshold demotes promotions that no longer meet it.

For a strategy, the out-of-sample result must be for the same strategy file
name, and its `effective_best_parameters` must equal the bound parameter set.
A signal bot's processor is not what the optimizer runs, so for a bot only the
verdict, window and trade count are checked; name the result that backs the
bot's logic.

### What a promotion is bound to

A promotion is bound to the SHA256 of one file **and** the SHA256 of a
canonical parameter set (JSON, sorted keys, `10` and `10.0` equal), and to the
SHA256 of every repository module the file imports. Change one byte of the file or
of an imported module, or one parameter, and the code is `experimental` again.

| Deployment | Hashed file | Bound with it |
|---|---|---|
| Internal strategy (no `signal_processor`) | `strategies/<strategy_name>/<strategy_name>.py` | `STRATEGY_META["parameters"]` defaults, SHA256 of every repository module the strategy imports |
| Signal bot (`signal_config.signal_processor` set) | `signal_bots/<bot>/processor.py` | processor id, `signal_config.signal_processor_config`, SHA256 of the bot's `config.yaml`, SHA256 of every repository module the processor imports |

The import closure of a strategy or a processor is the set of repository modules
reached from its `import` statements, transitively, those inside functions
included, plus the packages they live in (their `__init__.py` runs on import, and
`signal_bots/__init__.py` imports every bot). `from package import *` binds every
direct submodule of a package whose `__init__.py` mentions `__all__`. Standard-library and third-party
modules are not bound, nor are files the code reads or loads by path (config,
data, templates). Imports that are not static (`importlib`, `__import__`) are not
visible to the gate and are a reviewer responsibility. A module that resolves
outside the repository (e.g. a symlink) is refused.

A strategy imports a helper in its own folder by the full name
(`from strategies.<name> import helper`). A bare `import helper` would only work
with the folder on `sys.path` and could not be bound, so it is refused.

`POST /api/live/deployments` refuses a `settings` key that no live reader knows
(`live_runner/deployment_settings.py::KNOWN_DEPLOYMENT_SETTINGS_KEYS`) and names
a similar known key when there is one, so a mistyped risk limit cannot be stored
as if it applied (#755). Rows already stored are judged by the validation rules, see
"Unknown settings (#862)" above.

No live code path applies per-deployment strategy parameters, so a strategy is
promoted with its `STRATEGY_META` defaults: write optimised parameters into the
file, then promote. A deployment that carries `settings.strategy_parameters` is
refused on real money. Other `settings` keys (risk limits, selection metadata)
are not strategy parameters and are not bound. A stored non-internal deployment
without a `signal_processor` has no strategy file to hash: it is refused on real
money even if a strategy of the same name is promoted. Only internal deployments
are checked against a strategy file.

The gate sits in the daemon, the preflight and the viewer. The operator tools
`live_runner/test_signal_trigger.py --live` and `scripts/live_smoke.py` do not
go through it: they are explicit, human-driven commands and bypass the gate.

**Changes to shared code demote promotions.** Each promotion covers
exactly the modules its own file imports, directly or through others. For a signal
bot that is mostly `shared/` and `risk/`. The broker adapters and the rest of
`live_runner/` are covered for neither: a change there needs no new promotion.
Strategies mostly share `shared/strategy_markers.py`,
`shared/indicators/`, `shared/bar_timing.py` and the `__init__.py` of `shared/`
and `strategies/`; a change to one of these invalidates every strategy promotion
that imports it. Record those promotions again before trading real money. The
refusal names the modules:

```text
Promotion gate refused ...: alpha.py is experimental, not promoted to production:
modules the strategy imports differ from the promoted ones:
shared/indicators/core.py (changed); record the promotion again.
```

A signal bot's refusal for a changed module reads "the parameter set differs",
because its import map is part of its bound parameters. A strategy's is stored
beside them, in the record's `imported_modules_sha256`: parameter names are the
strategy's own, and the optimization result must match the parameters alone.

#### Once after upgrading to bound strategy imports (#790)

A strategy promotion recorded before #790 has no `imported_modules_sha256` and is
refused on real money ("the record does not bind the modules the strategy
imports"). Signal-bot promotions are unchanged.

1. Before upgrading, list the ledgers (`find strategies -name "*.promoted.json"`)
   and check that the evidence files each one names still exist.
2. Update the checkout, then record every strategy promotion again with the same
   command and evidence, in the checkout and at the commit the daemon will run.
3. Commit the ledgers and restart the daemon.

A daemon that was not restarted yet ignores the new field, so recording before
the restart does not interrupt it.

The ledger is `<file>.promoted.json` next to the hashed file (for example
`strategies/foo/foo.py.promoted.json`) and must be committed: the promotion is
only in force where the ledger is. It follows `runner/approval_gate.py` and
reuses its hashing and atomic-write helpers. A missing, unreadable or malformed
ledger, a missing strategy file or unreadable `STRATEGY_META`, an unknown
processor: all mean `experimental`, and the deployment is refused on real money.

### Restart the daemon after changing promoted code (#736)

The ledger describes files on disk; the daemon runs what it loaded. It records
the hash of every repository module as it imports it
(`shared/loaded_code.py::install`), and refuses an **entry** whose promoted
files it is running as other bytes, with:

```text
Promotion gate refused ...: this process loaded a different version of
processor.py than the promoted file on disk; restart the daemon to trade the
promoted code.
```

- Restart the daemon (`sudo systemctl restart trading-daemon.service`). The
  daemon never re-imports a repository module by itself; only strategy files are
  re-read, see below.
- Exits are never refused.
- A module the daemon has not imported yet is no conflict: it is read from disk
  when first needed.
- A strategy file is different: the internal runner re-reads it when its mtime
  changes, so a changed and re-promoted strategy is traded without a restart
  once the reload succeeded. A failed reload refuses entries until one succeeds.
  A change that keeps the mtime refuses until the file is loaded again, by a
  restart or for another deployment of the same strategy.
- Modules a strategy imports are never re-read. After changing one, record the
  promotion again **and** restart the daemon. This includes a strategy file that
  another strategy or a bot imports: the re-read file does not replace the
  imported module, so entries of every deployment that binds the file are refused
  until the restart.
- The viewer and preflight judge the files on disk only. A passing viewer
  check does not say the running daemon has loaded that code.

### The evidence files are re-hashed on every check (#260)

A promotion also records the **path and SHA256 of each of the three evidence
files**: the optimization result, the paper-trading report and the parity
report. They are re-opened and re-hashed every time the promotion is checked,
so a result or a report edited after the promotion -- or deleted -- makes the
code `experimental` again, exactly like a changed strategy file. Without that,
the verdict could stand on a file nobody had looked at since the promotion.

- An evidence file inside the repository is recorded as a repository-relative
  POSIX path, so the ledger stays portable across checkouts.
- An evidence file outside the repository (a data directory, a machine-local
  report) is recorded absolutely, and only verifies where that file still
  exists: a promotion is then in force only on the machine that recorded it. That
  is the safest reading available -- the alternative would be a path nothing can
  resolve elsewhere, recorded as if it could.
- The optimizer writes its result to `DATA_DIR/optimizations` (git-ignored, so
  `<repo>/data/optimizations` while `DATA_DIR` is unset), so a machine that trades
  real money needs that data directory: without the recorded files the promotion
  is refused there rather than waved through. `runner/portfolio_optimizer.py`
  still writes its own hardcoded `<repo>/data/optimizations` and ignores a
  configured `DATA_DIR`, so check where the tool that produced the result put it
  -- the recorded path is the one every check re-hashes.
- Ledgers written before #260 record the file *names* only. Such a record cannot
  be re-verified, so it is refused until the promotion is recorded again with the
  current CLI (one command, the same evidence): the new record replaces the old
  one for the same parameter set, and records of other parameter sets are kept.
  A promotion recorded this way is what the ledger holds from then on.
- Re-recording needs the evidence files themselves, so an evidence file that was
  cleaned up (an old `DATA_DIR/optimizations` run, a scratch paper report) has no
  recovery shortcut: re-run what produced it -- the optimization for the
  out-of-sample part, the paper run for the paper report, the parity harness for
  the parity report -- and record the promotion again with the new files. The
  command exits non-zero naming the missing file, and writes nothing, so a
  half-re-recorded promotion is not possible.
- Before deploying this change, look for `*.promoted.json` ledgers (they sit next
  to the promoted file) and re-record every one of them: each pre-#260 ledger
  drops its deployment to `experimental` on the first check after the upgrade and
  the daemon then refuses its entry orders until it is re-recorded. Check the
  evidence files still exist first; the runbook of an upgrade that must not stop
  trading is to re-record and only then restart the daemon.

### Recording a promotion (CLI only)

```bash
uv run python -m runner.cli promote \
    --strategy example_sma \
    --promoted-by "Jane Doe" \
    --optimization-result data/optimizations/opt-123.json \
    --paper-account-id 10105152 --paper-broker ctrader \
    --paper-start 2026-08-01 --paper-end 2026-10-15 --paper-trades 42 \
    --paper-report docs/reports/paper_example_sma.csv \
    --parity-reference lean \
    --parity-deviation total_return=0.012 --parity-deviation sharpe_ratio=0.008 \
    --parity-report docs/reports/parity_example_sma.json
```

The paths are the ones this repository uses: `data/optimizations` is
`DATA_DIR/optimizations` with `DATA_DIR` unset (the default) -- pass the path the
optimizer actually wrote wherever `DATA_DIR` points.

An evidence file no other checkout can see makes a promotion that is not
portable: the ledger has to be committed and its evidence files have to exist
where the ledger is in force. This repository ignores every `*.csv`, so the
`--paper-report` above is git-ignored and a promotion recorded with it would be
refused on the next clone. Such a report belongs outside the repository (recorded
absolutely, in force on that machine only) or as a copy that git tracks.

For a signal bot use `--signal-processor ramjet` and pass the deployment's
`signal_processor_config` as `--params '{...}'` (`--params` is refused for a
strategy). The out-of-sample evidence is read from the result file, not typed
in. All three files must exist; their path and SHA256 are recorded and re-hashed
on every check. Every argument is mandatory, and the command exits non-zero
without writing anything if any evidence is missing, below a threshold, or
cannot be named for the ledger.

Re-record a promotion that was made before #260 (same command, same evidence)
to bind the evidence files; see "The evidence files are re-hashed on every
check" above.

### Enforcement points (fail closed)

All of them call the one function `runner/promotion_enforcement.py::enforce_promotion_gate`
with the deployment and their own real-money verdict, taken from the same
source the demo-only block uses there. Unknown means real money.

| Point | Real-money verdict |
|---|---|
| `live_runner.preflight` (every configured deployment) | the paper/demo mode preflight resolved from the credentials |
| Daemon, `prepare_order_with_risk` (every entry order) | `_adapter_is_demo(adapter)` |
| Viewer `POST /api/live/deployments` (created `ACTIVE`) | broker discovery `is_demo` (asserted) |
| Viewer `PUT /api/live/deployments/{id}/status` → `ACTIVE` | the fresh broker re-verification |
| Viewer `POST /api/live/deployments/ctrader/top5`, dry run included | broker discovery `is_demo` (asserted) |

The viewer answers HTTP 409 with the reason. Exit-only orders are never blocked:
closing a position must not depend on a promotion. The daemon check runs on
every entry, so a deployment edited after activation is caught at order time.



### The cTrader top-N deploy never arms a non-demo account (#261)

That endpoint creates its rows in one shot, with no per-deployment
re-verification of the account; `activate` therefore used to be the only route
that put an armed deployment on an account the broker does not report as demo.
With `activate` on a broker-reported demo account the behaviour is unchanged:
the rows are created `ACTIVE`. On any other account - a reported live account, or
one the broker could not assert as demo, which fails closed - the rows are
created `PAUSED` instead, and the response's `paused_as_real_money` plus a
`WARNING` in the viewer log name each one and say why. The owner activates them
by hand, through `PUT /api/live/deployments/{id}/status`, which re-verifies the
account against the broker and still refuses a non-demo one. The dry run reports
the same: a preview never shows `ACTIVE` rows the deploy would not get.

## Broker Position Quantity (#263)

Every entry order reads the broker's open positions twice: as a count for
`max_positions` and as the risk-at-stake estimate for `max_total_exposure`
(`live_runner.daemon._broker_exposure_estimate`). A position row the platform
cannot read a quantity from — a value that is not a number, `nan`/`inf`, a
boolean, a missing or `None` `qty`, or Alpaca's `qty_unparseable` marker — used
to be counted as zero, which reads as "the account is flat". It now fails
closed, because sizing an entry against an unknown book could open a position
on top of a cap that is already full.

- Refusal: `UnreadableBrokerPositionQtyError` from `prepare_order_with_risk`, so
  the entry takes the same skip-and-log path every other entry refusal does and
  nothing reaches the broker. Exit-only orders are unaffected: they size
  against the deployment's own ledger, not the count.
- Alert: ERROR `ALERT: broker position quantity is unreadable; ...`
  (`alert=broker_position_qty_unreadable`, with account, deployment, signal
  symbol, the row's symbol, the raw quantity and its row index) and a Sentry
  event. There is no automatic retry: each new signal of that deployment refuses
  the same way while the broker reports an unreadable row.
- Operator action: read the position on the broker, reconcile the ledgers if
  the quantity is real, and pause the deployment if the broker keeps reporting
  a row without a usable quantity.

## The Two Position Caps (#422)

Every entry is checked against two open-position caps, both configured in the
deployment's `settings` (there is no per-account settings store, so the
account-wide cap lives beside the deployment's other risk limits — the same
place `RiskConfig.from_settings` has always read it):

- `max_positions` — the **account-wide** cap, unchanged from before #422. It
  counts every open broker position on the account: this deployment's, its
  siblings', and unattributed/manual ones. The refusal is a
  `PositionLimitError` with `scope="account"`, naming the count and the cap.
  Setting `max_deployment_positions` at or above `max_positions` is named with
  a WARNING when the deployment is written: the deployment cap then resolves to
  the account cap and cannot bind before it, so there is one cap to configure,
  not two.
- `max_deployment_positions` — the **per-deployment** cap (optional). It
  counts this deployment's positions: on a book that cannot be split per
  deployment that is the account count, and on a shared hedged book it is the
  attributed count plus every position attribution cannot classify (fail
  closed). Unset (or >= `max_positions`) it resolves to the account cap, so a
  deployment that never sets it behaves exactly as before and the deployment
  cap can never bind first. The refusal names the counting rule
  (`PositionLimitError.basis`): on a book that cannot be split per deployment
  it says the count is the account count, and only on a shared hedged book
  does it say the positions are attributable to this deployment, plus any
  that could not be classified as foreign to it.

What counts as "this deployment's" depends on the book:

- Netted books, unproven account types, and accounts with a single
  deployment: positions cannot be split per deployment, so the account count
  IS the deployment count.
- A proven-hedged account shared by several deployments: positions whose
  opening orders resolve exclusively to this deployment's entry signals
  count (`resolve_owned_positions`, the same exclusive-opener rule the
  scoped STOPPED sweep uses), and so does every position the resolution
  leaves `unresolved` — one that cannot be proven foreign may be this
  deployment's own (a per-position broker read failure, an opener outside
  the order window, or an opener shared with anything else all land there),
  so charging it to the account cap only would let a configured
  `max_deployment_positions` be exceeded on a degraded broker read. Only
  positions provably foreign count against the account cap alone. The
  owned/unresolved/foreign split and the count charged to the deployment
  cap are logged on every entry that pays for attribution, at WARNING when
  any position could not be classified — a genuinely manual position on the
  shared book over-refuses this deployment's entries, which is the safe
  direction and is named so the operator can see it.
- Attribution that cannot be read — the adapter lacks
  `resolve_owned_positions`, the read fails, or it outruns the 30 s bound the
  other broker reads use — refuses the entry with `DeploymentAttributionError`
  and an ERROR alert
  (`alert=deployment_position_attribution_unreadable`), the same fail-closed
  rule as the unreadable-quantity case above. The bound matters because
  attribution costs one broker round-trip per open position and runs inside the
  account's order-placement section: a very large book refuses this
  deployment's entries rather than stretching the section long enough to
  refuse the account's exits too. A caller that supplies the account count
  without the per-deployment one is refused outright rather than having the
  cap skipped or the account count substituted for it. The 30 s bound is
  `live_runner/daemon.py::ATTRIBUTION_FETCH_TIMEOUT_SECONDS` (today the same
  value as `live_runner/pre_submit_caps.py::PRE_SUBMIT_CAPS_FETCH_TIMEOUT_SECONDS`,
  which the pre-submit caps and the leverage read also use); the account's
  own order-placement section has its own, longer, 120 s wait bound
  (`live_runner/account_order_lock.py::ACCOUNT_ORDER_LOCK_TIMEOUT_SECONDS`).

An adapter that cannot report positions (no `get_positions` override) gives
neither cap a count to check. If the deployment's `settings` set
`max_positions` or `max_deployment_positions`, every entry is refused with
`UnmeasurablePositionsError` and an ERROR alert
(`alert=entry_refused_positions_unmeasurable`) (#610). The built-in
`max_positions` default does not count as configured, so a deployment that
sets neither key is not refused. This refusal does not apply to exits. Alpaca
and cTrader both report positions.

Working pending entries count against BOTH caps (#562): a resting
stop/limit entry is committed-but-unfilled exposure no position row shows,
so before this rule every deployment on an account could stack pendings
past `max_positions` and `max_total_exposure` while the backtest engine
counted them. The ledger's unfilled entry ORDERS
(`live_runner/ledger/store.py::list_live_deployment_unfilled_entry_orders`) over every
deployment on the account, filtered to the ones the broker still lists in
`working_order_ids()`, are added to the account count — each also charged
`max_risk_per_trade` in the risk-at-stake estimate — and this deployment's
own working pendings are added to `deployment_count` on the attributed
path (a sibling's pendings stay out of it, exactly like foreign positions).
The count is per ORDER, not per ref: the ledger names one entry twice (its
signal id, which is the broker's canonical client order id, plus the broker
order id the placement persisted) and the broker lists a working order under
both, so a single resting pending is one slot. The pending-entry read runs
BEFORE the position read on both cap paths — a broker-side fill landing
between the reads counts once (as the still-working order, or as the new
position), never zero; only a fill inside the window itself double-counts,
which over-refuses. A partially filled pending occupies two slots until its
remainder resolves: the filled part is a broker position AND the unfilled
remainder is still a working order. Only ledger-tracked pendings count — a
working entry order placed manually at the broker consumes no cap slot,
while manual positions do count through the position read.
One exception (#562 decision (k)(a)): an internal-strategy signal that
supersedes this deployment's own fill-less resting pendings carries their
ids (`pending_entry_supersedes`), and the gate frees exactly those slots in
the position counts and the risk-at-stake estimate, because the pre-submit
hook then cancels them and refuses the entry unless every cancel is proven
fill-less. The hookless `submit_order_with_risk` path drops the stamp. See
`docs/live-risk-consistency.md`.
An unreadable ledger or working-order read refuses the entry with
`UnreadableWorkingOrdersError` and an ERROR alert
(`alert=working_pending_entries_unreadable`), the same fail-closed rule as
the unreadable-quantity case above.

Both caps are validated when the deployment is written
(`risk/live.py::deployment_position_limits`), so a malformed value is
refused at creation rather than at the first entry.

## Provisioning and Rotation

Provision the deployment file from `live_deployments.example.yaml` into the
ignored `live_deployments.yaml`. Replace every environment placeholder with a
value obtained from the broker administration console or the alerting webhook
configuration; do not copy account references or channel IDs into the example
or any tracked file.

Keep secrets and account references in the ignored `.accounts.env` and local
deployment file. When a broker account, API key, OAuth token, Discord channel,
or trusted author changes, provision the replacement through the provider,
update the local files, run the non-ordering preflight, and revoke the old
credential or access grant. Keep deployments paused until paper verification is
complete. Account references are routing metadata rather than secrets, but they
must still be rotated when an account is retired or reassigned. Stored `discord`
deployments are retired (Discord signal ingestion was removed): stop them rather
than re-pointing them at a new source.

## Non-Ordering Preflight

```bash
uv sync --all-extras
uv run python -m live_runner.preflight --config live_deployments.yaml --accounts-env .accounts.env
```

The test suite never reads this file: `tests/conftest.py` points every default at a sandbox path and
fails the run if anything opens the real one, so a local run and CI resolve the same credentials
(none). A test that needs credentials writes its own under `tmp_path`.

The daemon trades the ACTIVE rows of the `live_deployments` table, not the YAML. Add `--check-db`
(read-only; `--db-path` overrides `DATABASE_URL` / `DATA_DIR/backtests.db` and implies
`--check-db`) to validate those rows too. The JSON result gains `db_deployments` with `matched`, `only_in_db`, `only_in_yaml`,
`active_count`, `errors` and `warnings`. It fails the preflight (`ok: false`, exit 1) for:

- an ACTIVE DB deployment absent from the YAML (the daemon trades something the YAML preflight
  never saw);
- an ACTIVE row whose `account_id` is not in `live_accounts`, or whose symbols or timeframe are
  empty;
- an ACTIVE row with a stored symbol that is padded, blank or not a string (`" AAPL"`, `null`): the
  deployment's symbol matching compares a stored symbol verbatim, so that symbol never matches;
- an ACTIVE row whose stored `signal_source` is outside the recognised set (`internal`, plus the
  retired `discord` stored rows still load) — case aside, and not blank: the daemon compares it
  verbatim, so the row does not route as configured;
- two ACTIVE rows for the same `(strategy_name, account_id)` — the daemon dispatches every ACTIVE
  match, so the same strategy would submit a second order per signal;
- a `DATABASE_URL` that points at an in-memory database, which no read-only check can inspect;
- a missing or unreadable database.

Warnings (the preflight still exits 0): a YAML deployment with no ACTIVE DB row (the daemon will
not trade it), a YAML deployment listed twice, and any field where the DB value and the YAML
disagree — `symbols`, `timeframe`, `signal_source` and `signal_source_id`. Symbols and timeframes are
normalized on both sides before they are compared, so a case or alias difference (`aapl`, `1H`) is
not reported as drift. Whitespace around a stored symbol is not normalized away: the row is an error
above, because the daemon does not match it. The DB value is what runs, so a warning means the daemon is about to trade
something other than what the YAML says.

The read-only open cannot run WAL recovery. Against a WAL database left needing recovery (after an
unclean stop) in a directory this process cannot write, the check fails with a message that says
so; a plain open by any writer checkpoints it.

```bash
uv run python -m live_runner.preflight --config live_deployments.yaml --accounts-env .accounts.env --check-db
```

```bash
# Also connect to every broker account and read balance/positions (still no orders):
uv run python -m live_runner.preflight --config live_deployments.yaml --accounts-env .accounts.env --check-connectivity
```

The preflight prints exactly one JSON document on stdout (parseable with `jq`); its log lines go to stderr.

`${VAR}` references in the deployment file expand here with the precedence every
other live_runner component resolves configuration with: a key defined in
`--accounts-env` wins - and a key present there but empty stays empty, so
blanking it disables it - while the process environment fills only keys the file
does not define. A reference that resolves nowhere fails the preflight and names
the variable, so a literal `${...}` never reaches the daemon. Credentials
themselves resolve from the file only, so a credential that exists only in the
process environment is reported as missing rather than borrowed; aligning that
with the daemon's env-filled credential resolution is an open decision, not a
bug.

An accounts env file that exists but cannot be read logs a warning and fails the
preflight with missing credentials. A config that fails to parse or validate is
reported, not crashed on: `deployment_errors` names the error type and the
offending field, and never an expanded value - that value can be a credential,
and `deployment_errors` is printed as JSON. This holds for every exception raised
while parsing, not only validation errors. A YAML syntax error reports its
problem and its line and column, never the source line, which can hold a literal
secret. Redaction covers the values of every accounts env file key and every
process-env key the config references through `${VAR}` or `$VAR`, so a secret
that only lives in the process environment is reported as `${VAR}` too. Process-env
keys the config never names are not redacted. The cTrader `CTRADER_DEMO` error,
which quotes the rejected value, is redacted the same way: every accounts env file
value is redacted there. A missing or unreadable config file is the one case that
still crashes: the JSON document names the path, and the traceback goes to stderr
and the log at ERROR. That traceback, like the JSON document, is redacted with
every accounts env file value and every process-env value, because the config is
not re-read after a crash and its references are unknown. Only the exception type
remains in the JSON if the accounts env file cannot be resolved at all, and then
no traceback is printed.

## Paper Broker Smoke

For Alpaca smoke, first verify every Alpaca account resolves with `paper=True`.
For cTrader smoke, verify the configured cTrader credentials are demo credentials.

```bash
uv run python scripts/live_smoke.py --mode alpaca --accounts-env .accounts.env --reports-dir docs/reports
uv run python scripts/live_smoke.py --mode ctrader --accounts-env .accounts.env --reports-dir docs/reports
```

Both cTrader smoke order paths - the order worker (`--mode ctrader-order-worker`) and the
strategy-e2e worker (`--mode ctrader-e2e-worker`) - anchor on a live price (the close of the latest
M1 trendbar) with a real stop-loss and take-profit 0.5 % away. Each fails with a clear message when
the market is closed (no M1 bar in the last 30 minutes) rather than building an order on an
invented price.

The cTrader smoke registers the demo account in `live_accounts` if it is not there yet (a fresh
database), because its parent deployment row has a foreign key to it. An account that already
exists is left untouched.

The smoke places its orders through `submit_order_with_risk`, so it is refused like any other entry
while its account is halted (see "Kill Switch" below). That is deliberate: a smoke is still an order.

## Demo Daemon

Only run after the paper smoke succeeds.

```bash
set -a
. ./.accounts.env
set +a
set -o pipefail
uv run python -m live_runner.daemon 2>&1 | tee "docs/reports/live_daemon_$(date -u +%Y%m%dT%H%M%SZ).log"
```

The daemon takes no options: deployments come from the database (`live_deployments` via
`live_runner.deployments_store.list_live_deployments`), not from `live_deployments.yaml`, and there is no
`--config`. An unknown option is a usage error (exit 2), never a silently ignored argument.

`python -m live_runner.daemon --help` is safe to run anywhere, at any time: it prints the usage
and exits 0 without opening the database, running migrations, or connecting to a broker. It used
to start the daemon instead (#310).

**One daemon per database.** Before the first migration or broker connect, the daemon takes an
exclusive OS lock in a file next to the live database (`DATA_DIR/backtests.db.lock`, or the
`DATABASE_URL` file's sibling when one is set; the lock path is the realpath-resolved
sibling, so a symlinked `DATA_DIR` or database file still selects one lock). A `DATABASE_URL`
that names no SQLite file - an in-memory database, a bare `sqlite://`, or another dialect -
makes the daemon refuse to start (a `Refusing to start: ...` ERROR, exit 5 -
`live_runner/daemon_cli.py::EXIT_START_REFUSED`) rather than take a lock beside a database it is
not trading. The live daemon is therefore SQLite-only: its single-instance lock is a file beside
the SQLite database, and there is no separate lock-file setting for another backend.
A second start is refused with a clear error and
exit code 3, and the running daemon keeps its lock. The lock is owned by the OS, so a daemon that
was killed (even `kill -9`) releases it on death and never blocks the next start. The data
directory must be local: `flock` semantics vary on NFS/SMB mounts, so do not put `DATA_DIR` - or
the directory of a SQLite `DATABASE_URL` file - on a network filesystem. On an in-process stop (Ctrl-C, or a cancelled coroutine) the daemon first
disconnects its broker adapters and then waits - bounded, `WORKER_JOIN_TIMEOUT_SECONDS` = 30s - for
its in-flight database work, so the lock is never handed on while its own writes are still
running; if a worker thread is still stuck after the budget the daemon logs CRITICAL and exits 4
with the lock held until the process dies. The daemon requires CPython's `asyncio` loop: the
worker join reads CPython's private `_default_executor`, and a foreign loop policy (e.g.
`uvloop`, already in `requirements.txt` for other components) has no executor the join can
verify, so the daemon refuses to start at all - `WorkerJoinUnsupportedError`, exit 5, before
the lock is taken. Do not install a loop policy for the live daemon. `systemctl stop` sends SIGTERM, which this build
handles with the bounded drain documented under "Stopping the daemon" below - the same SIGTERM/SIGINT path, exit code
and worst-case budget apply. Deploy this build as stop, deploy, start - the first rollout is **not** protected against
a daemon already running an older, lockless build: stop the old daemon before starting this one.
A systemd unit with `Restart=always` (see `scripts/setup_services.sh`)
therefore retries a second-instance refusal (exit 3) every `RestartSec` and logs it each time:
that is the signal to find and stop the other daemon, not to delete the lock file - the file is a
handle, the lock is the kernel's. A start refused for an unresolvable `DATABASE_URL` or an unverifiable worker join (exit 5,
`live_runner/daemon_cli.py::EXIT_START_REFUSED`) is different: the unit sets
`RestartPreventExitStatus=5`, so systemd does not retry a configuration that cannot succeed - fix
the `DATABASE_URL` or the loop policy and `systemctl start` again. Both end the unit `failed`, which
pages through `OnFailure=` ("Ops Alert Channel (#304)"); a second-instance restart loop (exit 3) is
stopped by the unit's start limit after five starts in ten minutes and pages the same way, so
`systemctl reset-failed trading-daemon.service` is needed before the next `systemctl start`.

**A newer build runs data migrations.** Starting a build whose schema or one-time data migrations
the running build does not have yet applies them on startup (see "Commission sign migration
(cTrader, #205)"). Roll out as stop, deploy, start: never run an old and a new build side by side.

Keep the daemon running long enough to verify broker connection, paper order submission, fill handling, alert delivery, and `reconcile_executions`.

## Stopping the daemon

`SIGTERM` (systemd stop, `kill`) and `SIGINT` (Ctrl-C) start a graceful shutdown:

1. No new broker work is accepted. An order submission, a trailing-stop amendment, a STOPPED enforcement sweep or a kill-switch sweep that starts now is refused (a signal is logged and dropped before the broker request; a stop amendment leaves the previous broker-side stop in force and the bars unprocessed; a STOPPED sweep leaves the deployment unenforced and is retried; a kill-switch sweep leaves the halt due and is retried on the next start). A STOPPED enforcement that is already running is one unit: its order cancel, its flatten and the sweep of the protections the flatten detached are drained together, because dropping the later steps would leave the account flat with detached stops still resting. A kill-switch sweep is one unit the same way.
2. Broker work already in flight is allowed to finish - all four kinds above - before anything is cancelled (default 30 s for the whole drain). None of them is cancelled out from under the broker request *within that 30 s*, so the daemon always knows the outcome of what it sent while the drain held. When the drain times out instead, whatever is still in flight is abandoned and its broker outcome is unknown - that is exactly what the `1` says, and a broker request already handed to a worker thread is not something a cancel can reach.
3. The daemon then stops itself: its loops, its listeners, the scheduler, its broker connections and the Twisted reactor's thread pool (`DEFAULT_CLEANUP_TIMEOUT_SECONDS` = 20 s per phase, six phases - loop cancel, listener cancel, scheduler stop, adapter disconnect, signal-archive close, reactor release; the archive close hands `SignalArchive.close` a deliberately tighter 5 s inner deadline - `live_runner/daemon_supervisor.py::CLOSE_ARCHIVE_INNER_DEADLINE_SECONDS` - because the writer is a daemon thread and any leftover records die with the process).
4. Exit code `0` on a clean shutdown, `1` if the drain or a cleanup phase timed out or failed. After `1`, check the journal for which phase failed: broker work that did not finish has an unknown outcome - an order submission keeps its lease (reconcile the account before sending new signals), a stop amendment leaves the broker's own state in force, and a STOPPED sweep is retried. A daemon that crashed also exits 1, with its traceback in the log: every exit path, crash included, leaves the process immediately instead of running the interpreter's teardown.
5. A second signal forces an immediate exit (code `130`) and skips all cleanup. A Ctrl-C that lands before the handlers are installed - during startup - exits `130` too, the same code the interpreter would have reported.

Shutdown itself never cancels or closes open orders or positions at the broker; they are left exactly as they were.

Worst case the bounded shutdown takes 30 s (drain) - `DEFAULT_DRAIN_TIMEOUT_SECONDS` - plus 20 s for each of the 6 cleanup phases - `DEFAULT_CLEANUP_TIMEOUT_SECONDS` - then the daemon's own tail inside `run_daemon`: a bounded join of its worker threads - at most 30 s (`WORKER_JOIN_TIMEOUT_SECONDS`), because a worker still writing keeps the single-instance lock - and a bounded flush of the alert sink - at most 2 s (`SHUTDOWN_FLUSH_SECONDS`). That is 182 s in total before the daemon has even reported (`live_runner.shutdown.WORST_CASE_SHUTDOWN_SECONDS`; `tests/test_shutdown_budget_contract.py` pins that constant, this figure and the generated unit file together). The tail after the daemon has reported is bounded too: `main` closes the loop itself rather than letting `asyncio.run` do it, and waits at most 2 s (`EXIT_PATH_TIMEOUT_SECONDS`) for the tasks it cancelled to unwind. Closing the loop is not the end of it - a task that awaited a broker request in a worker thread honours its cancel and still leaves that thread running, and no deadline can reach it - so `main` then flushes the Sentry queue - at most 2 s (`SENTRY_FLUSH_TIMEOUT_SECONDS`) - and leaves the process with `os._exit`, which skips the interpreter's own teardown: that teardown would join every thread the bounded shutdown could not account for, with no deadline, and the join is what turns a shutdown that already reported its verdict into one the service manager SIGKILLs. So the whole window is 186 s, exit path included. On systemd the stop timeout has to stay above that so the unit is not SIGKILLed mid-shutdown: `scripts/setup_services.sh` generates `trading-daemon.service` with `TimeoutStopSec=240`. A hand-written unit needs the same `TimeoutStopSec` **and `RestartPreventExitStatus=5`** - without the latter an exit-5 configuration refusal is retried every `RestartSec` forever - because a daemon that is killed before it finishes never reports its exit code - and a `1` is the operator's only signal that a broker outcome needs reconciliation.

On Windows only Ctrl-C/Ctrl-Break (`SIGINT`) can be delivered; `SIGTERM` cannot, so stop the process with Ctrl-C.

## Indicator Kernel Warm-up (#378)

The shared indicator hot loops (`shared/indicators/`) run as `numba.njit`
compiled kernels. Importing `shared.indicators` stays cheap — numba is
imported lazily — but the **first call of each kernel in a process pays a
one-time compile of roughly 0.1 s to over 1 s** (five kernels: the two Supertrend
recursions, the Wilder and EMA smoothers and the `superosc_luxalgo` bands).
For a live signal bot that is the first bar it evaluates; for a backtest it
is inside the first strategy evaluation and is amortised over the run. The
smoothers stay on the Python path below
`shared/indicators/core.py::SMOOTHER_MIN_COMPILED_BARS` bars and the
`superosc_luxalgo` bands below
`shared/indicators/presets.py::SUPEROSC_MIN_COMPILED_BARS` bars, so on the
short windows of a live bot only the Supertrend kernels compile. Compiled kernels are
cached in the `__pycache__` directory next to `shared/indicators/` (or
under `NUMBA_CACHE_DIR` when set), so a warm checkout does not recompile
after the first process. Set `TP_DISABLE_NUMBA=1` to force the pure
Python/NumPy path everywhere (parity is pinned bit-for-bit either way).

## Loss Circuit Breaker (#301)

Every live account and every deployment carries a persisted loss breaker
(`live_loss_breaker_state`, one row per `account:<id>` and `deployment:<id>`
scope). The account scope measures the broker account's equity — for cTrader
that is balance **plus unrealized P&L** of open positions, so an open position
under water counts before it is closed. It is the scope that catches losses
nobody attributed: a broker-side close of a position no deployment owns, a
manual trade, swap/fees on foreign positions, deposits and withdrawals all
move it.

The deployment scope cannot read a "deployment equity" from the broker
(positions on a netted account belong to the account), so it observes a
synthetic equity anchored at first observation: `equity_anchor + own P&L`,
where `own P&L` is the deployment's realized+unrealized trading P&L
reconstructed from the persisted fill ledger and marked to market, and
`equity_anchor` is the residual `account_equity - sum(all deployments' P&L)`
persisted on the breaker row (`equity_anchor` column; `status` prints it).
Once anchored, the scope moves ONLY with that deployment's own trading
P&L — unattributed equity changes, deposits/withdrawals and other
deployments' P&L move the residual but not the anchor, so they cannot trip
a deployment scope (this is the fix for the 2026-11-25 incident where one
unattributed broker-side close tripped every deployment scope on the
account). Rows written before the anchor existed carry NULL and anchor on
their next observation: the scope continues from its last observed equity
(`last_equity`) and the persisted anchor is the continuity base
`last_equity - own_pnl`, so the anchoring observation itself cannot trip
the breaker and own P&L is never double-counted afterwards. Own P&L that
moved between the last pre-anchor observation and the first anchored one
is absorbed into the anchor; if that drift matters, `re-anchor` re-bases
it explicitly. The scope
stays on the account-equity scale, so the same fractions apply:

- **Daily loss** — equity down the configured fraction (default 5 %) of the
  start-of-day equity. The baseline is the last equity observed before the UTC
  day boundary, so an overnight gap counts as the new day's loss. The breaker
  re-bases and clears automatically at the UTC day boundary.
- **Overall drawdown** — equity down the configured fraction (default 20 %)
  from the peak equity ever observed. The latch only clears on the explicit
  operator reset, which also re-bases the peak to the current equity.

On breach the breaker blocks **new entries only** — exits are never blocked
(PAUSED semantics). Resting pending entries are the exception to "orders left
untouched": the internal strategy runner cancels a deployment's resting
pendings whenever it stops managing it — PAUSED, opted out of the runner,
unusable config, unloadable strategy, or an adapter that cannot serve its
bars — because nothing would manage a later fill (#562). Each cancelled
pending is logged at WARNING with the reason.
The balance poll that trips a breaker also tries to cancel the affected resting
pendings. That cancel is best-effort: a failed or unprovable one is logged and
retried on every poll while the breach lasts, and until it succeeds the order
can still fill, so check the open orders at the broker while it keeps failing.
An entry that had already passed the gate at that moment is refused by a last read of the latches directly before the broker request
(`live_runner/loss_breaker.py::refuse_entry_if_loss_breaker_latched`, #605).
Two conditions the runner cannot repair itself are reported as one ERROR per
episode (#605): an ACTIVE internal deployment that is opted into the runner
and whose account has had no connected adapter for over a minute, and a pending row whose stored quantity is
unreadable. The row is never changed or dropped; it keeps counting as possibly
resting until an operator checks the order at the broker and repairs it. A
breach latches and alerts once per episode through the `data.alert` log path —
until #331 lands that is an ERROR log line (picked up by Sentry), not a
webhook. An unreadable breaker state, unreadable equity, or a deployment P&L
that cannot be measured (untrusted fill price, missing quote/pip value) fails
closed and refuses entries.

On the ACCOUNT scope deposits and withdrawals are NOT separated from P&L: a
5 % withdrawal trips the daily breaker and a 20 % withdrawal latches
drawdown. Deployment scopes are immune to the *movement* — a deposit does
not move their anchored equity at all — but their fraction basis is FROZEN
at the account equity captured when the anchor was written, so after a
large withdrawal the deployment breaker is effectively LOOSER in real
terms: anchored at $100k and $90k withdrawn, the account is now $10k but a
5 % daily trip still needs a $5k loss — 50 % of the real account, not 5 %.
After a large deposit it is stricter for the same reason; the account
scope still measures the real account equity, so this is a calibration
issue, not a hole. After a planned large deposit/withdrawal, or after
repointing a deployment to a different account (`update_live_deployment_account`
keeps the scope row, so the anchor keeps the OLD account's scale while own
P&L is measured on the new one), run `re-anchor` on each affected
deployment scope once the new equity is being observed — prefer running it
while the deployment is paused. `re-anchor` resolves the deployment's
CURRENT account from the deployment row (a re-pointed deployment
re-anchors on its new account, and the scope row follows it), refuses when
the fill-ledger P&L is not fully measurable (unresolved
`ledger_reconciliation_required` flag, untrusted fill, or a deployment row
with fills whose last observation is stale), re-bases the anchor to the
current residual, and preserves any existing latch — it re-bases the
measurement, it does not clear a trip; use `reset-drawdown` for that. For
a planned withdrawal that trips only the account breaker,
`reset-drawdown` on the account scope is still the right command.

Thresholds, most specific first: deployment `settings` keys
(`loss_breaker_enabled`, `loss_breaker_daily_loss_fraction`,
`loss_breaker_max_drawdown_fraction`), then per-account env
(`LOSS_BREAKER_<ACCOUNT>_ENABLED`, `LOSS_BREAKER_<ACCOUNT>_DAILY_LOSS_FRACTION`,
`LOSS_BREAKER_<ACCOUNT>_MAX_DRAWDOWN_FRACTION`), then the global env
(`LOSS_BREAKER_ENABLED`, `LOSS_BREAKER_DAILY_LOSS_FRACTION`,
`LOSS_BREAKER_MAX_DRAWDOWN_FRACTION`), then the defaults above. Env resolves
file-first through `.accounts.env`. Malformed values are refused at deployment
creation and at dispatch.

```bash
# Read every scope's state, latches and current ratios (read-only):
uv run python -m scripts.live_loss_breaker status
uv run python -m scripts.live_loss_breaker status --account alpaca-paper

# The only way to clear a drawdown latch: re-bases the peak to the current
# equity. Resetting an account scope ALSO resets that account's deployment
# scopes (each to its own last observed equity) and prints any scopes still
# latched - the daily latches intentionally survive until the UTC rollover:
uv run python -m scripts.live_loss_breaker reset-drawdown --account alpaca-paper
uv run python -m scripts.live_loss_breaker reset-drawdown --deployment <id>

# Re-base a deployment scope's equity_anchor to the CURRENT residual after a
# large deposit/withdrawal or an account repoint (keeps any latch):
uv run python -m scripts.live_loss_breaker re-anchor --deployment <id>
uv run python -m scripts.live_loss_breaker re-anchor --scope deployment:<id> --account-equity 90000
```

Without `--equity` a scope re-bases to its OWN last observed breaker equity -
the same series the breaker measures (on cTrader that includes unrealized
P&L, which the balance snapshot's equity slot does not carry). An account
scope refuses an observation older than 10 minutes; pass `--equity` to state
the figure explicitly. A deployment scope always re-bases to its own last
observed (P&L-adjusted) equity; `--equity` does not apply to it. Because a
deployment scope always re-bases to its own last observed equity, the reset
delta for a deployment scope is always 0 and its `equity_anchor` does not
move — the CLI never offers a different re-base figure for it.
(`reset_live_loss_breaker_drawdown` itself shifts the anchor by whatever
delta it is given; only a caller bypassing the CLI could produce a non-zero
one.)

There is deliberately no daily reset command: the daily breaker resets itself
at the UTC boundary.

### When deployment P&L is unmeasurable (`loss_breaker_pnl_unmeasurable`)

Deployment-scoped entries fail closed whenever the fill-ledger P&L cannot be
measured exactly — that is deliberate: an unmeasurable scope is never "no
loss". The account scope keeps observing and the account breaker still
works; only `deployment:<id>` entries are refused. Each episode logs ONE
ERROR with `data.alert = "loss_breaker_pnl_unmeasurable"` and a `reason`:

- `unpriced_fills` — a fill on the account has no trusted price
  (`actual_price_observed` is `sent_bad`/`absent`/`derived_unavailable`, or a
  non-positive `actual_price`). The alert's `untrusted_fills` list names the
  execution ids, deployments, symbols and quantities involved. Repair: fix or
  re-derive the fill's price through the normal reconciliation path (the same
  one that writes `actual_price_observed`), or correct the ledger row by hand
  only with an audit entry. Until then the scope stays refused.
- `corrupt_commission` — a fill's stored commission is not NULL and not a
  finite non-negative number (negative, infinite or text). The write guard
  refuses such values, so the row is corrupt (a legacy row or a manual write).
  The alert names the deployment, symbol and `corrupt_commission_count`.
  Repair: correct the row's `commission` by hand with an audit entry, or set
  it to NULL (fee unknown) so the normal commission back-fill can price it.
  Until then the scope stays refused (#676).
- `ledger_reconciliation` — an unresolved `ledger_reconciliation_required`
  audit row exists for the account (#277/#330 merge-order dependency: the
  ledger may be missing broker-side closes). The alert's
  `unresolved_flags` lists the `account:SYMBOL` targets. Repair: reconcile
  the flagged symbol against the broker by hand, then record the resolution -
  the audit trail is append-only, so resolving writes a
  `ledger_reconciliation_resolved` row rather than deleting the flag:

  ```bash
  uv run python -m scripts.live_loss_breaker resolve-ledger-flag \
      --account alpaca-paper --symbol AAPL --note "reconciled vs statement"
  ```

  A flag counts as unresolved only while it is newer than the latest
  resolution for the same `account:SYMBOL`; a NEW flag after a resolution
  blocks again. Until every flag on the account is resolved, deployment
  scopes stay refused (the account scope keeps working).
- `missing_pip_value` / `pip_value_transient` / `unusable_quote` — the broker
  could not supply a pip value or a two-sided quote for a symbol with an open
  ledger position. `missing_pip_value` means the pip-value lookup ANSWERED
  but the value is unusable (non-finite, non-positive) or failed permanently
  (e.g. no broker `lotSize`); it pages on the first miss. `pip_value_transient`
  means the lookup never answered - a timeout or the adapter not yet connected
  right after a restart (#744); `unusable_quote` is the same shape for the
  quote lookup (#663). These two usually clear by themselves (market closed,
  symbol halted); if they persist, or on any `missing_pip_value`, check the symbol's market-data classification and
  the adapter's quote/pip path.
  On the daemon's balance poll (no entry is refused there), the two transient
  reasons page only once the account's gap has lasted
  `live_runner/loss_breaker.py::PNL_UNMEASURABLE_PAGE_GRACE_SECONDS` (45 s,
  i.e. it survived the next minute poll), so a cTrader quote or pip-value
  timeout at a busy bar boundary (the US cash open) that recovers by the next
  poll does not page. The gap is per account and reason: the alert carries
  `account_gap_seconds` and the `first_failed_symbol` that opened it next to
  the current `symbol`. A measurement on the entry path refuses an entry and
  pages at once, and every failure still logs a WARNING.
- `flows_unreadable` — the ledger query itself raised; check the database.

Pip values are cached per account+symbol per UTC day (a pip value is in the
account's currency, so accounts never share one): the ledger can name symbols
the account traded months ago, and re-fetching a pip value for every one of
them each poll would fail on delisted/closed symbols. The day bucket means an
unresolvable symbol fails again the NEXT day (with an alert) - the cache only
skips re-fetching within the same UTC day. Quotes for symbols with an
OPEN ledger position are still fetched fresh every evaluation — a closed
market there fails closed by design.

Ledger limitations the deployment scope inherits: swap/financing charges are
NOT in the fill ledger (they never appear as fills), so a deployment holding
overnight FX or swap-accruing positions has a P&L the breaker cannot see;
treat deployment scopes on such accounts as approximate. A NULL commission is
summed as 0 — a KNOWN APPROXIMATION: Alpaca crypto fees stay NULL until the
CFEE backfill lands (about two days), so a crypto deployment's P&L is
overstated by those fees until then. Failing closed instead would stop crypto
deployments for days after each fill, so this is accepted and documented
here. Pip values convert
through the account currency at the day's cached rate — intraday FX moves are
not tracked.

### ACTIVE deployments nothing can trade (#242)

The daemon trades `internal` deployments through the
internal strategy runner (#348) — but only when the deployment opted in
(`settings["internal_runner_enabled"]` truthy) and its `strategy_name` resolves through
`runner/promotion_enforcement.py::strategy_target` (a bare slug naming `strategies/<name>/<name>.py`). An ACTIVE
`internal` deployment that fails either check — and any stored `signal_source` that is neither `internal`
nor the retired `discord` — has no runner behind it: it still gets a broker adapter and an execution listener, so the
dashboard and the listener log make it look live, but it will never place an order.

The deployment-sync loop alerts this at ERROR, carrying `alert: "untradeable_active_deployment"` and
`untradeable_reason` in the log `data`, with the id, account and signal source of each affected deployment.
Where Sentry is configured (a DSN: `initialize_sentry` is a no-op without one), its `LoggingIntegration`
sends ERROR as an event, so the alert reaches Sentry too — as a field of the record's `data` (an extra on the
event), not as a Sentry tag, so filter it on `untradeable_reason`/`alert` as event data.

It is not repeated on every tick of the (permanent) sync loop: the first tick of every daemon start reports
each affected row, and a row is reported again only when its status or signal source changes, so restarting
or repointing is what you see again. The daemon does not block or stop: the operator stops the row, or — for an
`internal` row — set
`settings["internal_runner_enabled"]` and fix its `strategy_name`.

For `internal` rows the daemon's alert reason comes from the runner itself
(`live_runner.internal_strategy_runner.internal_runner_untradeable_reason`), so it names the actual
blocker — the missing opt-in or the unresolvable strategy — instead of claiming no runner exists.
Both preflights apply the same refinement (#429): the YAML preflight sees the deployment's
`settings` directly, and the `--check-db` preflight reads the stored `settings` column, so an opted-in
`internal` row with a resolvable strategy is not warned as never-traded. What they cannot see is a
strategy that fails to *load* (a runtime import error) — the runner's check resolves the target, it
does not import it — so a clean preflight is still not proof the row trades.

Both preflights warn for these rows, so a clean preflight no longer hides
them, but they see different things:

- **yaml preflight** (`live_runner/preflight.py`): warns for every ACTIVE deployment in the
  `live_deployments.yaml` it validates whose source has no listener runner.
- **`--check-db` preflight** (`live_runner/preflight_db.py`): reads the ACTIVE rows out of SQLite instead.
  It warns for an untradeable row whose YAML twin is itself tradeable or absent, because the YAML
  side is then quiet about it; when the twin is itself untradeable the YAML check has already reported
  the pair and a second warning for the same row would only double-count. A stored `signal_source` outside
  `KNOWN_SIGNAL_SOURCES` (`internal` plus the retired `discord`) still fails this preflight (exit
  1) rather than warning, because nothing routes the row as configured. `discord` stays recognised so
  stored rows keep loading and listing; new discord deployments are rejected at create time
  (`live_runner/deployment_policy.py` says so where the set is defined).

An ACTIVE `internal` row is untradeable only while it lacks the runner opt-in or names a strategy that does
not resolve; once both hold, the internal strategy runner trades it (see "Internal strategy live runner"
above).

## Kill Switch (#300)

One operator action halts trading. It is written to the `live_kill_switch` table of the live
database, so it survives a restart, a redeploy and the daemon being down altogether: the
daemon reads it again on its first tick after starting.

| Mode | New entries | Working orders | Open positions |
|------|-------------|----------------|----------------|
| `entries` | refused | resting pending entries cancelled; other working orders left alone | left alone |
| `orders` | refused | cancelled, except orders that protect or reduce a live position | left alone |
| `flatten` | refused | cancelled | closed, then the protections the flatten orphaned are swept |

`orders` deliberately leaves orders that protect or reduce a live position resting on both
brokers: Alpaca's `_cancel_open_orders_locked` spares every leg nested under a working parent
and any working order on the reducing side of an open position - a resting exit counts too -
so a failed flatten cannot leave the position naked; and cTrader's `cancel_open_orders` cancels
only detached `LIMIT`, `STOP` and `STOP_LIMIT` orders - it never touches `STOP_LOSS_TAKE_PROFIT`,
so a live position's protections stay resting and an already-orphaned one waits for `flatten`'s
orphan sweep.

Two checkpoints, both fail closed:

- **Before every entry.** `prepare_order_with_risk`, the single chokepoint every entry order of
  every deployment passes through. It runs *after* the exit branch
  there, so a halt never blocks closing a position - trapping an operator in open exposure is
  the opposite of what the feature is for. It also runs before any broker state is read, so a
  halted account costs no round-trip. The halt is read again after the broker awaits, after
  the submission claim and once more directly before `adapter.submit_order`, so a halt written
  at any point up to the submit still stops the entry.
- **On every tick.** The deployment-sync loop, so a halt written while nothing was running is
  enforced by the first tick after a restart. A completed sweep is repeated every
  `KILL_SWITCH_SWEEP_INTERVAL_SECONDS` (30 s) while the halt stands, because refusing entries
  stops the daemon opening risk, not a human at the broker.

Fail closed means the cheap failure: a halt state that cannot be read, or a stored mode this
build cannot interpret, refuses **entries** and sweeps **nothing**. An empty read is
indistinguishable from "nothing is halted", which is the one answer a kill switch must never
produce by accident. Nothing is ever liquidated on a database error.

### Scopes

One halt per scope: the reserved `global` scope, plus one scope per live account. The strictest
halt wins, so a per-account write may only add restriction, never lift a platform-wide one. A
scope that names no live account is refused - a typo'd halt would look armed while halting
nothing. `accounts` lists the scopes that exist.

A scope is cleared by stamping `cleared_at` rather than deleting the row, so "who halted this
account, when, and who lifted it" stays answerable after the incident. A standing halt may only
be made stricter: re-writing a halted scope with a weaker mode is refused, because a step-down
from `flatten` to `entries` would stop the sweeps behind a row that still reads as halted. Lift
the halt instead - that is an attributed action, and the sweep ledger then starts clean.

### CLI

```bash
uv run python -m scripts.live_kill_switch status
uv run python -m scripts.live_kill_switch accounts
uv run python -m scripts.live_kill_switch halt --scope global --mode flatten --reason "incident 42"
uv run python -m scripts.live_kill_switch halt --scope ACC1 --mode orders --actor "Jane Doe"
uv run python -m scripts.live_kill_switch resume --scope global
```

`--help` answers without touching the database, and importing the module starts nothing: the
daemon is never started from here. `status` and `accounts` are read-only. The script carries the
import-origin guard the other data-mutating scripts carry, so it must be run as
`python -m scripts.live_kill_switch` from the repository root - a direct `python
scripts/live_kill_switch.py` is refused rather than halting trading against another tree's
database.

### Viewer

| Endpoint | Effect |
|----------|--------|
| `GET /api/live/kill-switch` | the state the daemon enforces, plus every scope's mode, since, by and reason |
| `POST /api/live/kill-switch/halt` | halt one scope; `confirmed_scope` required for `orders` and `flatten` |
| `POST /api/live/kill-switch/resume` | lift the halt on one scope; `confirmed_scope` required |

The Live Hub page carries the same control: a kill-switch panel above the account grid shows
the enforced state per scope (global, every live account, and any halted scope the account list
does not name), offers all three modes, keeps `entries` one click, and puts `orders`, `flatten`
and resume behind a confirmation dialog that echoes the scope. A scope that is already halted
offers only the stricter modes as escalation (`entries` → orders/flatten, `orders` → flatten) -
a weaker mode is refused by the server, so resuming first is never required to escalate. An
unreadable state is displayed as fail-closed, not as "nothing halted": halt controls stay
available while Resume is hidden. A failed refresh after a good read marks the panel stale -
statuses read "last known:" and Resume is disabled - rather than passing the old state off as
current.

`entries` is deliberately unconfirmed: it refuses new entries and can cost nothing, so it stays
one click in an incident. The modes that move money, and resuming trading, are confirmed on the
server - the API is directly callable, so a dialog in the UI constrains nothing but the UI.
Every attempt, refused ones included, is attributed in `live_control_audit`
(`GET /api/live/audit`, or `X-Operator` for the claimant).

### What a halt does not do

- It does not disconnect the adapter. A halted account that still needs a sweep keeps its
  adapter connected for the sweep - the same retention STOPPED enforcement uses. Only the
  *deployment execution* listeners are gated on the runnable set, so retention never grants
  trading permission; what stops an entry is the entry gate itself.
- It does not stop the live trailing-stop loop (#167). A `flatten` sweep cancels what the flatten
  orphaned; an `entries` halt leaves every working order exactly where it is except the
  account's resting pending entries, which the sweep cancels — a pending is new exposure,
  not a working order protecting a position.
- It does not replace STOPPED. A STOPPED deployment is a deployment-level stop enforced once per
  transition; the kill switch is an account- or platform-level halt that stays in force until it
  is lifted.
- It is not a guarantee about the broker. An account whose halt cannot be enforced (no adapter
  can be connected - including a cTrader account in an auth block, which is retried after 60 s and then at
  doubling intervals of at most 15 minutes - the broker refuses
  a cancel, or a cancel is still settling in `pending_cancel` - such an order can still fill in
  a cancel/fill race) is reported as `unmet` or `without_adapter` in an ERROR every tick, and
  its entries are still refused. A halt that could not be enforced says so rather than looking
  clean.
- It does not cover manual order paths that bypass the daemon's entry gate.
  `live_runner/test_signal_trigger.py --live` calls `adapter.submit_order` directly for
  slippage-pipeline testing, so the kill switch does not see it. `scripts/live_smoke.py`
  is not gated either: only some of its checks go through `submit_order_with_risk`,
  while its cTrader order worker calls `adapter.submit_order` directly and its Alpaca
  round-trip check submits `MarketOrderRequest`s straight to the broker client (the
  smoke buy *and* its close). Do not run either `--live` tool against a halted
  account.

### Verifying

```bash
uv run python -m scripts.live_kill_switch status        # what is in force right now
curl -s localhost:5556/api/live/kill-switch | jq .      # same state, from the viewer
curl -s "localhost:5556/api/live/audit?limit=5" | jq .   # who set or lifted what
```

In the daemon log: `Enforced a halted account: orders cancelled and positions flattened` for a
completed sweep, `Halt not fully enforced on this account` for one that fell short, and `Entry
refused by the kill switch` at the entry gate.

## Market-data symbol classification (Alpaca, #122)

`live_runner/symbol_class.py` decides which feed a symbol belongs to, by *asset class* and never by string shape alone: a pair is recognised only when its base currency is in `ALPACA_CRYPTO_BASES` and its quote currency is in `CRYPTO_QUOTES` (both live in `shared/alpaca_symbols.py`, so fee backfill and market-data routing cannot drift on them). Share-class equities (`BRK.B`, `BF-B`) are equities, exactly as in the fee backfill.

Anything else is refused, not guessed: `refresh_from_deployments` logs "Refusing to subscribe unclassifiable symbol to market data" with the deployment id and skips it, so that symbol gets no quotes. Fail closed on purpose — a crypto pair routed to the stock feed produces no bars either, but silently. A new coin Alpaca lists has to be added to `ALPACA_CRYPTO_BASES`; an unknown six-letter ticker is a config error, not a fed fallback.

Bars are keyed by canonical pair (`BTC/USD`) in every spelling (`BTCUSD`, `btc-usd`), on the manual/backfill ingest path and on the live `_on_bar` callback alike, so a quote lookup cannot miss bars that arrived in the other form. A bar that still arrives under an unclassified symbol is stored under its own spelling and logged ("Storing market-data bars under an unclassified symbol key") rather than dropped in silence.

## Execution prices and commissions (Alpaca, #124)

- `live_executions.commission` is nullable. `0.0` is a known zero (Alpaca equities); `NULL` means the fee is not known yet, never zero. `net_pnl` nets only **closed round trips'** fees on the average-cost basis: an unknown fee on still-open exposure is not netted and does not block the number, but an unknown fee inside a pool that is later partly or fully closed makes `net_pnl` null with `net_pnl_complete: false`. `commission_unknown_count` and `total_commission` still cover every execution, open or closed, and trade/signal payloads carry `commission: null`.
- Alpaca crypto fees are posted as `CFEE` account activities in batches, so crypto fills are stored with `NULL`. `CFEE.date` is the *posting* date (the New York date of `created_at`), not the trade date, and observed posting delays reach ~51 h, so there is no fixed delay to wait out. The daemon's hourly `commission-backfill` task reads `FILL`, `CFEE` and `FEE` activities over REST for fills up to 30 days back. `CFEE` entries are clustered into posting batches by `created_at` (entries within 15 minutes of each other are one batch); a batch's fee covers the fills since the previous batch's latest `created_at` up to its own. A fill newer than the latest posted batch stays `NULL` and is retried on the next pass - "not posted yet" is never treated as "no fee". Two fee kinds exist: asset fees (on buys) name their pair and a base-asset `qty`; USD fees (on sells) carry only a negative `net_amount` and *no* `symbol`, so they form a per-account, per-batch USD pool that is allocated to a pair only when exactly one crypto pair has sells in the batch window - with several selling pairs the USD part fails closed while pair-attributed asset fees are still priced. Each fee is allocated pro rata by received quantity and converted to USD. Everything it cannot attribute unambiguously stays `NULL` and is logged ("Alpaca commission backfill: leaving ..."); see `live_runner/alpaca_fees.py` for the rules. The first fetched batch fails closed when an earlier batch or earlier fills may exist outside the fetch window, so a posting stall longer than the lookback leaves a batch unpriced rather than risk the wrong attribution. Checking for earlier crypto fills is a full-history `FILL` scan per adapter, bounded by `MAX_ACTIVITY_PAGES` (200) requests against the shared ~200/min Alpaca budget. A found instant and an unfinished scan are cached, but a completed scan that finds *no* crypto fill is deliberately rescanned every pass - a fill posted later can still carry an earlier `transaction_time`, so `None` is not fixed history. That state only persists while crypto executions await a commission that the broker reports no fills for (for example local rows Alpaca does not report - a wrong account or symbol mismatch), which the pass logs as a warning; on a healthy account the scan resolves to a cached instant or UNKNOWN and runs once.
- The schema migration rebuilds `live_executions` once to drop the `NOT NULL` and turns the hard-coded `0.0` on existing Alpaca fills into `NULL` unless the symbol is provably an equity (`shared/alpaca_symbols.py`): crypto in any accepted spelling (`BTC/USD`, `BTC-USD`, `BTCUSD`) and anything unclassifiable (options, malformed symbols) become unknown. The backfill logs every unknown-commission execution it skips, with the reason (not crypto, no posted CFEE batch covers it yet).
- `actual_price_observed` labels every Alpaca price: `observed` (stated for this fill), `derived` (computed from broker prices: the order's `filled_avg_price` on a single-fill order, or a reconciled remainder), `sent_bad`/`absent` (no usable price), `derived_unavailable` (the remainder's price could not be derived honestly). A stream event never borrows the order's cumulative average for a partial fill.
- A reconciled fill whose order has no usable `filled_avg_price` is not stored; the next reconciliation pass (adapter connect) retries it. Otherwise the missing QUANTITY is always stored. Its price is `(avg*broker_qty - sum(local price*qty)) / missing_qty`, labelled `derived`, when every local leg has a usable price and the result lies within 10% of the order's average (`REMAINDER_PRICE_MAX_REL_DEVIATION`); otherwise it is stored at `0.0` with `derived_unavailable`, so exit sizing and duplicate-order protection still see the quantity.
- `live_executions.timestamp` drives PnL ordering and is never invented (#135). A fill takes the stream event's own timestamp, then the order's `filled_at`, then its `updated_at`; a stamp that carries no time of day (a bare date such as `2026-11-03`) is refused rather than read as midnight. When none parses, no row is stored: the stream path logs the quantity it dropped (`filled_qty`, `broker_cumulative_filled_qty`) and the reconciled path logs `missing_filled_qty`, and both say the retry is the next adapter connect, because Alpaca reconciliation runs on `connect()` only - there is no periodic pass. Until then the local filled quantity understates the broker's, so exit sizing and duplicate-order protection size against a flat position.
- Every PnL reader treats a `sent_bad`/`absent`/`derived_unavailable` (or non-positive) price as unknown: API rows carry `actual_price: null` and `slippage: null`, and live stats report `total_pnl: null`, `pnl_complete: false` and `price_unknown_count`; the frontend shows "incomplete" instead of a number.
- `live_executions.pip_value` (nullable) is the account-currency value of one `filled_qty` unit per 1.0 price move, taken where a cTrader fill is booked (Alpaca leaves it `NULL`: shares in a USD account are 1.0) (`live_runner/base_adapter.py::BaseLiveAdapter._ledger_pip_value_for_fill`). The viewer multiplies each closing fill's price move by it. Booking never waits for the broker: it takes the adapter's last value (looked up again in the background once it is older than five minutes, so for a symbol quoted in another currency the stored rate can lag by the time since the last lookup), and stores `NULL` if there is none yet, for example for the first fill after a daemon restart. The process remembers the rows it inserted that way and writes the value into them once a lookup for the symbol succeeds, so for a deal recovered after downtime the rate can be hours younger than the fill (longer if lookups keep failing); that is accepted. At most 1000 rows per symbol are remembered; the oldest are dropped beyond that (logged as `Too many unvalued fills`) and stay `NULL`. The memory is the adapter's: a daemon restart, or the daemon replacing the adapter (changed credentials, no deployment left to dispatch, a terminal auth failure), before the write leaves those rows `NULL` for good. Older `NULL` rows are never filled. When such a row closes a position, the account's Total PnL and net PnL show as unknown ("incomplete" on the Live Hub) with the reason "closing fill(s) have no stored pip value"; trade counts and win rate stay. On every broker except Alpaca a closing fill with `NULL` makes `total_pnl` and `net_pnl` null with `pip_value_complete: false`; win/loss counts stay. An account the registry cannot name is treated the same way. Rows booked before the column existed are not backfilled, so a cTrader account with older closes shows unknown money. The column is additive: an older daemon keeps writing and leaves it `NULL`.
- The same rule now covers every numeric field the viewer publishes (G22, #626): positions carry `qty`/`entry_price`/`current_price: null` and trades carry `theoretical_price`/`filled_qty: null` when the stored value is missing, non-finite or unusable — a `NaN` can no longer reach `JSONResponse` as a 500. Live stats publish `win_rate`, `current_balance`, `current_equity`, `max_drawdown` and `max_drawdown_pct` as `null` (with a `missing_reasons` entry) when there are zero closed round trips or no balance snapshots yet, instead of a measured-looking `0`. Consumers must treat these fields as nullable; a `null` renders "—", never `$0.00` or `0.0%`.

## Per-trade realized PnL and slippage on the Live pages (#799)

The Live Detail and Live Viewer **Realized P&L** column shows the **realized PnL of the round trip** a fill closed, not a per-fill price difference. It is computed once on the server by the same average-cost walk as the stats endpoint (`viewer/live_stats.py::calculate_realized_live_pnl`) and attached per row by `viewer/http_helpers.py::_live_trades_payload` as `realized_pnl`, `realized_pnl_missing_reason` (`price`, `pip_value` or `position`) and `realized_outcome` (`win`, `loss` or `breakeven`). Whenever the stats endpoint reports a `total_pnl`, the per-trade `realized_pnl` values sum to it for the same rows (the endpoint rounds its total to two decimals). From a fill with an unknown price or unreadable size onwards, every fill of that position shows the `price` reason, because what it closes is unknown. On a broker whose accounts can hedge (cTrader, `shared/broker_facts.py::BrokerFacts` `accounts_can_hedge`) a fill belongs to the broker position it moved (`live_executions.broker_position_id`), in the stats endpoint too: several lots of one deployment keep separate round trips, and deployments sharing one position on a netted account share its round trip. Where a fill has no stored id, `viewer/live_position_books.py::assign_position_books` finds the position from the entry a close names or from the deployment's only open position; older entries nothing names are read at average cost per deployment and symbol. There, a close that still matches no open quantity is never read as an opening: it and the later fills of that position show the `position` reason (`price` where the price is unknown too), and the account's realized totals and win/loss counts are unknown. On a netted broker (Alpaca) all fills of a symbol share the account's one position. An exit there (a broker-side close, or a signal with `exit_only` or `risk_sizing_mode = "exit_only"`) that closes more than both the account's position and its deployment's own quantity has an opening the ledger lacks: that exit and all later fills of the symbol show the `position` reason, and the account's realized totals and counts are unknown (`viewer/live_position_books.py::assign_position_books`, #903). This does not end when the ledger reads flat, because the missing opening can be larger than the exit and the rest still held. Nothing in the UI clears it: the figures come back once the ledger holds the missing opening with its true time. An opening stored with a later time than its exit has the same effect. A missing opening stays unnoticed while other recorded quantity covers the exit. Fills with the same timestamp are judged together. A plain opposite order without an exit flag, also on old rows, still counts as a reversal. Partial closes, adds and reversals realize only the closed quantity proportionally. Broker-side closes (stop/target/manual at the broker) are closing rows in the trades payload and carry their realized PnL; their `theoretical_price` stays unusable (0.0), so they show no signal entry price and no slippage.

- Opening and adding fills closed nothing: their P&L cell is an em dash, never `$0.00`. When the figure cannot be computed (missing fill price or missing required pip value) the cell is an em dash with the reason in the tooltip; `frontend/src/lib/livePositionMath.ts::fillRealizedPnl` maps the server fields and never guesses. `signal_metadata.pnl` has an unknown unit and is no longer shown as PnL.
- Slippage has its own **Slippage P&L** column (`frontend/src/lib/livePositionMath.ts::fillSlippagePnl`, carried by `frontend/src/lib/liveTradeRows.ts::toLiveFillRows` for the fills table on Live Detail and Live Viewer). It is money in the account currency in our favour: positive means the fill was **better** than the signal price (buy filled below / sell filled above), negative means worse. It is an em dash when the signal price or the required pip value is missing.
- The fallback stats when the stats endpoint is unavailable (`frontend/src/lib/livePositionMath.ts::summarizeFillRealizedPnl`, used by Live Hub and Live Detail fallbacks) count **closed round trips** as the stats endpoint does (closing fills that won or lost), not fills: trade count is wins + losses and win rate is wins / (wins + losses), unknown ("no closed round trips") when there are none.

## Figures per deployment on the Live pages (#754)

The deployment tables on the Live Hub and on Live Detail show P&L, trades with win rate, and the last signal. They come from `GET /api/live/deployment-stats/{account_id}` (`viewer/live_deployment_stats.py::live_deployment_stats_payload`), one request per account, apart from the deployment list. If it fails, the cells show an em dash; the rows and their buttons keep working.

- **Same calculation as the account.** `viewer/live_stats.py::calculate_realized_live_pnl` runs once over all fills of the account, and the result of each closing fill goes to the deployment whose position it closed. `total_pnl` is gross and in account currency, `total_trades` is wins + losses, and `win_rate` is null without a closed round trip. Broker-side closes count for the deployment whose entry they closed. Where every close belongs to one listed deployment and the account reports a `total_pnl`, the deployments add up to that total and to the account's counts (each total is rounded to cents on its own).
- **Shared positions.** On a netted account several deployments can trade one position. A close of such a position belongs to none of them, so P&L, trades and win rate are null for all deployments that had a part in it since it was last flat, with the reason in `missing_reasons`. The account still counts such a close; `unattributed.shared_position_closes` says how many there are. Closes with an unknown price or position are not in that number: they make the figures unknown instead.
- **Unknown fills.** A missing fill price, a missing pip value or a position that cannot be matched has the same effect as for the account, but only on the deployments with a part in that position. On a netted account that means from the unmatched exit on: a deployment that was out of the symbol before it keeps its figures.
- **Not in any deployment's figures:** fees (use the account's `net_pnl`), positions opened by hand at the broker (they are not in the ledger, so the account's figure lacks them too; closing a deployment's position by hand is a broker-side close and counts for it), and closes stored under an id that is not a deployment of the account (`unattributed.unlisted_deployment_closes`).
- **Moved deployments.** Fills follow a deployment to its current account, as they do in the account stats.
- **Last signal** is the time of the newest signal, shown as an age. Refused signals count and are labelled "refused" (`live_runner/ledger/store.py::latest_live_signal_times`); broker-side closes do not count. There is no "stale" alarm: how long a strategy may be silent depends on the strategy, and nobody has set a limit.

## Signal Bot Health Check (#158)

The signal bot health check stays a standalone script plus scheduler job —
there is deliberately no `runner.cli` subcommand for it.

- Run it manually (no flags; JSON on stdout, exit code `0` = ok, `1` = error):

  ```bash
  uv run python -m signal_bots.health_check
  ```

- Schedule it via the viewer **Services** page ("+ Add Scheduled Job", job type
  `signal_bot_health_check`, cron in UTC) or `POST /api/services` with
  `type: "scheduled_job"`, `status: "running"`, and
  `config: {"cron": "...", "job_type": "signal_bot_health_check"}`. The
  scheduler runs inside `live_runner.daemon`; results land as background task
  records visible in the viewer. Details: `docs/signal_bots.md` ("Health-Check
  Status").

## Commission sign migration (cTrader, #205)

`live_executions.commission` is a positive cost for every broker. The first `init_db` of a build with this change converts existing cTrader rows once (`abs` of the stored value, recorded in `schema_data_migrations`). Stop the daemon (and any process on the same SQLite file) before starting the new build: an old build that still writes cTrader fills after the marker is recorded stores a raw negative charge, which is indistinguishable from a new-convention rebate and is never converted. Roll out as stop, deploy, start; do not run old and new builds side by side.

## Account refused by the broker (#768, #795)

When cTrader refuses an account ("Trading account is not authorized"), the daemon drops its
adapter and retries after 60 s, then at doubling intervals of at most 15 minutes. Changed
cTrader credentials are tried at the next sync tick instead. An "unauthorized" answer from
Alpaca is handled the same way. Until a retry succeeds the account is neither traded nor
monitored; stops already resting at the broker stay there.

- The first refusal is a `WARNING` only, because a broker outage can cause it and clear by itself.
- `ERROR` with `alert=account_auth_outage`, once per outage and daemon process: the account is refused again at
  least 60 s after the first refusal. The quick retry after our own token refresh does not count.
- `INFO` `The broker accepts the account again` ends an outage that had paged. It comes with
  the first balance poll after 15 minutes without a refusal, not with the reconnect: the
  broker can accept a connect and refuse the next request. A refusal within these 15
  minutes belongs to the same outage and does not page again.

If the alert comes, check the account's authorization at the broker and what the account
holds.

## Conflicting broker order id on a duplicate signal (#126)

A redelivered or duplicate live signal that carries a **different non-empty**
`broker_order_id` than the stored one means one of two things: a second broker
order was placed for one logical signal, or the ids were mapped wrongly. Either
way a broker order may exist that the ledger does not track, and an untracked
open position is an unmanaged one. **Fail closed:** the deployment is halted,
not warned at.

**What the platform does** (`live_runner/ledger/store.py`,
`live_runner/broker_order_conflicts.py`)

- The tracked id is never overwritten. The conflicting id is recorded on the
  signal: `live_signals.metadata_json["conflicting_broker_order_ids"]`,
  deduplicated across redeliveries, in the same transaction as the halt.
- The **affected deployment** is set to `PAUSED`. The other deployments on the
  account keep trading, and their positions are untouched. A `STOPPED`
  deployment is never downgraded: its own cancel-and-flatten enforcement handles
  it, so check `stopped_enforced_at` on the deployment payload (and the broker)
  before treating it as closed. A `STOPPED` row without that stamp still has
  exposure at the broker - `exposure_may_be_open` reports exactly that.
- `ERROR` log with `alert=live_broker_order_id_conflict` (Sentry turns it into
  an event), naming the signal, the deployment, the tracked and the conflicting
  id, and whether this call wrote the halt.
- Every service sync tick re-applies the halt, before anything else in that tick
  and in its own error handling: a restart, a status write or a row written by an
  older build cannot leave a conflicted deployment trading again. Every halt write
  logs the `ERROR` alert, at detection and at a tick re-halt alike; the tick adds
  an `INFO` summary naming the deployments it re-halted. An already-halted
  deployment logs nothing (re-writing it would move `updated_at` every pass), and
  a halt that cannot be written is its own `ERROR` alert.
- The re-halt pass itself is bounded and backing off
  (`live_runner/daemon_supervisor.py::CONFLICT_ENFORCE_TIMEOUT_SECONDS`,
  `CONFLICT_ENFORCE_ALERT_THRESHOLD`): one wedged enforcement call is
  abandoned after 30 s and, while its thread is still stuck, no later tick
  starts another beside it (`live_runner/daemon_supervisor.py::_ConflictEnforceWorker`,
  #660) - those ticks report `previous enforcement is still running` under the
  same alert key, so a wedged database pins one thread, not one per tick; a failed pass
  alerts `ERROR` on each of the first 3 consecutive ticks, escalates once at
  `CRITICAL`, then continues at `INFO` until a success resets the count. Both
  are compile-time safety bounds - deliberately not runtime-tunable - so
  changing the paging sensitivity means a code change and a deploy, not a
  config edit.

**`PAUSED` still allows exits** (maintainer decision, #126). A pause blocks new
entries and still dispatches exit-only signals, matching the `PAUSED` row of the
"Operator safety controls" comment in `live_runner/base_adapter.py`
("stop opening new positions; orders and positions are left untouched"): `ACTIVE` or
`PAUSED` for a close, `ACTIVE` alone for an entry, decided per deployment from the
raw signal - a parsed exit intent, or a plain `SELL`/`SHORT` on a deployment that
cannot short - and checked at the fan-out, the pre-submit re-check and the atomic
submission claim. `STOPPED` is excluded - its exposure is closed by the stop
sweeps. This applies to every pause, manual ones included. Consequence: a
deployment halted for a conflict can still close the position the ledger *does*
know about; it just cannot add anything.

For that to be reachable the account has to stay wired up: the broker adapter and the
per-account task set are kept for an account whose
deployments are all `PAUSED` (they were selected from an `ACTIVE`-only account
set, which dropped every exit at the task level). Those tasks dispatch and record;
what may be *opened* is still decided per signal, so no entry can come out of it.

**Where an operator sees it**

- `GET /api/live/deployments`: `broker_order_conflicts` and
  `halted_for_broker_order_conflict` per deployment.
- `GET /api/live/dashboard`: `broker_order_conflicts` (fleet-wide `status`,
  `deployment_ids`, signal rows). A halted deployment is not in
  `active_strategies` at all, which is why the conflict has its own block.
- SQL: `live_runner.ledger.store.list_live_signal_broker_order_conflicts()` (signal rows)
  and `live_runner.ledger.store.deployments_with_broker_order_conflicts()` (grouped by
  deployment).
- Health read: `live_runner.broker_order_conflicts.check_broker_order_conflicts()`
  → `{"status": "ok" | "error", "deployment_ids": [...], "conflicts": [...]}`.

**Cost, and what grows it.** Every one of those reads scans `live_signals` for the JSON
key, because there is no index on it: once per 60 s service-sync tick in the daemon, and
once per dashboard or deployments request. That is fine at today's signal counts and it is
the reason the resolution path is an endpoint rather than something a page polls in a
loop. If the fleet ever grows enough for it to matter, the fix is structural - a partial
index on the conflicts key, or a dedicated per-deployment flag column - and not a cap on
the read: the reads that decide a halt and a resolution above are deliberately uncapped,
so a trimming that hides an older conflict cannot happen there.

**How to resolve one**

1. Look the conflicting id up at the broker (open orders and positions). This is
   a manual step: nothing in the platform queries the broker for the conflicting
   id yet, so a position nobody tracks has to be found by hand. Keep the order id
   in the reason you record below - it is the only external reference to what was
   reconciled.
2. **Cancel first, then close.** A conflicting id that is still resting at the broker
   is an order the platform will never manage: cancel it at the broker and confirm it
   reached a terminal state before you record anything. Cancelling is not closing - a
   working order can still fill, and a fill of a cancelled order is exactly the untracked
   position this runbook exists for.
3. Close whatever did fill and the ledger does not track, at the broker, and account
   for it in the ledger if it belongs to this platform.
4. Record the resolution: `POST
   /api/live/deployments/{id}/broker-order-conflicts/resolve` with
   `{"confirmed_deployment_id": "<deployment id>", "reason": "<what you found>"}`.
   The reason is
   required and audited; the call clears every recorded conflict for the
   deployment (a partial clear would still leave it halted) and reports the
   in-flight submission drain with it.
5. Resume: `PUT /api/live/deployments/{id}/status` with
   `{"status": "ACTIVE", "confirmation": {"confirmed_deployment_id": "<deployment id>"}}`
   (an unconfirmed write is a `428`, and a confirmation naming another deployment a
   `409`), which does its own broker re-verification. The write is **refused with
   `409` while a conflict is still recorded**: the way out of the halt is step 4,
   not a status write. A resume refused with that `409` means a conflict is still
   recorded: step 4 has not run, or a new conflict arrived since. A resume that was
   accepted and is later re-paused means a new conflict was recorded after step 4,
   typically a duplicate still being redelivered: the conflict ledger's own
   read-modify-write wins that race on purpose. Investigate the new conflict and
   repeat steps 3-5.

`live_executions.commission` is a positive cost for every broker; a broker rebate cannot be stored as a negative cost, so the cTrader adapter stores it as `NULL` (fee unknown) and logs an ERROR — the fill is kept and net PnL stays flagged incomplete (#285). The first `init_db` of a build with this change converts existing cTrader rows once (`abs` of the stored value, recorded in `schema_data_migrations`). Stop the daemon (and any process on the same SQLite file) before starting the new build: an old build that still writes cTrader fills after the marker is recorded stores a raw negative charge that violates the positive-cost convention and is never converted (the marker is already recorded, and new-convention rebates are stored as NULL, so the stray negative is at least distinguishable). Roll out as stop, deploy, start; do not run old and new builds side by side.

## Fills for signals this account does not own (#429)

A fill is booked only against a signal that **exists and belongs to a
deployment on the adapter's own account**. Both stream paths check this
before inserting: Alpaca resolves the UUID `client_order_id` through
`live_runner.ledger.store.get_live_signal_account_id`, and cTrader does the same for
a parsed `clientOrderId` (the broker-order-id attribution path is already
account-scoped). A second process trading the same broker account — or a
client order id persisted under another account's deployment — produces
fills that name a signal this daemon must never book: the
`live_executions` foreign key only ever stopped the *unknown* case, and
nothing stopped the *other account's* case.

Such a fill is not inserted. The adapter logs one `ERROR` per dedupe id —
`"fill for a signal not owned by this account (foreign or unattributed order),
not booked"` with `alert: "foreign_order_fill_not_booked"` and a stable
`alert_key: "foreign-fill:<account>:<dedupe-id>"` in the log `data` — and flags
the account `ledger_reconciliation_required` (`cause`
`alpaca_foreign_order_fill` / `ctrader_foreign_order_fill`), because the
broker position the fill created still has no ledger explanation. The stored
reconciliation cause for unknown-UUID Alpaca fills changed from
`alpaca_unattributed_order_fill` to `alpaca_foreign_order_fill` in #521;
reconciliation rows stored before this change keep the old cause, which is
why `alpaca_unattributed_order_fill` remains a recognised
`LedgerReconciliationCause`. Alpaca
dedupes and keys per broker order id; cTrader dedupes and keys per deal when
the event carries one (`deal:<id>`), otherwise per order/client id. The ERROR
is deliberate: the stream cannot tell a foreign fill apart from an own fill
whose registration was lost (#350 S1). Repeated deliveries of the same deal or
order alert once per process. Investigate the other process or the mis-pointed
client order id.

The flag does **not** clear automatically: a foreign fill is never booked, so
nothing writes `ledger_reconciliation_resolved`. After reconciling the broker
position by hand, resolve it with
`uv run python -m scripts.live_loss_breaker resolve-ledger-flag --account
<account> --symbol <SYMBOL> --note "reconciled vs statement"`
(`scripts/live_loss_breaker.py::_cmd_resolve_ledger_flag`). Until it is
resolved, `live_runner/loss_breaker.py::account_deployment_trading_pnls`
treats the account's deployment P&L as unmeasurable and the loss breaker fails
closed for the account (`loss_breaker_pnl_unmeasurable`).

Two own-fill cases can look unattributable here. A deployment re-pointed with
`live_runner/deployments_store.py::update_live_deployment_account` while the old account
still has an open position or resting protective legs keeps that exposure on
the old account, but the signal row now names the new account; the old
account's later fills are refused and flagged rather than booked into a
deployment that lives elsewhere. Also, `live_runner/test_signal_trigger.py::_run`
builds `AlpacaLiveAdapter` with `account_id=deployment_id`; it only submits
today, but that is not the broker account id, so do not use it to exercise
stream attribution.

## cTrader close fills attributed by broker order id

An internal strategy's exit on cTrader is sent as `ProtoOAClosePositionReq`,
which carries **no `clientOrderId` field** (payload type, account id,
position id, volume only). The fill's execution event therefore arrives with
an SDK-assigned client order id that parses as no signal of ours. Before the
fix such a fill was booked through `record_live_broker_side_close_fill` as a
synthetic `broker_close` signal — while the exit signal that actually owns
the broker order id looked unfilled, and every restart's
`reconcile_executions` re-fetched the deal, hit the dedupe key already owned
by the synthetic signal, and logged `ERROR` "Dedupe key collision across
signals ... the fill is NOT stored".

The adapter now attributes a fill whose `clientOrderId` names no signal by
its **broker order id** instead: the in-memory order→signal map first, then
the `broker_order_id` persisted on the signal row — and only when that
signal's metadata marks it as an exit **the way the ledger defines one**
(`exit_only` or `risk_sizing_mode=exit_only` — `live_runner.ledger.store.
is_exit_only_signal_metadata`, the same predicate `_position_lot_entries`
uses, so a fill can never be attributed onto a signal the ledger would count
as an entry). A fill arriving while its close submit is
still in flight (order id not yet persisted) is retained for reconciliation
rather than booked as a broker-side close; the pending mark expires after
`_PENDING_CLOSE_POSITION_TTL_SECONDS` (1 h) so a stuck submit cannot hold a
genuine broker close forever. An order id no exit signal owns still takes
the ordinary broker-side close path.

**SL/TP closes that echo an entry's `clientOrderId` (#519).** A broker-side
SL/TP close order can carry the *entry* order's `clientOrderId`, so its fill
resolves to the entry signal — and before the fix the order's cumulative cap
then swallowed the close as a "duplicate" until the next reconnect. A deal
that closes position volume may now be booked as an ordinary fill only when
order identity does not disprove the resolved signal — the fill's broker
order id is not proven to be another order
(`live_runner/ctrader_adapter.py::CTraderLiveAdapter._resolved_signal_owns_fill_order`),
which also keeps a netted book's own opposite-direction entry fills on their
entry signal — or when the signal is an exit-only signal of THIS account
(`live_runner/ctrader_adapter.py::CTraderLiveAdapter._position_close_exit_claim`).
Anything else takes the broker-close path and logs
`Persisted cTrader broker-side position close fill` against the position's
real opener — that log line for an SL/TP close of a platform-opened position
is this path working, not a misattribution.

**New failure surface (#519).** Every SL/TP close now runs the broker-close
attribution inside the fill listener, which reads the position's order list
from the broker. A transient read failure flags the deal once
(`position_orders_unreadable`) and parks the fill for reconciliation
budget-free — it does not spend the retry budget that would otherwise end
the listener; other unattributable causes still retain against the retry
budget, and exhausting it raises the usual "broker reconciliation is
required" error.

An ambiguous opener (several opening orders on a netted book) or a
proven-foreign close flags `ledger_reconciliation_required` and is retried
by the reconcile pass, never guessed into a ledger.

**Repairing rows written before the fix.** Fills already booked as synthetic
`broker_close` signals whose executions carry a `broker_order_id` owned by
exactly one exit signal on the same deployment are moved onto that signal by
`scripts/repair_ctrader_close_attribution.py`. The ledger stays identical —
the moved fill keeps quantity, price, timestamp and broker order id, and a
`parent_signal_id` stamp is written on the owner only when it is needed to
keep crediting the same entry; anything ambiguous (no unique owner, a
non-exit owner, an action/symbol/attribution conflict, an owner that already
carries fills the stamp would re-attribute) is refused and reported, never
guessed. A `broker_close` signal emptied by the repair is deleted — its id
is deterministic, so a genuine broker-side close recreates it on demand.
Every applied repair writes a `live_control_audit` row
(`action=broker_close_attribution_repair`).

```bash
# Report only - writes no data (init_db can still apply pending schema
# migrations, so run it on a quiesced daemon like any other process start):
uv run python -m scripts.repair_ctrader_close_attribution

# Apply the moves, stamps, deletions and audit rows in one transaction:
uv run python -m scripts.repair_ctrader_close_attribution --apply
```

**Operator steps, in order:**

1. **Deploy this build and restart the daemon FIRST.** An old build keeps
   mis-booking every new cTrader close as it arrives; repairing before the
   new attribution code is live just refills the same hole. Until the
   repair runs, the restarted daemon keeps logging the "Dedupe key
   collision" ERROR for the already-mis-booked rows on every reconcile -
   that is expected and harmless; `--apply` is what stops it.
2. **Stop the daemon** before touching the database.
3. Take a `.backup` of `backtests.db` while it is stopped (the script's own
   snapshot discipline applies: copy, dry-run, review, apply).
4. Run the dry-run and review the report (see below), then
   `uv run python -m scripts.repair_ctrader_close_attribution --apply`.
   The report is printed as JSON on **stdout**; log lines go to **stderr**,
   so `... | jq` works.
5. **Start the daemon** and re-run the dry-run afterwards: an applied
   repair reports zero moves.

`moves` keeps growing until step 1's deploy lands - the running old build
mis-books each new cTrader close as it arrives (11 moves on the
2026-11-26 database copy). Expect the count to be at least that, and check
that every row has the same shape: an exit-only `sell` owner and a
`parent_signal_id` stamp equal to the synthetic close's parent.

Review the dry-run report first: `moves` lists each fill that would change
owner, `metadata_updates` each `parent_signal_id` stamp, `deleted_signals`
each emptied synthetic signal, and `refusals`/`unmatched` the rows left
untouched with their reasons (`ambiguous_owner`, `owner_not_exit_signal`,
`action_mismatch`, `symbol_mismatch`, `attribution_conflict`,
`conflicting_parents`, `owner_has_other_fills`,
`would_be_attributed_by_repair`, `no_same_deployment_owner`,
`empty_broker_order_id`). `no_same_deployment_owner` rows are usually
genuine broker-side closes (SL/TP, flatten, manual) and need no action;
the other refused and unmatched rows need a human decision. The script is
safe to re-run — an applied repair is a no-op the second time.

## Release / rollback

The live state that must survive a deploy is the SQLite database (`live_executions`, the
ledgers, `live_deployments`, `schema_data_migrations`). `scripts/db_backup.py` backs it up and
restores it; run it from the repo root with the same `.env`/`DATA_DIR` the daemon uses.

### Backup

```bash
uv run python -m scripts.db_backup backup          # snapshot now, keep 14
uv run python -m scripts.db_backup backup --keep 30
uv run python -m scripts.db_backup list            # what is retained
uv run python -m scripts.db_backup verify <file>   # integrity + applied migrations
```

Backups use the SQLite online backup API (`pages=-1`, one step under a single read
transaction), so they are **safe while the daemon runs** - the copy is always a consistent
committed-state snapshot, no stop needed. Files land in `<db parent>/backups/<db file
name>-<UTC stamp>.db` - `<DATA_DIR>/backups/backtests.db-<UTC stamp>.db` for the default
database, or pass `--backup-dir` to choose another directory - one self-contained file each
(rollback-journal mode), rotating to `--keep` per database *within that directory*. Schedule
it (cron/systemd timer) independently of deploys; the release procedure below takes one
explicitly anyway, and pre-deploy snapshots should go to their own `--backup-dir` (or be
copied off-box) so daily rotation cannot prune the backup a rollback past a migration needs.

### Restore

```bash
uv run python -m scripts.db_backup restore <backup-file>
```

Restore **refuses while the database may be in use** and exits 2. Before overwriting, it
holds the daemon's single-instance lock for the whole operation (so no daemon can start
mid-restore), proves no other process has the database open by switching it to
rollback-journal mode - which fails while the viewer, a smoke run, or any other connection
holds it - takes a safety snapshot of the current database into the same backup directory
(skip with `--no-safety-snapshot`), verifies the backup (`PRAGMA quick_check`), stages the
restore beside the target, and swaps it in with `os.replace` - a failed copy never leaves a
half-written database, and stale `-wal`/`-shm`/`-journal` sidecars are removed first so old
frames cannot replay over the restored file. It prints the `schema_data_migrations` delta
between the backup and the pre-restore database; read it before starting any build.

The guard works in three layers:

* **Single-instance lock.** Once the daemon lock from PR #313
  (`shared/single_instance.py`, `<db>.lock` next to the database file) is on main, the script
  uses it; until then it holds the same `flock` inline on the same file. Either way the lock
  is *held* through the swap, not just probed.
* **Process scan.** The script scans the process table for a `live_runner.daemon` command
  line (`ps` on Linux/macOS, PowerShell CIM on Windows) and refuses when one is found,
  whatever the lock reports: during the first release after #313 the running daemon is an old
  build that never takes the lock, and a daemon on another `DATABASE_URL` cannot be told
  apart from one on this database. If you are certain the found process trades a different
  database, re-run with `--force` (the override is logged to stderr). Check what the guard
  sees with `python -m scripts.db_backup status`.
* **Open-database probe.** `PRAGMA journal_mode=DELETE` on the live file fails while any
  other process - the viewer above all - has it open, because `os.replace` would strand that
  connection on the unlinked inode and its later commits would be silently lost. **Stop the
  viewer and every process using the database before restoring**; `--force` overrides this
  too, with the same data-loss risk as a live daemon.

### Release procedure

1. **Stop** the daemon (SIGINT/SIGTERM; confirm no `live_runner.daemon` process remains and
   `db_backup status` shows a free lock) **and stop the viewer and every other process using
   the database** - restore refuses while any of them holds it open.
2. **Backup**: `python -m scripts.db_backup backup` - for a risky deploy take it into a
   dedicated directory (`--backup-dir <dir>`) or copy the file off-box; the default backup
   dir is local disk only and its `--keep` rotation will eventually prune it.
3. **Deploy** the new build.
4. **Migrate**: the first `init_db` runs schema and one-way data migrations exactly once
   (recorded in `schema_data_migrations`). There is no separate migrate step - do not start two
   builds side by side across a migration boundary (see #205 below).
5. **Start** the daemon, then verify fills/ledgers reconcile (`reconcile_executions`).

### Rollback

* **Code-only rollback** (no data migration ran): stop, check out the previous build, start.
  Safe at any time.
* **Data rollback**: stop everything on the database (daemon *and* viewer),
  `python -m scripts.db_backup restore <pre-deploy backup>`, then **before starting anything**
  reconcile the restored state against the broker: the restore rolls the database back to the
  backup, so orders, fills and positions created since are invisible to it - compare broker
  positions and open orders with the restored DB, flatten or manually reconcile anything newer
  than the backup, and confirm no signal source will re-ingest post-backup messages (a replay
  would create duplicate live orders; signal-ingestion cursors written after the backup are
  gone too). Only then start the build that matches the backup's schema. The restore prints
  which `schema_data_migrations` the backup lacks; the next `init_db` re-applies them, which
  is only correct if the backup predates them. Note the ledger does not see every data
  change: the #205-style commission backfill rewrites rows without a
  `schema_data_migrations` marker, so "no migration ran" cannot be read off the ledger alone.
* **One-way migrations cannot be rolled back by an old build.** The #205 commission-sign
  migration and the other `schema_data_migrations` entries transform data in place; an old build
  starting on a migrated database misreads it (e.g. a raw negative cTrader charge is
  indistinguishable from a new-convention rebate). To go back past one, restore a backup taken
  *before* that migration and accept losing every fill written since. `live_executions` can
  only be rebuilt through reconciliation for fills whose signal the backup already contains -
  `reconcile_executions` walks local `live_signals`, so orders created after the backup have
  no local signal and stay invisible; the broker remains the source of truth for those, per
  the reconciliation steps above.

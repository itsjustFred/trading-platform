#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  if command -v sudo >/dev/null 2>&1; then
    echo "Root privileges are required to write systemd unit files. Re-running with sudo..."
    exec sudo bash "$0" "$@"
  fi
  echo "Error: run this script as root (or install sudo)." >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
SERVICE_USER="${SUDO_USER:-${USER:-ubuntu}}"

if [[ ! -d "${PROJECT_ROOT}/frontend" ]]; then
  echo "Error: frontend directory not found at ${PROJECT_ROOT}/frontend" >&2
  exit 1
fi

if [[ ! -x "${PROJECT_ROOT}/.venv/bin/python" || ! -x "${PROJECT_ROOT}/.venv/bin/uvicorn" ]]; then
  echo "Warning: missing expected virtualenv executables in ${PROJECT_ROOT}/.venv/bin" >&2
  echo "Services are still generated; install dependencies before starting services." >&2
fi

# Ops alerts (#304, docs/live-deploy-runbook.md "Ops Alert Channel"): every unit
# below names trading-alert@.service in OnFailure=, which pages the operator
# through scripts/ops/notify_unit_failure.py. systemd runs OnFailure= only when a
# unit ends up "failed" for good, NOT on every crash that Restart= absorbs. With
# Restart=always and RestartSec=5 the default start limit (5 starts in 10 s) can
# never be reached - a crash-looping unit would restart forever, silently - so the
# limit is set explicitly: START_LIMIT_BURST starts within START_LIMIT_INTERVAL_SEC
# put the unit in "failed" (Result=start-limit-hit), which fires OnFailure=. The
# unit then STAYS stopped until the operator runs
# "systemctl reset-failed <unit> && systemctl start <unit>"; that is the point,
# a restart loop needs a human. A daemon that runs longer than the interval
# between crashes is not caught here (it pages through its own ERROR alerts).
# tests/test_ops_systemd_units.py pins all of this.
START_LIMIT_INTERVAL_SEC=600
START_LIMIT_BURST=5

cat <<EOF > /etc/systemd/system/trading-backend.service
[Unit]
Description=Trading Platform Backend (FastAPI)
After=network.target
OnFailure=trading-alert@%n.service
StartLimitIntervalSec=${START_LIMIT_INTERVAL_SEC}
StartLimitBurst=${START_LIMIT_BURST}

[Service]
Type=simple
User=${SERVICE_USER}
WorkingDirectory=${PROJECT_ROOT}
Environment=PATH=${PROJECT_ROOT}/.venv/bin:/usr/bin:/bin
EnvironmentFile=${PROJECT_ROOT}/.env
ExecStart=${PROJECT_ROOT}/.venv/bin/uvicorn viewer.main:app --host 0.0.0.0 --port 5556 --no-access-log
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

# Worst-case graceful shutdown: 30 s drain + 20 s per bounded cleanup phase
# (6 phases) + the daemon's own tail inside run_daemon (the bounded worker
# join, WORKER_JOIN_TIMEOUT_SECONDS 30 s, and the bounded alert-sink flush,
# SHUTDOWN_FLUSH_SECONDS 2 s) = live_runner.shutdown.WORST_CASE_SHUTDOWN_SECONDS,
# 182 s, plus the bounded exit path that runs after the daemon has reported
# its verdict (live_runner.shutdown.EXIT_PATH_TIMEOUT_SECONDS, 2 s, then the
# bounded Sentry flush in live_runner.shutdown.SENTRY_FLUSH_TIMEOUT_SECONDS,
# 2 s): 186 s in all.
# systemd's default TimeoutStopSec is 90 s, which SIGKILLs the daemon before it
# can finish the drain and report its exit code - the operator's only signal
# that a broker outcome was left unknown (docs/live-deploy-runbook.md,
# "Stopping the daemon"). 240 s covers the whole 186 s window;
# tests/test_shutdown_budget_contract.py pins that against the constants.

cat <<EOF > /etc/systemd/system/trading-daemon.service
[Unit]
Description=Trading Live Daemon (Broker + Signal Sources)
After=network.target trading-backend.service
OnFailure=trading-alert@%n.service
StartLimitIntervalSec=${START_LIMIT_INTERVAL_SEC}
StartLimitBurst=${START_LIMIT_BURST}

[Service]
Type=simple
User=${SERVICE_USER}
WorkingDirectory=${PROJECT_ROOT}
Environment=PATH=${PROJECT_ROOT}/.venv/bin:/usr/bin:/bin
EnvironmentFile=${PROJECT_ROOT}/.env
EnvironmentFile=-${PROJECT_ROOT}/.accounts.env
ExecStart=${PROJECT_ROOT}/.venv/bin/python -m live_runner.daemon
Restart=always
RestartSec=5
# A refused start (live_runner.daemon_cli.EXIT_START_REFUSED, exit 5) means the
# DATABASE_URL itself is unusable or the event loop cannot expose a verifiable
# default executor: every retry fails identically, so restarting would loop
# every RestartSec and turn one misconfiguration into an alert storm. Other
# exits keep restarting - a second-instance refusal self-heals the moment the
# lock holder dies.
RestartPreventExitStatus=5
TimeoutStopSec=240

[Install]
WantedBy=multi-user.target
EOF

cat <<EOF > /etc/systemd/system/trading-frontend.service
[Unit]
Description=Trading Platform Frontend
After=network.target
OnFailure=trading-alert@%n.service
StartLimitIntervalSec=${START_LIMIT_INTERVAL_SEC}
StartLimitBurst=${START_LIMIT_BURST}

[Service]
Type=simple
User=${SERVICE_USER}
WorkingDirectory=${PROJECT_ROOT}/frontend
ExecStart=/usr/bin/npx serve -s dist -l 3000
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

# The failure notifier OnFailure= starts: a template, %i is the failed unit's name
# (OnFailure= passes %n, so trading-alert@trading-daemon.service.service). It carries no OnFailure= of its own, so a
# broken webhook cannot loop. A missing OPS_ALERT_WEBHOOK_URL exits 0 ("alerting
# disabled"); a failed delivery exits 1 and shows in "systemctl --failed".
cat <<EOF > /etc/systemd/system/trading-alert@.service
[Unit]
Description=Ops alert: %i entered the failed state

[Service]
Type=oneshot
User=${SERVICE_USER}
WorkingDirectory=${PROJECT_ROOT}
Environment=PATH=${PROJECT_ROOT}/.venv/bin:/usr/bin:/bin
EnvironmentFile=${PROJECT_ROOT}/.env
EnvironmentFile=-${PROJECT_ROOT}/.accounts.env
ExecStart=${PROJECT_ROOT}/.venv/bin/python -m scripts.ops.notify_unit_failure %i
TimeoutStartSec=30
EOF

# The dead-man check: a dead or hung daemon cannot page about itself, so the daemon
# touches shared.heartbeat.heartbeat_path() and this oneshot, run every minute by the
# timer below, alerts once per stale episode and once on recovery. It reads the same
# .env as the daemon so both resolve the same DAEMON_HEARTBEAT_* settings. It has no
# OnFailure=: a failing timer-run unit would re-fire it every minute with no dedup;
# a checker failure (exit 1) is visible in "systemctl --failed" instead.
cat <<EOF > /etc/systemd/system/trading-daemon-heartbeat.service
[Unit]
Description=Trading Live Daemon heartbeat check (alerts when the daemon is dead or hung)

[Service]
Type=oneshot
User=${SERVICE_USER}
WorkingDirectory=${PROJECT_ROOT}
Environment=PATH=${PROJECT_ROOT}/.venv/bin:/usr/bin:/bin
EnvironmentFile=${PROJECT_ROOT}/.env
EnvironmentFile=-${PROJECT_ROOT}/.accounts.env
ExecStart=${PROJECT_ROOT}/.venv/bin/python -m scripts.ops.check_daemon_heartbeat
TimeoutStartSec=60
EOF

# OnBootSec must exceed the stale threshold (shared.heartbeat.DEFAULT_STALE_SECONDS,
# 300 s) plus the daemon's startup: a pre-reboot heartbeat file is hours old, so an
# earlier first check would page "daemon is dead" and then "recovered" on every reboot
# whose daemon start (live-DB migrations, broker connects) outlasts it.
cat <<EOF > /etc/systemd/system/trading-daemon-heartbeat.timer
[Unit]
Description=Run the Trading Live Daemon heartbeat check every minute

[Timer]
OnBootSec=6min
OnUnitActiveSec=1min
AccuracySec=10s
Unit=trading-daemon-heartbeat.service

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload

echo "Systemd unit files created/updated:"
echo "  /etc/systemd/system/trading-backend.service"
echo "  /etc/systemd/system/trading-daemon.service"
echo "  /etc/systemd/system/trading-frontend.service"
echo "  /etc/systemd/system/trading-alert@.service"
echo "  /etc/systemd/system/trading-daemon-heartbeat.service"
echo "  /etc/systemd/system/trading-daemon-heartbeat.timer"
echo
echo "Project root: ${PROJECT_ROOT}"
echo "Service user: ${SERVICE_USER}"
echo
echo "Next steps:"
echo "  sudo systemctl enable --now trading-backend.service trading-daemon.service trading-frontend.service"
echo "  sudo systemctl status trading-backend.service trading-daemon.service trading-frontend.service --no-pager"
echo
echo "Ops alerts (set OPS_ALERT_WEBHOOK_URL in ${PROJECT_ROOT}/.env or .accounts.env first):"
echo "  sudo systemctl enable --now trading-daemon-heartbeat.timer"
echo "  sudo systemctl start trading-alert@trading-daemon.service.service   # sends one test alert; OnFailure= needs no enabling"
if ! grep -qs '^OPS_ALERT_WEBHOOK_URL=.' "${PROJECT_ROOT}/.env" "${PROJECT_ROOT}/.accounts.env"; then
  echo
  echo "WARNING: OPS_ALERT_WEBHOOK_URL is not set in ${PROJECT_ROOT}/.env or .accounts.env."
  echo "  Without it nothing pages, and a crash-looping unit now ends 'failed' and STAYS stopped"
  echo "  (StartLimitBurst) with no notification. Set it before enabling these units."
fi

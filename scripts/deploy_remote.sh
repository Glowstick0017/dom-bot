#!/usr/bin/env bash
set -euo pipefail

REMOTE="${DOMBOT_REMOTE:-robbie@192.168.0.39}"
REMOTE_DIR="${DOMBOT_REMOTE_DIR:-/home/robbie/dombot}"
SESSION="${DOMBOT_SESSION:-dom-bot}"
RUN_TESTS=1
INCLUDE_STATE=0
INCLUDE_SECRETS=0
TAIL_LINES=25
RUNTIME="${DOMBOT_RUNTIME:-auto}"
CREATE_BACKUP=1

usage() {
  cat <<'USAGE'
Usage: scripts/deploy_remote.sh [options]

Deploy code to the remote bot host, back up live state, install dependencies,
run checks, and restart the bot.

Options:
  --remote USER@HOST       SSH target. Default: robbie@192.168.0.39
  --dir PATH               Remote directory. Default: /home/robbie/dombot
  --session NAME           tmux session. Default: dom-bot
  --runtime MODE           auto, systemd, or tmux. Default: auto
  --skip-tests             Do not run pytest on the remote host
  --skip-backup            Do not create a remote SQLite/attachment backup
  --include-state          Also copy SQLite DB, logs, attachments, and pid file
  --include-secrets        Also copy keys.txt and .env
  --tail-lines N           Log lines to show after restart. Default: 25
  -h, --help               Show this help

By default, live server state and secrets are preserved on the remote host.
Use --include-state only for a first-time migration or explicit state restore.
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --remote)
      REMOTE="$2"
      shift 2
      ;;
    --dir)
      REMOTE_DIR="$2"
      shift 2
      ;;
    --session)
      SESSION="$2"
      shift 2
      ;;
    --runtime)
      RUNTIME="$2"
      shift 2
      ;;
    --skip-tests)
      RUN_TESTS=0
      shift
      ;;
    --skip-backup)
      CREATE_BACKUP=0
      shift
      ;;
    --include-state)
      INCLUDE_STATE=1
      shift
      ;;
    --include-secrets)
      INCLUDE_SECRETS=1
      shift
      ;;
    --tail-lines)
      TAIL_LINES="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONTROL_PATH="$(mktemp -u "${TMPDIR:-/tmp}/dombot-ssh.XXXXXX")"
MASTER_ACTIVE=0
SSH_OPTS=(
  -o ControlMaster=auto
  -o ControlPath="$CONTROL_PATH"
  -o ControlPersist=10m
  -o StreamLocalBindUnlink=yes
)

ssh_cmd() {
  if [[ "${#SSH_OPTS[@]}" -gt 0 ]]; then
    ssh "${SSH_OPTS[@]}" "$REMOTE" "$@"
  else
    ssh "$REMOTE" "$@"
  fi
}

scp_cmd() {
  if [[ "${#SSH_OPTS[@]}" -gt 0 ]]; then
    scp "${SSH_OPTS[@]}" "$@"
  else
    scp "$@"
  fi
}

cleanup() {
  if [[ "$MASTER_ACTIVE" -eq 1 ]]; then
    ssh -o ControlPath="$CONTROL_PATH" -O exit "$REMOTE" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

EXCLUDES=(
  --exclude ".venv/"
  --exclude "__pycache__/"
  --exclude "*.pyc"
  --exclude ".pytest_cache/"
  --exclude ".ruff_cache/"
  --exclude ".DS_Store"
  --exclude "._*"
  --exclude "dom_bot.egg-info/"
  --exclude "backups/"
)

if [[ "$INCLUDE_STATE" -eq 0 ]]; then
  EXCLUDES+=(
    --exclude "attachments/"
    --exclude "dom_bot.sqlite3"
    --exclude "dom_bot.log"
    --exclude "dom_bot.pid"
  )
fi

if [[ "$INCLUDE_SECRETS" -eq 0 ]]; then
  EXCLUDES+=(
    --exclude ".env"
    --exclude "keys.txt"
  )
fi

echo "Deploying $ROOT to $REMOTE:$REMOTE_DIR"
echo "Opening SSH control connection..."
if ssh "${SSH_OPTS[@]}" "$REMOTE" "true"; then
  MASTER_ACTIVE=1
else
  echo "Could not open a persistent SSH connection; continuing with per-command SSH."
  SSH_OPTS=()
fi

ssh_cmd "mkdir -p '$REMOTE_DIR'"

if [[ "$CREATE_BACKUP" -eq 1 ]]; then
  echo "Creating remote state backup..."
  REMOTE_BACKUP=$(
    cat <<EOF
set -euo pipefail
cd '$REMOTE_DIR'
STAMP=\$(date -u +%Y%m%dT%H%M%SZ)
BACKUP_DIR="backups/\$STAMP"
mkdir -p "\$BACKUP_DIR"
if [[ -f dom_bot.sqlite3 ]]; then
  cp dom_bot.sqlite3 "\$BACKUP_DIR/dom_bot.sqlite3"
fi
if [[ -f dom_bot.log ]]; then
  cp dom_bot.log "\$BACKUP_DIR/dom_bot.log"
fi
if [[ -d attachments ]]; then
  tar -czf "\$BACKUP_DIR/attachments.tar.gz" attachments
fi
find backups -mindepth 1 -maxdepth 1 -type d | sort | head -n -20 | xargs -r rm -rf
echo "backup: \$BACKUP_DIR"
EOF
  )
  ssh_cmd "bash -s" <<<"$REMOTE_BACKUP"
fi

if command -v rsync >/dev/null 2>&1 && ssh_cmd "command -v rsync >/dev/null 2>&1"; then
  echo "Syncing files with rsync..."
  RSYNC_RSH="ssh"
  if [[ ${#SSH_OPTS[@]} -gt 0 ]]; then
    RSYNC_RSH="ssh -o ControlMaster=auto -o ControlPath=$CONTROL_PATH -o ControlPersist=10m"
  fi
  rsync -az --delete "${EXCLUDES[@]}" -e "$RSYNC_RSH" "$ROOT/" "$REMOTE:$REMOTE_DIR/"
else
  echo "rsync is unavailable locally or remotely; using tar/scp fallback..."
  ARCHIVE="$(mktemp -t dombot-deploy.XXXXXX.tar.gz)"
  tar -czf "$ARCHIVE" "${EXCLUDES[@]}" -C "$ROOT" .
  scp_cmd "$ARCHIVE" "$REMOTE:/tmp/dombot-deploy.tar.gz"
  rm -f "$ARCHIVE"
  ssh_cmd "tar -xzf /tmp/dombot-deploy.tar.gz -C '$REMOTE_DIR' && rm -f /tmp/dombot-deploy.tar.gz"
fi

echo "Installing dependencies and running checks..."
REMOTE_TESTS=$(
  cat <<EOF
set -euo pipefail
cd '$REMOTE_DIR'
find . -name '._*' -delete
if ! command -v pdftotext >/dev/null 2>&1; then
  echo "warning: pdftotext is not installed; PDF indexing will use the slower pypdf fallback."
  echo "         Install poppler-utils on Linux to enable the faster extraction path."
fi
python3 -m venv .venv
.venv/bin/python -m pip install -U pip setuptools wheel
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python -m compileall dom_bot tests
.venv/bin/python - <<'PY'
from dom_bot.config import load_settings

load_settings()
print("config ok")
PY
if [[ "$RUN_TESTS" -eq 1 ]]; then
  .venv/bin/python -m pytest
fi
EOF
)
ssh_cmd "bash -s" <<<"$REMOTE_TESTS"

echo "Restarting bot..."
REMOTE_RESTART=$(
  cat <<EOF
set -euo pipefail
cd '$REMOTE_DIR'
MARKER="deploy-restart-\$(date -u +%Y%m%dT%H%M%SZ)"
printf '\\n=== %s ===\\n' "\$MARKER" >> dom_bot.log
USE_SYSTEMD=0
if [[ '$RUNTIME' == 'systemd' || '$RUNTIME' == 'auto' ]]; then
  if command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
    mkdir -p "\$HOME/.config/systemd/user"
    cat > "\$HOME/.config/systemd/user/dombot.service" <<SERVICE
[Unit]
Description=Dom Bot
After=network-online.target

[Service]
Type=simple
WorkingDirectory=$REMOTE_DIR
ExecStart=$REMOTE_DIR/.venv/bin/dom-bot
Restart=always
RestartSec=10
StandardOutput=append:$REMOTE_DIR/dom_bot.log
StandardError=append:$REMOTE_DIR/dom_bot.log

[Install]
WantedBy=default.target
SERVICE
    systemctl --user daemon-reload
    systemctl --user enable dombot.service >/dev/null
    tmux kill-session -t '$SESSION' >/dev/null 2>&1 || true
    systemctl --user restart dombot.service
    USE_SYSTEMD=1
  elif [[ '$RUNTIME' == 'systemd' ]]; then
    echo "Requested systemd runtime, but user systemd is unavailable." >&2
    exit 1
  fi
fi
if [[ "\$USE_SYSTEMD" -eq 0 ]]; then
  systemctl --user stop dombot.service >/dev/null 2>&1 || true
  tmux kill-session -t '$SESSION' >/dev/null 2>&1 || true
  tmux new-session -d -s '$SESSION' '.venv/bin/dom-bot >> dom_bot.log 2>&1'
fi
sleep 8
if [[ "\$USE_SYSTEMD" -eq 1 ]]; then
  systemctl --user --no-pager --full status dombot.service | tail -n 12
else
  tmux has-session -t '$SESSION'
fi
tail -n '$TAIL_LINES' dom_bot.log
if awk "/=== \$MARKER ===/{seen=1; next} seen" dom_bot.log | grep -Eq 'Traceback|TypeError'; then
  echo "Bot startup wrote an error after restart." >&2
  exit 1
fi
EOF
)
ssh_cmd "bash -s" <<<"$REMOTE_RESTART"

echo "Deploy complete."

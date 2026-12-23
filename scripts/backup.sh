#!/usr/bin/env bash
# Back up runs/ (every review) into Google Drive for desktop or LITREVIEW_BACKUP_DIR.
#
#   ./scripts/backup.sh run           # copy now (safe while reviews are running)
#   ./scripts/backup.sh install       # schedule daily via launchd
#   ./scripts/backup.sh uninstall     # remove the schedule
#   ./scripts/backup.sh status        # show destination, schedule, last run
#   ./scripts/backup.sh restore       # print how to restore from the backup
#   ./scripts/backup.sh repair-modes  # make backup folders group-readable again
#
# Never deletes. Dest: LITREVIEW_BACKUP_DIR. Source: LITREVIEW_RUNS_DIR.
# Copy uses mkdir+cp so RestrictSUIDSGID=yes does not make rsync exit 23.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="${LITREVIEW_RUNS_DIR:-${REPO_ROOT}/runs}"
LABEL="com.litreview.runs-backup"
PLIST="${HOME}/Library/LaunchAgents/${LABEL}.plist"
LOG="${HOME}/Library/Logs/litreview-backup.log"
INTERVAL_SECONDS=86400

log() { printf '%s %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }

default_dest() {
  local drive
  for drive in "${HOME}"/Library/CloudStorage/GoogleDrive-*; do
    case "${drive}" in *"("*) continue ;; esac
    if [[ -d "${drive}/My Drive" ]]; then
      printf '%s\n' "${drive}/My Drive/PROJECTS/Literature Review Assistant/runs-backup"
      return 0
    fi
  done
  return 1
}

resolve_dest() {
  if [[ -n "${LITREVIEW_BACKUP_DIR:-}" ]]; then
    printf '%s\n' "${LITREVIEW_BACKUP_DIR}"
  elif ! default_dest; then
    echo "Google Drive for desktop is not mounted under ~/Library/CloudStorage; set LITREVIEW_BACKUP_DIR." >&2
    exit 1
  fi
}

# Copy regular files and directories without chmod. Safe under RestrictSUIDSGID.
copy_runs_tree() {
  local src="$1" dest="$2" path rel target
  mkdir -p "${dest}"
  while IFS= read -r -d '' path; do
    rel="${path#"${src}/"}"
    if [[ -d "${path}" && ! -L "${path}" ]]; then
      mkdir -p "${dest}/${rel}"
    elif [[ -f "${path}" && ! -L "${path}" ]]; then
      case "$(basename "${path}")" in
        *.db|*.db-wal|*.db-shm|*.db-journal|.DS_Store|*.partial) continue ;;
      esac
      target="${dest}/${rel}"
      mkdir -p "$(dirname "${target}")"
      cp "${path}" "${target}"
    fi
  done < <(find "${src}" -mindepth 1 -print0)
}

snapshot_sqlite() {
  local src="$1" dest="$2" db rel target tmp
  SNAPSHOT_COUNT=0
  while IFS= read -r -d '' db; do
    rel="${db#"${src}/"}"
    target="${dest}/${rel}"
    mkdir -p "$(dirname "${target}")"
    tmp="${target}.partial"
    if sqlite3 "${db}" ".timeout 10000" ".backup '${tmp//\'/\'\'}'"; then
      mv -f "${tmp}" "${target}"
      SNAPSHOT_COUNT=$((SNAPSHOT_COUNT + 1))
    else
      rm -f "${tmp}"
      log "WARN: could not snapshot ${rel}"
    fi
  done < <(find "${src}" -type f -name '*.db' -print0)
}

cmd_run() {
  local dest
  dest="$(resolve_dest)"
  [[ -d "${SRC}" ]] || { echo "No runs/ directory at ${SRC}" >&2; exit 1; }
  mkdir -p "${dest}"
  log "backup start: ${SRC} -> ${dest}"

  copy_runs_tree "${SRC}" "${dest}"
  snapshot_sqlite "${SRC}" "${dest}"

  date '+%Y-%m-%d %H:%M:%S' > "${dest}/.last_backup"
  log "backup done: ${SNAPSHOT_COUNT} database(s) snapshotted"
}

# Restore group read/execute on a backup tree left as 2700 by a failed rsync.
# Must run outside RestrictSUIDSGID: that filter blocks chmod on setgid dirs.
cmd_repair_modes() {
  local dest path
  dest="$(resolve_dest)"
  [[ -d "${dest}" ]] || { echo "No backup directory at ${dest}" >&2; exit 1; }
  if ! chmod u+rwx,g+rwx "${dest}"; then
    echo "repair-modes cannot chmod ${dest}. Run outside the hardened backup unit (RestrictSUIDSGID blocks chmod on setgid folders)." >&2
    exit 1
  fi
  while IFS= read -r -d '' path; do
    if [[ -d "${path}" && ! -L "${path}" ]]; then
      chmod u+rwx,g+rwx "${path}"
    elif [[ -f "${path}" && ! -L "${path}" ]]; then
      chmod u+rw,g+rw "${path}"
    fi
  done < <(find "${dest}" -mindepth 1 -print0)
  log "repair-modes done: ${dest}"
}

cmd_install() {
  local dest
  dest="$(resolve_dest)"
  mkdir -p "$(dirname "${PLIST}")" "$(dirname "${LOG}")"
  cat > "${PLIST}" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>${LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>${REPO_ROOT}/scripts/backup.sh</string>
    <string>run</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict><key>LITREVIEW_BACKUP_DIR</key><string>${dest}</string></dict>
  <key>StartInterval</key><integer>${INTERVAL_SECONDS}</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>${LOG}</string>
  <key>StandardErrorPath</key><string>${LOG}</string>
</dict>
</plist>
PLIST
  launchctl bootout "gui/$(id -u)/${LABEL}" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "${PLIST}"
  echo "Scheduled every $((INTERVAL_SECONDS / 3600))h -> ${dest}"
  echo "Log: ${LOG}"
}

cmd_uninstall() {
  launchctl bootout "gui/$(id -u)/${LABEL}" 2>/dev/null || true
  rm -f "${PLIST}"
  echo "Schedule removed (backup files in Drive are kept)."
}

cmd_status() {
  local dest
  dest="$(resolve_dest)"
  echo "Source:      ${SRC}"
  echo "Destination: ${dest}"
  if [[ -f "${dest}/.last_backup" ]]; then echo "Last backup: $(cat "${dest}/.last_backup")"; else echo "Last backup: never"; fi
  if launchctl print "gui/$(id -u)/${LABEL}" >/dev/null 2>&1; then echo "Schedule:    installed (every $((INTERVAL_SECONDS / 3600))h)"; else echo "Schedule:    not installed"; fi
  [[ -f "${LOG}" ]] && { echo "Recent log:"; tail -n 3 "${LOG}"; }
}

cmd_restore() {
  local dest
  dest="$(resolve_dest)"
  cat <<EOF
Restore reviews from the Drive backup (stop the API first so no run is writing):
  ./scripts/ops_pm2.sh restart --backend-only   # after the copy below
  rsync -a --ignore-existing "${dest}/" "${SRC}/"
--ignore-existing only adds missing runs; it never overwrites local files.
EOF
}

case "${1:-help}" in
  run) cmd_run ;;
  install) cmd_install ;;
  uninstall) cmd_uninstall ;;
  status) cmd_status ;;
  restore) cmd_restore ;;
  repair-modes) cmd_repair_modes ;;
  help | -h | --help) sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//' ;;
  *) echo "Unknown command: $1" >&2; sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 2 ;;
esac

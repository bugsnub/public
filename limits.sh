#!/bin/sh
#
# limits.sh - Raise file, inotify and kernel limits on Linux and macOS.
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/bugsnub/public/main/limits.sh | sh
#   curl -fsSL https://raw.githubusercontent.com/bugsnub/public/main/limits.sh | sh -s -- --dry-run
#
# Safe to re-run: managed files are backed up before they change, and limits
# that are already higher than the values below are kept.
#
# Plain POSIX sh, because some systems (such as Alpine) do not ship bash.

set -eu

# ------------------------------------------------------------------------------
# Configuration
# ------------------------------------------------------------------------------
SCRIPT_URL="https://raw.githubusercontent.com/bugsnub/public/main/limits.sh"
NOFILE=1048576
MACOS_PLIST="/Library/LaunchDaemons/com.bugsnub.limits.plist"

DRY_RUN=false
DISABLE_IPV6=false
RESTART=false

OS="$(uname -s)"
STAMP="$(date +%Y%m%d-%H%M%S)"
WARNINGS=0
TMP_DIR=""

# ------------------------------------------------------------------------------
# Logging
# ------------------------------------------------------------------------------
setup_colors() {
  RESET="" BOLD="" DIM="" RED="" GREEN="" YELLOW="" BLUE="" MAGENTA=""
  if [ -z "${NO_COLOR:-}" ] && [ -t 1 ] && [ "${TERM:-dumb}" != "dumb" ]; then
    esc="$(printf '\033')"
    RESET="${esc}[0m" BOLD="${esc}[1m" DIM="${esc}[2m" RED="${esc}[31m"
    GREEN="${esc}[32m" YELLOW="${esc}[33m" BLUE="${esc}[34m" MAGENTA="${esc}[35m"
  fi
}

_log() { printf '%s%s%s %s%-5s%s %s\n' "$DIM" "$(date +%H:%M:%S)" "$RESET" "$1" "$2" "$RESET" "$3"; }
info() { _log "$BLUE" "INFO" "$*"; }
ok() { _log "$GREEN" "OK" "$*"; }
warn() {
  WARNINGS=$((WARNINGS + 1))
  _log "$YELLOW" "WARN" "$*" >&2
}
error() { _log "$RED" "ERROR" "$*" >&2; }
die() {
  error "$*"
  exit 1
}
step() { printf '\n%s%s==>%s %s%s%s\n' "$BOLD" "$MAGENTA" "$RESET" "$BOLD" "$*" "$RESET"; }

usage() {
  cat <<EOF
Raise file, inotify and kernel limits on Linux and macOS.

Usage:
  curl -fsSL ${SCRIPT_URL} | sh
  curl -fsSL ${SCRIPT_URL} | sh -s -- [options]

Options:
  -n, --dry-run    Show what would change, without changing anything
  --disable-ipv6   Also turn IPv6 off (Linux). This drops IPv6 connections,
                   including an SSH session that uses IPv6
  --restart        Also restart containerd, kubelet, journald and this node's
                   kube-proxy, so they pick up the new file limits (systemd)
  -h, --help       Show this help

Environment:
  NO_COLOR         Disable coloured output
EOF
}

# ------------------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------------------
have() { command -v "$1" >/dev/null 2>&1; }

# stdin is detached so that a child process cannot consume the script when it is
# piped into sh. sudo and doas ask for a password on the terminal instead.
as_root() {
  if [ "$(id -u)" -eq 0 ]; then
    "$@" </dev/null
  elif have sudo; then
    sudo "$@" </dev/null
  else
    doas "$@" </dev/null
  fi
}

cleanup() {
  status=$?
  if [ -n "$TMP_DIR" ]; then rm -rf "$TMP_DIR"; fi
  if [ "$status" -ne 0 ]; then error "Setup did not complete"; fi
}

# Write stdin to a root-owned file, backing up any version that differs.
write_file() {
  wf_target="$1"
  wf_new="${TMP_DIR}/new-file"
  cat >"$wf_new"
  if [ -r "$wf_target" ] && [ "$(cat "$wf_new")" = "$(cat "$wf_target")" ]; then
    ok "$wf_target is up to date"
    return 0
  fi
  if $DRY_RUN; then
    info "Would write $wf_target:"
    sed 's/^/           /' "$wf_new"
    return 0
  fi
  as_root mkdir -p "$(dirname "$wf_target")"
  if [ -f "$wf_target" ]; then
    as_root cp -p "$wf_target" "$wf_target.bak-${STAMP}"
    info "Backed up $wf_target to $wf_target.bak-${STAMP}"
  fi
  # Copy next to the target, then rename, so the file is never half written
  as_root cp "$wf_new" "$wf_target.tmp-${STAMP}"
  as_root chown 0:0 "$wf_target.tmp-${STAMP}"
  as_root chmod 644 "$wf_target.tmp-${STAMP}"
  as_root mv -f "$wf_target.tmp-${STAMP}" "$wf_target"
  ok "Wrote $wf_target"
}

# Linux goes through /proc/sys, as minimal images have no sysctl command.
proc_path() { printf '/proc/sys/%s' "$(printf '%s' "$1" | tr . /)"; }

kernel_get() {
  if [ "$OS" = "Darwin" ]; then
    sysctl -n "$1" 2>/dev/null
  else
    # Multi-value settings are separated by tabs
    tr -s '\t' ' ' 2>/dev/null <"$(proc_path "$1")"
  fi
}

kernel_set() {
  if [ "$OS" = "Darwin" ]; then
    as_root sysctl -w "$1=$2" >/dev/null 2>&1
  else
    # shellcheck disable=SC2016 # expanded by the inner shell
    as_root sh -c 'printf "%s\n" "$2" >"$1"' sh "$(proc_path "$1")" "$2" 2>/dev/null
  fi
}

# apply_settings OUTPUT
# Read "MODE KEY VALUE" lines from stdin, apply them to the running kernel and
# write "KEY = VALUE" lines to OUTPUT. MODE is 'min' to keep a current value
# that is already higher, or 'set' to use exactly this value.
apply_settings() {
  as_out="$1"
  as_failed=""
  : >"$as_out"
  while read -r as_mode as_key as_value; do
    as_current="$(kernel_get "$as_key" 2>/dev/null)" || as_current=""
    if [ "$as_mode" = "min" ] && [ -n "$as_current" ] && [ "$as_current" -gt "$as_value" ]; then
      as_value="$as_current"
    fi
    printf '%s = %s\n' "$as_key" "$as_value" >>"$as_out"
    if [ "$as_current" = "$as_value" ]; then continue; fi
    if $DRY_RUN; then
      info "Would set $as_key: ${as_current:-not available} -> $as_value"
    elif kernel_set "$as_key" "$as_value" && [ "$(kernel_get "$as_key" 2>/dev/null)" = "$as_value" ]; then
      ok "$as_key: $as_current -> $as_value"
    else
      as_failed="$as_failed $as_key"
    fi
  done
  if [ -n "$as_failed" ]; then
    warn "Saved, but not active on the running kernel:$as_failed"
  fi
}

sysctl_file() {
  apply_settings "${TMP_DIR}/settings"
  write_file "$1" <"${TMP_DIR}/settings"
}

# ------------------------------------------------------------------------------
# Linux
# ------------------------------------------------------------------------------
load_modules() {
  step "Kernel modules"
  write_file /etc/modules-load.d/k8s.conf <<'EOF'
br_netfilter
overlay
nf_conntrack
EOF
  if $DRY_RUN; then return 0; fi
  # The bridge and conntrack settings only exist once these are loaded
  for module in br_netfilter overlay nf_conntrack; do
    as_root modprobe "$module" >/dev/null 2>&1 || info "Could not load $module now (it may be built in)"
  done
}

kernel_settings() {
  step "Kernel settings"
  sysctl_file /etc/sysctl.d/96-bbr.conf <<'EOF'
set net.core.default_qdisc fq
set net.ipv4.tcp_congestion_control bbr
EOF

  sysctl_file /etc/sysctl.d/97-kubernetes-network.conf <<'EOF'
set net.ipv4.ip_forward 1
min net.core.somaxconn 32768
min net.core.netdev_max_backlog 16384
min net.ipv4.tcp_max_syn_backlog 8192
min net.core.rmem_max 134217728
min net.core.wmem_max 134217728
set net.ipv4.tcp_rmem 4096 87380 67108864
set net.ipv4.tcp_wmem 4096 65536 67108864
set net.ipv4.ip_local_port_range 1024 65535
min net.ipv4.neigh.default.gc_thresh1 8192
min net.ipv4.neigh.default.gc_thresh2 32768
min net.ipv4.neigh.default.gc_thresh3 65536
min net.netfilter.nf_conntrack_max 1048576
set net.netfilter.nf_conntrack_tcp_timeout_established 86400
min net.core.netdev_budget 600
min net.core.netdev_budget_usecs 8000
set vm.swappiness 1
min vm.max_map_count 262144
min fs.nr_open 2097152
min kernel.pid_max 4194304
EOF

  sysctl_file /etc/sysctl.d/97-kubernetes-bridge.conf <<'EOF'
set net.bridge.bridge-nf-call-iptables 1
set net.bridge.bridge-nf-call-ip6tables 1
EOF

  # Running out of inotify instances is also reported as "too many open files"
  sysctl_file /etc/sysctl.d/98-inotify.conf <<'EOF'
min fs.inotify.max_queued_events 32768
min fs.inotify.max_user_instances 8192
min fs.inotify.max_user_watches 1048576
min fs.file-max 2097152
EOF

  if $DISABLE_IPV6; then
    sysctl_file /etc/sysctl.d/99-disable-ipv6.conf <<'EOF'
set net.ipv6.conf.all.disable_ipv6 1
set net.ipv6.conf.default.disable_ipv6 1
EOF
  fi
}

# Files are applied in name order, so a later one can undo these at boot.
check_overrides() {
  set -- /etc/sysctl.d/*.conf
  if [ -f /etc/sysctl.conf ]; then set -- "$@" /etc/sysctl.conf; fi
  for file in "$@"; do
    if [ -r "$file" ]; then printf '%s\n' "$file"; fi
  done >"${TMP_DIR}/files"
  while read -r file; do
    awk -v file="$file" '
      /^[[:space:]]*[#;]/ || !/=/ { next }
      {
        key = $0; sub(/=.*/, "", key); gsub(/[[:space:]]/, "", key); sub(/^-/, "", key); gsub("/", ".", key)
        value = $0; sub(/^[^=]*=/, "", value); gsub(/[[:space:]]+/, " ", value); gsub(/^ | $/, "", value)
        print file "\t" key "\t" value
      }' "$file"
  done <"${TMP_DIR}/files" | awk -F '\t' '
    $1 ~ /\/(96-bbr|97-kubernetes-network|97-kubernetes-bridge|98-inotify|99-disable-ipv6)\.conf$/ { want[$2] = $3; delete other[$2]; next }
    ($2 in want) { if ($3 != want[$2]) other[$2] = $1; else delete other[$2] }
    END { for (key in other) print key " in " other[key] }' >"${TMP_DIR}/overrides"
  while read -r line; do
    warn "Set to a different value later, which may win at boot: $line"
  done <"${TMP_DIR}/overrides"
}

file_limits() {
  step "Open file limits"
  # A login limit above fs.nr_open would lock users out
  nr_open="$(kernel_get fs.nr_open)" || nr_open=0
  if [ ! -d /etc/security ]; then
    info "PAM limits are not used on this system"
  elif [ "$nr_open" -lt "$NOFILE" ]; then
    warn "fs.nr_open is $nr_open, so login limits were left alone"
  else
    write_file /etc/security/limits.d/99-nofile.conf <<EOF
* soft nofile $NOFILE
* hard nofile $NOFILE
root soft nofile $NOFILE
root hard nofile $NOFILE
EOF
    # Debian and Ubuntu only; other distributions enable pam_limits themselves.
    # Add the line if it is missing: replacing the file would break logins.
    if [ -f /etc/debian_version ]; then
      for file in /etc/pam.d/common-session /etc/pam.d/common-session-noninteractive; do
        if [ ! -f "$file" ] || grep -Eq '^[[:space:]]*session[[:space:]].*pam_limits\.so' "$file"; then continue; fi
        { cat "$file" && printf 'session required pam_limits.so\n'; } >"${TMP_DIR}/pam"
        write_file "$file" <"${TMP_DIR}/pam"
      done
    fi
  fi

  if have systemctl; then
    write_file /etc/systemd/system.conf.d/99-kubernetes-nofile.conf <<EOF
[Manager]
DefaultLimitNOFILE=$NOFILE
EOF
    write_file /etc/systemd/system/containerd.service.d/override-limitnofile.conf <<EOF
[Service]
LimitNOFILE=$NOFILE
EOF
    if ! $DRY_RUN && [ -d /run/systemd/system ]; then
      as_root systemctl daemon-reload || warn "Could not reload systemd"
    fi
  elif have openrc && [ -f /etc/rc.conf ]; then
    if grep -Eq '^[[:space:]]*rc_ulimit=' /etc/rc.conf; then
      info "rc_ulimit is already set in /etc/rc.conf; left as it is"
    else
      { cat /etc/rc.conf && printf '\nrc_ulimit="-n %s"\n' "$NOFILE"; } >"${TMP_DIR}/rc"
      write_file /etc/rc.conf <"${TMP_DIR}/rc"
    fi
  else
    info "No systemd or OpenRC found; service limits were left alone"
  fi
}

restart_services() {
  step "Restarting services"
  if [ ! -d /run/systemd/system ]; then
    warn "--restart needs systemd; restart your services yourself"
    return 0
  fi
  for service in systemd-journald containerd kubelet; do
    if ! systemctl is-active --quiet "$service"; then continue; fi
    if $DRY_RUN; then
      info "Would restart $service"
    elif as_root systemctl restart "$service"; then
      ok "Restarted $service"
    else
      warn "Could not restart $service"
    fi
  done
  # kubelet starts a new kube-proxy container; other nodes are not touched
  if ! $DRY_RUN && have crictl; then
    ids="$(as_root crictl ps -q --name kube-proxy 2>/dev/null)" || ids=""
    for id in $ids; do
      as_root crictl stop "$id" >/dev/null 2>&1 || warn "Could not restart kube-proxy"
    done
  fi
}

setup_linux() {
  distro=""
  if [ -r /etc/os-release ]; then
    # shellcheck source=/dev/null
    distro="$(. /etc/os-release && printf '%s' "${PRETTY_NAME:-${ID:-}}")" || distro=""
  fi
  info "System: ${distro:-Linux} ($(uname -m))"
  if [ -e /etc/NIXOS ]; then
    die "NixOS manages /etc itself; use boot.kernel.sysctl and security.pam.loginLimits"
  fi
  load_modules
  kernel_settings
  check_overrides
  file_limits
  if $RESTART; then restart_services; fi
}

# ------------------------------------------------------------------------------
# macOS
# ------------------------------------------------------------------------------
# There is no inotify, PAM limit or sysctl.d here: only the open file limits
# apply, and a launch daemon sets them again at boot.
setup_macos() {
  info "System: macOS $(sw_vers -productVersion) ($(uname -m))"
  if $DISABLE_IPV6 || $RESTART; then warn "--disable-ipv6 and --restart are for Linux only; ignored"; fi
  step "Open file limits"
  apply_settings "${TMP_DIR}/settings" <<'EOF'
min kern.maxfiles 1048576
min kern.maxfilesperproc 524288
EOF
  {
    cat <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.bugsnub.limits</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/sbin/sysctl</string>
    <string>-w</string>
EOF
    sed 's/ = /=/; s|.*|    <string>&</string>|' "${TMP_DIR}/settings"
    cat <<'EOF'
  </array>
  <key>RunAtLoad</key>
  <true/>
</dict>
</plist>
EOF
  } >"${TMP_DIR}/plist"
  write_file "$MACOS_PLIST" <"${TMP_DIR}/plist"
  info "Shells keep their own soft limit; raise it with: ulimit -n 65536"
}

# ------------------------------------------------------------------------------
# Main
# ------------------------------------------------------------------------------
main() {
  setup_colors

  while [ $# -gt 0 ]; do
    case "$1" in
      -n | --dry-run) DRY_RUN=true ;;
      --disable-ipv6) DISABLE_IPV6=true ;;
      --restart) RESTART=true ;;
      -h | --help)
        usage
        exit 0
        ;;
      *)
        error "Unknown option: $1"
        usage >&2
        exit 2
        ;;
    esac
    shift
  done

  case "$OS" in
    Linux | Darwin) ;;
    *) die "This script supports Linux and macOS, not $OS" ;;
  esac
  if ! $DRY_RUN && [ "$(id -u)" -ne 0 ]; then
    have sudo || have doas || die "Run this as root, or install sudo or doas"
    as_root true || die "Could not get administrator access"
  fi

  TMP_DIR="$(mktemp -d)"
  trap cleanup EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM

  if [ "$OS" = "Darwin" ]; then setup_macos; else setup_linux; fi

  printf '\n'
  if $DRY_RUN; then
    ok "Dry run finished; nothing was changed"
  elif [ "$WARNINGS" -gt 0 ]; then
    info "Finished with $WARNINGS warning(s)"
  else
    ok "All limits are in place"
  fi
  if ! $DRY_RUN && [ "$OS" = "Linux" ]; then
    info "Log in again for the new shell limits; running services need a restart for theirs"
  fi
}

# Called last so that a partially downloaded script never runs
main "$@"

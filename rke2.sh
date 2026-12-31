#!/usr/bin/env bash
#
# rke2.sh - Install and configure a single RKE2 server node.
#
# Runs limits.sh first, to raise the file, inotify and kernel limits.
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/bugsnub/public/main/rke2.sh | bash
#   curl -fsSL https://raw.githubusercontent.com/bugsnub/public/main/rke2.sh | bash -s -- --tls-san 203.0.113.10
#
# Safe to re-run: managed files are backed up before they change, TLS SANs
# already configured are kept, and an installed RKE2 is not upgraded.

set -Eeuo pipefail

# ------------------------------------------------------------------------------
# Configuration
# ------------------------------------------------------------------------------
readonly SCRIPT_URL="https://raw.githubusercontent.com/bugsnub/public/main/rke2.sh"
readonly LIMITS_URL="https://raw.githubusercontent.com/bugsnub/public/main/limits.sh"
readonly LOG_DIR="${HOME}/.cache/rke2-setup"
readonly CONFIG_DIR="/etc/rancher/rke2"
readonly DATA_DIR="/var/lib/rancher/rke2"
readonly MANIFEST_DIR="${DATA_DIR}/server/manifests"
readonly KUBECTL="${DATA_DIR}/bin/kubectl"
readonly RESOLV_CONF="/run/systemd/resolve/resolv.conf"
readonly START_TIMEOUT=900
readonly READY_TIMEOUT=300

TLS_SANS=("127.0.0.1" "localhost" "::1")
EXTRA_SANS=()
ASK=true

RKE2_BIN=""
RESTART_NEEDED=false
STEP=0
TOTAL_STEPS=8
WARNINGS=0
STAMP="$(date +%Y%m%d-%H%M%S)"
LOG_FILE="${LOG_DIR}/${STAMP}.log"
TMP_DIR=""

# ------------------------------------------------------------------------------
# Logging
# ------------------------------------------------------------------------------
setup_colors() {
  if [[ -z "${NO_COLOR:-}" && -t 1 && "${TERM:-dumb}" != "dumb" ]]; then
    RESET=$'\033[0m' BOLD=$'\033[1m' DIM=$'\033[2m'
    RED=$'\033[31m' GREEN=$'\033[32m' YELLOW=$'\033[33m'
    BLUE=$'\033[34m' MAGENTA=$'\033[35m' CYAN=$'\033[36m'
  else
    RESET="" BOLD="" DIM="" RED="" GREEN="" YELLOW="" BLUE="" MAGENTA="" CYAN=""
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

step() {
  STEP=$((STEP + 1))
  printf '\n%s%s[%d/%d]%s %s%s%s\n' "$BOLD" "$MAGENTA" "$STEP" "$TOTAL_STEPS" "$RESET" "$BOLD" "$*" "$RESET"
}

banner() {
  printf '\n%s%s' "$BOLD" "$CYAN"
  cat <<'EOF'
   ____  _  _______ ____
  |  _ \| |/ / ____|___ \
  | |_) | ' /|  _|   __) |
  |  _ <| . \| |___ / __/
  |_| \_\_|\_\_____|_____|
EOF
  printf '%s  %sKubernetes server: install - configure - start%s\n' "$RESET" "$DIM" "$RESET"
}

usage() {
  cat <<EOF
Install and configure a single RKE2 server node.
Raises the system limits first, using limits.sh from the same repository.

Usage:
  curl -fsSL ${SCRIPT_URL} | bash
  curl -fsSL ${SCRIPT_URL} | bash -s -- [options]

Options:
  --tls-san LIST   Extra IPs or hostnames for the API server certificate,
                   separated by commas; can be repeated. Skips the prompt.
  -y, --yes        Do not prompt; use the default TLS SANs
  -h, --help       Show this help

The loopback names, this machine's IPv4 addresses and any TLS SANs already in
${CONFIG_DIR}/config.yaml are always included.

Environment:
  NO_COLOR         Disable coloured output
EOF
}

# ------------------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------------------
have() { command -v "$1" >/dev/null 2>&1; }

as_root() {
  if [[ "$(id -u)" -eq 0 ]]; then "$@"; else sudo "$@"; fi
}

# Run a command quietly, sending its output to the log file. stdin is detached
# so that a child process cannot consume the script when it is piped into bash.
run() {
  printf '\n$ %s\n' "$*" >>"$LOG_FILE"
  "$@" >>"$LOG_FILE" 2>&1 </dev/null
}

# Write stdin to a root-owned file, backing up any existing version that
# differs. Returns 0 if the file changed and 1 if it was already up to date.
write_root_file() {
  local target="$1" new="${TMP_DIR}/new-file"
  cat >"$new"
  if as_root test -f "$target"; then
    if as_root cmp -s "$new" "$target"; then
      ok "$target is up to date"
      return 1
    fi
    as_root cp -p "$target" "$target.bak-${STAMP}" || die "Could not back up $target"
    info "Backed up $target to $target.bak-${STAMP}"
  fi
  as_root install -D -m 644 -o root -g root "$new" "$target" || die "Could not write $target"
  ok "Wrote $target"
}

# wait_for TIMEOUT MESSAGE COMMAND...
# Poll until COMMAND succeeds. Returns 1 on timeout, or as soon as it returns 2.
wait_for() {
  local timeout="$1" message="$2" start=$SECONDS frames="|/-\\" i=0 status
  shift 2
  if [[ ! -t 1 ]]; then info "$message"; fi
  while true; do
    status=0
    "$@" || status=$?
    if [[ $status -eq 0 || $status -eq 2 || $((SECONDS - start)) -ge $timeout ]]; then break; fi
    if [[ -t 1 ]]; then
      printf '\r%s%s%s %s %s(%ds)%s ' "$CYAN" "${frames:i++%4:1}" "$RESET" "$message" \
        "$DIM" "$((SECONDS - start))" "$RESET"
    fi
    sleep 1
  done
  if [[ -t 1 ]]; then printf '\r\033[K'; fi
  [[ $status -eq 0 ]]
}

find_rke2() {
  local path
  # sudo's PATH often leaves out /usr/local/bin, so use the full path
  for path in /usr/local/bin/rke2 /usr/bin/rke2 /opt/rke2/bin/rke2; do
    if [[ -x "$path" ]]; then
      RKE2_BIN="$path"
      return 0
    fi
  done
  return 1
}

cleanup() {
  local status=$?
  if [[ -n "$TMP_DIR" ]]; then rm -rf "$TMP_DIR"; fi
  if [[ $status -ne 0 && -s "$LOG_FILE" ]]; then
    error "Setup did not complete. Log: $LOG_FILE"
  fi
}

# ------------------------------------------------------------------------------
# TLS SANs
# ------------------------------------------------------------------------------
# Accept an IPv4 address, an IPv6 address or a DNS name.
valid_san() {
  local san="$1" octet octets
  if [[ "$san" =~ ^[0-9.]+$ ]]; then
    [[ "$san" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || return 1
    IFS=. read -ra octets <<<"$san"
    for octet in "${octets[@]}"; do
      ((10#$octet <= 255)) || return 1
    done
  elif [[ "$san" == *:* ]]; then
    [[ "$san" =~ ^[0-9A-Fa-f:.]+$ && "$san" == *:*:* ]]
  else
    [[ "$san" =~ ^(\*\.)?([A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?\.)*[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?$ ]]
  fi
}

add_san() {
  local san
  for san in "${TLS_SANS[@]}"; do
    if [[ "$san" == "$1" ]]; then return 0; fi
  done
  TLS_SANS+=("$1")
}

# Split a comma or space separated list into EXTRA_SANS. Nothing is added if
# any entry is invalid.
parse_sans() {
  local item items
  read -ra items <<<"${1//,/ }" || true
  for item in ${items[@]+"${items[@]}"}; do
    if ! valid_san "$item"; then
      error "Not a valid IP address or hostname: $item"
      return 1
    fi
  done
  EXTRA_SANS+=(${items[@]+"${items[@]}"})
}

# This machine's IPv4 addresses, leaving out container and CNI interfaces.
host_addresses() {
  have ip || return 0
  ip -4 -o addr show up scope global 2>/dev/null |
    awk '$2 !~ /^(docker|br-|veth|cali|cni|flannel|virbr|lxc|kube|nodelocaldns)/ { sub(/\/.*/, "", $4); print $4 }'
}

configured_sans() {
  as_root cat "${CONFIG_DIR}/config.yaml" 2>/dev/null | awk '
    /^tls-san:/ { list = 1; next }
    list && /^[[:space:]]*-/ { sub(/^[[:space:]]*-[[:space:]]*/, ""); gsub(/["\047]/, ""); print $1; next }
    { list = 0 }
  '
}

choose_tls_sans() {
  step "Choosing API server addresses (TLS SANs)"
  local san answer
  while IFS= read -r san; do
    if valid_san "$san"; then add_san "$san"; fi
  done < <(host_addresses; configured_sans || true)

  info "Included by default:"
  for san in "${TLS_SANS[@]}"; do printf '           %s-%s %s\n' "$CYAN" "$RESET" "$san"; done

  if $ASK; then
    # stdin is the script itself under 'curl | bash', so read from the terminal
    if { : </dev/tty; } 2>/dev/null; then
      printf '\n  Add any other IP or hostname you will use to reach this cluster,\n' >/dev/tty
      printf '  such as a public IP or DNS name. Separate several with commas.\n' >/dev/tty
      while true; do
        printf '\n  %sExtra TLS SANs%s (press Enter for none): ' "$BOLD" "$RESET" >/dev/tty
        IFS= read -r answer </dev/tty || answer=""
        if parse_sans "$answer"; then break; fi
      done
      printf '\n' >/dev/tty
    else
      info "No terminal to ask for extra TLS SANs; using the defaults"
    fi
  fi

  for san in ${EXTRA_SANS[@]+"${EXTRA_SANS[@]}"}; do add_san "$san"; done
  ok "Using ${#TLS_SANS[@]} TLS SANs: ${TLS_SANS[*]}"
}

# ------------------------------------------------------------------------------
# Steps
# ------------------------------------------------------------------------------
preflight() {
  step "Checking the system"
  local distro cmd
  # shellcheck source=/dev/null
  distro="$(. /etc/os-release 2>/dev/null && printf '%s' "${PRETTY_NAME:-}")" || true
  info "System: ${distro:-Linux} ($(uname -m)), user: $(id -un)"

  case "$(uname -m)" in
    x86_64 | amd64 | aarch64 | arm64) ;;
    *) die "RKE2 supports x86_64 and arm64 only" ;;
  esac
  for cmd in curl tar awk cmp install systemctl; do
    have "$cmd" || die "'$cmd' is required"
  done
  [[ -d /run/systemd/system ]] || die "RKE2 needs a system running systemd"

  if [[ "$(id -u)" -ne 0 ]]; then
    have sudo || die "sudo is required when not running as root"
    if ! sudo -n true 2>/dev/null; then
      info "Administrator access is needed to install RKE2"
      sudo -v || die "Could not get sudo access"
    fi
  elif [[ -n "${SUDO_USER:-}" && "$SUDO_USER" != "root" ]]; then
    warn "Running under sudo: the kubeconfig goes to $HOME, not ${SUDO_USER}'s home"
  fi

  if systemctl is-active --quiet rke2-agent.service; then
    die "This machine is already an RKE2 agent"
  fi
  if systemctl is-active --quiet k3s.service; then
    die "K3s is running on this machine and would conflict with RKE2"
  fi
  ok "Ready. Log: $LOG_FILE"
}

# RKE2 also works with the default limits, so a problem here is only a warning.
set_limits() {
  step "Raising system limits"
  local script="${TMP_DIR}/limits.sh" line
  if ! run curl -fsSL "$LIMITS_URL" -o "$script"; then
    warn "Could not download limits.sh; the system limits were not changed"
    return 0
  fi
  if run as_root sh "$script"; then
    ok "Applied limits.sh"
  else
    warn "limits.sh did not complete. See $LOG_FILE"
  fi
  # Its output goes to the log, so repeat any warnings here
  while IFS= read -r line; do
    warn "limits.sh: $line"
  done < <(awk '$2 == "WARN" { sub(/^[^ ]+ WARN +/, ""); print }' "$LOG_FILE")
}

install_rke2() {
  step "Installing RKE2"
  if find_rke2; then
    ok "Already installed: $("$RKE2_BIN" --version | head -n 1)"
    return 0
  fi
  info "Downloading and installing RKE2 (this can take a few minutes)"
  run curl -fsSL https://get.rke2.io -o "${TMP_DIR}/rke2-install.sh" || die "Could not download the RKE2 installer"
  run as_root sh "${TMP_DIR}/rke2-install.sh" || die "RKE2 installation failed"
  find_rke2 || die "RKE2 was not installed"
  ok "Installed $("$RKE2_BIN" --version | head -n 1)"
}

write_config() {
  step "Writing configuration"

  if write_root_file "${CONFIG_DIR}/kubelet.yaml" <<'EOF'; then RESTART_NEEDED=true; fi
apiVersion: kubelet.config.k8s.io/v1beta1
kind: KubeletConfiguration
serializeImagePulls: false
maxPods: 400
enforceNodeAllocatable:
  - pods
# resolvConf: /run/systemd/resolve/resolv.conf
enableServer: true
# clusterDomain: cluster.local
containerLogMaxFiles: 5
containerLogMaxSize: "10Mi"
imageGCHighThresholdPercent: 50
imageGCLowThresholdPercent: 45
podPidsLimit: 4096
evictionHard:
  memory.available: "200Mi"
  nodefs.available: "10%"
  nodefs.inodesFree: "5%"
  imagefs.available: "15%"
  imagefs.inodesFree: "5%"
evictionSoft:
  memory.available: "500Mi"
  nodefs.available: "15%"
  nodefs.inodesFree: "10%"
  imagefs.available: "20%"
  imagefs.inodesFree: "10%"
evictionSoftGracePeriod:
  memory.available: "1m"
  nodefs.available: "1m"
  nodefs.inodesFree: "1m"
  imagefs.available: "2m"
  imagefs.inodesFree: "2m"
evictionMinimumReclaim:
  memory.available: "100Mi"
  nodefs.available: "2%"
  imagefs.available: "5%"
kubeReserved:
  cpu: "100m"
  memory: "512Mi"
  ephemeral-storage: "2Gi"
  pid: "1000"
systemReserved:
  cpu: "100m"
  memory: "512Mi"
  ephemeral-storage: "2Gi"
  pid: "1000"
EOF

  {
    printf 'write-kubeconfig-mode: "0644"\n'
    printf 'disable-cloud-controller: true\n'
    # Only present where systemd-resolved is in use
    if [[ -f "$RESOLV_CONF" ]]; then printf 'resolv-conf: %s\n' "$RESOLV_CONF"; fi
    printf 'tls-san:\n'
    printf '  - "%s"\n' "${TLS_SANS[@]}"
    cat <<EOF
debug: true
kube-controller-manager-arg:
  - node-cidr-mask-size=23
kubelet-arg:
  - --config=${CONFIG_DIR}/kubelet.yaml
disable:
  - rke2-traefik
EOF
  } >"${TMP_DIR}/config.yaml"
  if write_root_file "${CONFIG_DIR}/config.yaml" <"${TMP_DIR}/config.yaml"; then RESTART_NEEDED=true; fi

  # RKE2 applies changes to these manifests by itself, without a restart.
  # Name the DNS service kube-dns, so kube-dns.kube-system.svc.cluster.local
  # resolves at startup.
  write_root_file "${MANIFEST_DIR}/rke2-coredns-config.yaml" <<'EOF' || true
apiVersion: helm.cattle.io/v1
kind: HelmChartConfig
metadata:
  name: rke2-coredns
  namespace: kube-system
spec:
  valuesContent: |-
    service:
      name: kube-dns
EOF

  # Calico (canal) marks default to 0xffff0000, overlapping Tailscale's 0xff0000
  # bits: replies to Tailscale clients then route out eth0 instead of tailscale0.
  # Keep Felix on the top byte.
  write_root_file "${MANIFEST_DIR}/rke2-canal-config.yaml" <<'EOF' || true
apiVersion: helm.cattle.io/v1
kind: HelmChartConfig
metadata:
  name: rke2-canal
  namespace: kube-system
spec:
  valuesContent: |-
    calico:
      felixIptablesMarkMask: "0xff000000"
EOF
}

# 0 when running, 2 when it keeps crashing, 1 while still starting.
server_started() {
  local restarts
  if systemctl is-active --quiet rke2-server.service; then return 0; fi
  restarts="$(systemctl show -p NRestarts rke2-server.service 2>/dev/null)" || return 1
  restarts="${restarts#*=}"
  if [[ "${restarts:-0}" -ge 5 ]]; then return 2; fi
  return 1
}

node_ready() {
  local nodes
  nodes="$(as_root "$KUBECTL" --kubeconfig "${CONFIG_DIR}/rke2.yaml" get nodes --no-headers 2>/dev/null)" || return 1
  [[ "$nodes" =~ [[:space:]]Ready[[:space:]] ]]
}

start_rke2() {
  step "Starting RKE2"
  run as_root systemctl enable rke2-server.service || die "Could not enable rke2-server"

  if systemctl is-active --quiet rke2-server.service && ! $RESTART_NEEDED; then
    ok "rke2-server is already running with this configuration"
  else
    # 'restart' also starts a stopped service
    run as_root systemctl restart --no-block rke2-server.service || die "Could not start rke2-server"
    sleep 2 # let systemd leave the old 'active' state
    if ! wait_for "$START_TIMEOUT" "Waiting for rke2-server (the first start takes a few minutes)" server_started; then
      run as_root journalctl -u rke2-server --no-pager -n 200 || true
      error "Last errors from rke2-server:"
      as_root journalctl -u rke2-server --no-pager -o cat -n 500 </dev/null |
        awk '/level=(error|fatal)/' | tail -n 5 >&2 || true
      die "rke2-server did not start"
    fi
    ok "rke2-server is enabled and running"
  fi

  if wait_for "$READY_TIMEOUT" "Waiting for the node to be Ready" node_ready; then
    ok "Node is Ready"
  else
    warn "The node is not Ready yet; check it with 'kubectl get nodes'"
  fi
}

setup_kubeconfig() {
  step "Setting up kubectl access"
  local target="$HOME/.kube/config" new="${TMP_DIR}/kubeconfig"
  as_root cat "${CONFIG_DIR}/rke2.yaml" >"$new" || die "Could not read ${CONFIG_DIR}/rke2.yaml"
  mkdir -p "$HOME/.kube"
  if [[ -f "$target" ]]; then
    if cmp -s "$new" "$target"; then
      ok "$target is up to date"
      return 0
    fi
    cp -pL "$target" "$target.bak-${STAMP}"
    info "Backed up $target to $target.bak-${STAMP}"
  fi
  cat "$new" >"$target"
  chmod 600 "$target"
  ok "Wrote $target"
}

save_snapshot() {
  step "Saving an etcd snapshot"
  if run as_root "$RKE2_BIN" etcd-snapshot save; then
    ok "Snapshot saved in ${DATA_DIR}/server/db/snapshots"
  else
    warn "Could not save an etcd snapshot. See $LOG_FILE"
  fi
}

row() { printf '  %s%-13s%s %s\n' "$DIM" "$1" "$RESET" "$2"; }
cmd_row() { printf '  %s%-13s%s %s%s%s\n' "$DIM" "$1" "$RESET" "$CYAN" "$2" "$RESET"; }

summary() {
  local line="--------------------------------------------------------------"
  printf '\n%s%s%s\n' "$DIM" "$line" "$RESET"
  if [[ $WARNINGS -eq 0 ]]; then
    printf '  %s%sRKE2 is ready.%s\n' "$BOLD" "$GREEN" "$RESET"
  else
    printf '  %s%sSetup finished with %d warning(s).%s\n' "$BOLD" "$YELLOW" "$WARNINGS" "$RESET"
  fi
  printf '%s%s%s\n' "$DIM" "$line" "$RESET"
  row "Version" "$("$RKE2_BIN" --version | head -n 1)"
  row "TLS SANs" "${TLS_SANS[*]}"
  row "Kubeconfig" "$HOME/.kube/config"
  row "Log" "$LOG_FILE"
  printf '\n  %sUseful commands%s\n' "$BOLD" "$RESET"
  if ! have kubectl; then cmd_row "Add kubectl" "export PATH=\"\$PATH:${DATA_DIR}/bin\""; fi
  cmd_row "Nodes" "kubectl get nodes -o wide"
  cmd_row "Status" "sudo systemctl status rke2-server"
  cmd_row "Follow logs" "sudo journalctl -u rke2-server -f"
  cmd_row "Join token" "sudo cat ${DATA_DIR}/server/node-token"
  printf '\n'
}

# ------------------------------------------------------------------------------
# Main
# ------------------------------------------------------------------------------
main() {
  setup_colors

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --tls-san | --tls-san=*)
        local value
        if [[ "$1" == *=* ]]; then
          value="${1#*=}"
        else
          [[ $# -ge 2 ]] || die "--tls-san needs a value"
          value="$2"
          shift
        fi
        parse_sans "$value" || exit 2
        ASK=false
        ;;
      -y | --yes) ASK=false ;;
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

  [[ "$(uname -s)" == "Linux" ]] || die "This script supports Linux only"

  mkdir -p "$LOG_DIR"
  : >"$LOG_FILE"
  TMP_DIR="$(mktemp -d)"
  trap cleanup EXIT
  trap 'error "Command failed on line $LINENO: $BASH_COMMAND"' ERR

  banner
  preflight
  choose_tls_sans
  set_limits
  install_rke2
  write_config
  start_rke2
  setup_kubeconfig
  save_snapshot
  summary
}

# Called last so that a partially downloaded script never runs
main "$@"

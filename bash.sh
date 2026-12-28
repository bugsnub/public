#!/usr/bin/env bash
#
# bash.sh - Bootstrap a Linux shell: CLI tools, bash and fzf.
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/bugsnub/public/main/bash.sh | bash
#   curl -fsSL https://raw.githubusercontent.com/bugsnub/public/main/bash.sh | bash -s -- --full
#
# Safe to re-run: managed files are backed up before they change, and the
# ~/.bashrc block is replaced rather than appended again.

set -Eeuo pipefail

# ------------------------------------------------------------------------------
# Configuration
# ------------------------------------------------------------------------------
readonly SCRIPT_URL="https://raw.githubusercontent.com/bugsnub/public/main/bash.sh"
readonly BIN_DIR="${BIN_DIR:-/usr/bin}"
readonly LOG_DIR="${HOME}/.cache/bash-setup"
readonly BLOCK_BEGIN="# >>> bash-setup >>>"
readonly BLOCK_END="# <<< bash-setup <<<"

ESSENTIAL_TOOLS=(
  argocd cosign crane dyff fzf gh grype helm helmfile jq k9s kind krew
  kubecolor kubectl kustomize rclone rg sofka syft task trivy yq
)
EXTRA_TOOLS=(
  alloy claude cmctl clusterctl docker-compose eksctl fd flux hey k3d k3s
  kube-linter kubecm ktop popeye sops stern terraform terragrunt xq
)
# Published for x86_64 only
ESSENTIAL_TOOLS_AMD64=(jg)
EXTRA_TOOLS_AMD64=(replicated vagrant)

FULL=false
INSTALL_TOOLS=false
INSTALL_DOCKER=false
INSTALL_TAILSCALE=false

# Held in memory only: never exported, logged, written to disk or passed as an argument
TAILSCALE_KEY=""

STEP=0
TOTAL_STEPS=3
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
  printf '  +------------------------------------------+\n'
  printf '  |            Linux Shell Setup             |\n'
  printf '  |            tools - bash - fzf            |\n'
  printf '  +------------------------------------------+%s\n\n' "$RESET"
}

usage() {
  cat <<EOF
Bootstrap a Linux shell: CLI tools, bash and fzf.

Usage:
  curl -fsSL ${SCRIPT_URL} | bash
  curl -fsSL ${SCRIPT_URL} | bash -s -- [options]

Options:
  --tools        Install the essential CLI tools
  --docker       Install Docker Engine and add the current user to the docker group
  --tailscale    Install Tailscale and connect; prompts for an auth key
  --full         Install everything: all CLI tools, Docker and Tailscale
  -h, --help     Show this help

Prerequisites and the bash and fzf configuration are always applied.

Environment:
  BIN_DIR          Tool install directory (default: /usr/bin)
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

backup() {
  [[ -e "$1" ]] || return 0
  cp -pL "$1" "$1.bak-${STAMP}"
  info "Backed up $1 to $1.bak-${STAMP}"
}

# Write stdin to a file, backing up any existing version that differs.
write_file() {
  local target="$1" new="${TMP_DIR}/new-file"
  cat >"$new"
  if [[ -f "$target" ]] && cmp -s "$new" "$target"; then
    ok "$target is up to date"
    return 0
  fi
  backup "$target"
  mkdir -p "$(dirname "$target")"
  cat "$new" >"$target"
  ok "Wrote $target"
}

cleanup() {
  local status=$?
  if [[ -n "$TMP_DIR" ]]; then rm -rf "$TMP_DIR"; fi
  if [[ $status -ne 0 && -s "$LOG_FILE" ]]; then
    error "Setup did not complete. Log: $LOG_FILE"
  fi
}

# ------------------------------------------------------------------------------
# Steps
# ------------------------------------------------------------------------------
preflight() {
  step "Checking the system"
  local distro
  # shellcheck source=/dev/null
  distro="$(. /etc/os-release 2>/dev/null && printf '%s' "${PRETTY_NAME:-}")" || true
  info "System: ${distro:-Linux} ($(uname -m)), user: $(id -un)"

  if [[ "$(id -u)" -ne 0 ]]; then
    have sudo || die "sudo is required when not running as root"
    if ! sudo -n true 2>/dev/null; then
      info "Administrator access is needed to install packages"
      sudo -v || die "Could not get sudo access"
    fi
  elif [[ -n "${SUDO_USER:-}" && "$SUDO_USER" != "root" ]]; then
    warn "Running under sudo: this configures $HOME, not ${SUDO_USER}'s home"
  fi
  ok "Ready. Log: $LOG_FILE"
}

install_prerequisites() {
  step "Installing prerequisites"
  local cmd missing=()
  for cmd in curl git gzip less tar unzip vim; do
    have "$cmd" || missing+=("$cmd")
  done

  if [[ ${#missing[@]} -eq 0 ]]; then
    ok "All prerequisites are present"
    return 0
  fi

  info "Installing: ${missing[*]}"
  local installed=true
  if have apt-get; then
    run as_root apt-get update || true
    run as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y "${missing[@]}" || installed=false
  elif have dnf; then
    run as_root dnf install -y "${missing[@]}" || installed=false
  elif have yum; then
    run as_root yum install -y "${missing[@]}" || installed=false
  elif have zypper; then
    run as_root zypper --non-interactive install "${missing[@]}" || installed=false
  elif have pacman; then
    run as_root pacman -S --needed --noconfirm "${missing[@]}" || installed=false
  elif have apk; then
    run as_root apk add "${missing[@]}" || installed=false
  else
    installed=false
  fi

  for cmd in curl git tar; do
    have "$cmd" || die "'$cmd' is required and could not be installed"
  done
  if $installed; then
    ok "Prerequisites installed"
  else
    warn "Some prerequisites could not be installed: ${missing[*]}"
  fi
}

install_tools() {
  step "Installing CLI tools"
  info "Installing arkade to $BIN_DIR"
  curl -fsSL https://get.arkade.dev -o "${TMP_DIR}/arkade.sh" || die "Could not download the arkade installer"
  run as_root sh "${TMP_DIR}/arkade.sh" --bin-dir "$BIN_DIR" || die "arkade installation failed"
  [[ -x "${BIN_DIR}/arkade" ]] || die "arkade was not installed to $BIN_DIR"
  ok "arkade installed"

  local tools=("${ESSENTIAL_TOOLS[@]}")
  if $FULL; then tools+=("${EXTRA_TOOLS[@]}"); fi
  if [[ "$(uname -m)" == "x86_64" ]]; then
    tools+=("${ESSENTIAL_TOOLS_AMD64[@]}")
    if $FULL; then tools+=("${EXTRA_TOOLS_AMD64[@]}"); fi
  fi

  info "Downloading ${#tools[@]} tools to $BIN_DIR (this can take a few minutes)"
  local complete=true
  local args=(get "${tools[@]}" "--path=${BIN_DIR}" "--arch=$(uname -m)")
  if [[ -t 1 ]]; then
    # Let arkade draw its live progress display
    as_root "${BIN_DIR}/arkade" "${args[@]}" --progress=true </dev/null || complete=false
  else
    run as_root "${BIN_DIR}/arkade" "${args[@]}" --progress=false || complete=false
  fi

  local tool missing=()
  for tool in "${tools[@]}"; do
    [[ -x "${BIN_DIR}/${tool}" ]] || missing+=("$tool")
  done
  if [[ ${#missing[@]} -gt 0 ]]; then warn "Not installed: ${missing[*]}"; fi
  if $complete; then
    ok "$((${#tools[@]} - ${#missing[@]})) of ${#tools[@]} tools available"
  else
    warn "arkade reported a failed download; re-run to retry"
  fi
}

install_docker_engine() {
  local distro
  # shellcheck source=/dev/null
  distro="$(. /etc/os-release 2>/dev/null && printf '%s:%s' "${ID:-}" "${VERSION_ID:-}")" || true
  case "$distro" in
    # get.docker.com does not support Amazon Linux, which ships its own package
    amzn:2) run as_root amazon-linux-extras install -y docker ;;
    amzn:*) run as_root dnf install -y docker ;;
    *)
      run curl -fsSL https://get.docker.com -o "${TMP_DIR}/docker.sh" &&
        run as_root sh "${TMP_DIR}/docker.sh"
      ;;
  esac
}

install_docker() {
  step "Installing Docker"
  if have docker; then
    ok "Docker is already installed: $(docker --version 2>/dev/null || true)"
  else
    info "Installing Docker Engine (this can take a few minutes)"
    if ! install_docker_engine || ! have docker; then
      warn "Docker could not be installed (this distribution may not be supported). See $LOG_FILE"
      return 0
    fi
    ok "Installed $(docker --version)"
  fi

  if have systemctl; then
    if run as_root systemctl enable --now docker; then
      ok "Docker service is enabled and running"
    else
      warn "Could not start the Docker service"
    fi
  fi

  local user
  user="$(id -un)"
  if [[ "$(id -u)" -eq 0 ]]; then
    info "Running as root; no docker group change is needed"
  elif id -nG "$user" | tr ' ' '\n' | grep -xF docker >/dev/null; then
    ok "$user is already in the docker group"
  elif run as_root usermod --append --groups docker "$user"; then
    ok "Added $user to the docker group"
    info "Log out and back in to use docker without sudo"
  else
    warn "Could not add $user to the docker group"
  fi
}

tailscale_connected() {
  have tailscale || return 1
  local status
  status="$(tailscale status --json 2>/dev/null)" || return 1
  [[ "$status" =~ \"BackendState\":\ *\"Running\" ]]
}

# Asked up front so that the rest of the run needs no attention.
ask_tailscale_key() {
  { set +x; } 2>/dev/null # keep the key out of 'bash -x' traces
  if tailscale_connected; then return 0; fi
  # stdin is the script itself under 'curl | bash', so read from the terminal
  if ! { : </dev/tty; } 2>/dev/null; then
    warn "No terminal to ask for a Tailscale auth key; Tailscale will be skipped"
    return 0
  fi
  printf '\n%sTailscale auth key%s (input is hidden, press Enter to skip): ' "$BOLD" "$RESET" >/dev/tty
  IFS= read -rs TAILSCALE_KEY </dev/tty || TAILSCALE_KEY=""
  printf '\n' >/dev/tty
  TAILSCALE_KEY="${TAILSCALE_KEY//[[:space:]]/}"
  if [[ -z "$TAILSCALE_KEY" ]]; then
    warn "No auth key entered; Tailscale will be skipped"
  else
    ok "Auth key received"
  fi
}

# Remove an existing package and its state so the machine registers afresh.
remove_tailscale() {
  info "Removing the existing Tailscale installation and its state"
  if have apt-get; then
    run as_root apt-get purge -y tailscale || true
  elif have dnf; then
    run as_root dnf remove -y tailscale || true
  elif have yum; then
    run as_root yum remove -y tailscale || true
  elif have zypper; then
    run as_root zypper --non-interactive remove tailscale || true
  elif have pacman; then
    run as_root pacman -R --noconfirm tailscale || true
  elif have apk; then
    run as_root apk del tailscale || true
  fi
  run as_root rm -rf /var/lib/tailscale
}

install_tailscale() {
  step "Installing Tailscale"
  if tailscale_connected; then
    TAILSCALE_KEY=""
    ok "Tailscale is already connected; leaving it unchanged"
    return 0
  fi
  if [[ -z "$TAILSCALE_KEY" ]]; then
    info "Skipped: no auth key"
    return 0
  fi

  if have tailscale || as_root test -d /var/lib/tailscale; then remove_tailscale; fi

  info "Installing the Tailscale package"
  if ! run curl -fsSL https://tailscale.com/install.sh -o "${TMP_DIR}/tailscale.sh" ||
    ! run as_root sh "${TMP_DIR}/tailscale.sh" || ! have tailscale; then
    TAILSCALE_KEY=""
    warn "Tailscale could not be installed. See $LOG_FILE"
    return 0
  fi
  if have systemctl; then
    run as_root systemctl enable --now tailscaled || warn "Could not start the Tailscale service"
  fi
  ok "Tailscale installed"

  # The key goes through a pipe: as an argument it would be visible in 'ps'
  info "Connecting to Tailscale"
  local output connected=true
  output="$(printf '%s' "$TAILSCALE_KEY" |
    as_root tailscale up --auth-key=file:/dev/stdin --timeout=60s 2>&1)" || connected=false
  printf '%s\n' "${output//"$TAILSCALE_KEY"/[redacted]}" >>"$LOG_FILE"
  TAILSCALE_KEY=""
  if ! $connected; then
    warn "Could not connect to Tailscale; check that the auth key is valid. See $LOG_FILE"
    return 0
  fi
  ok "Connected with address $(tailscale ip -4 2>/dev/null || echo unknown)"

  run as_root tailscale set --ssh=false || warn "Could not turn off Tailscale SSH"
  run as_root tailscale set --auto-update || warn "Could not turn on Tailscale auto-update"
}

configure_shell() {
  step "Configuring bash and fzf"

  write_file "$HOME/.fzfrc" <<'EOF'
--algo=v1
--ansi
--bind='ctrl-r:reload:ps -ef'
--border=double
--color=fg:dim,nth:regular
--exact
--height=40%
--highlight-line
--ignore-case
--inline-info
--no-list-border
--preview-border=double
--preview-window='right:40%'
--style=full
EOF

  local bashrc="$HOME/.bashrc" new="${TMP_DIR}/bashrc"
  : >"$new"
  if [[ -f "$bashrc" ]]; then
    if grep -qxF "$BLOCK_BEGIN" "$bashrc" && ! grep -qxF "$BLOCK_END" "$bashrc"; then
      die "$bashrc has '$BLOCK_BEGIN' without '$BLOCK_END'; fix it and re-run"
    fi
    # Drop the previous managed block, keeping everything else
    awk -v b="$BLOCK_BEGIN" -v e="$BLOCK_END" '
      $0 == b { skip = 1 }
      !skip   { print }
      $0 == e { skip = 0 }
    ' "$bashrc" >"$new"
  fi

  {
    printf '%s\n' "$BLOCK_BEGIN"
    cat <<'EOF'
# Managed by bash.sh. Changes inside this block are lost on the next run.
if [[ -d "${KREW_ROOT:-$HOME/.krew}/bin" ]]; then
  export PATH="${KREW_ROOT:-$HOME/.krew}/bin:$PATH"
fi

if [[ $- == *i* ]]; then
  ## fzf ##
  if type fzf >/dev/null 2>&1; then
    if [[ -f ~/.fzfrc ]]; then export FZF_DEFAULT_OPTS_FILE=~/.fzfrc; fi
    eval "$(fzf --bash 2>/dev/null)"
  fi
fi
EOF
    printf '%s\n' "$BLOCK_END"
  } >>"$new"

  bash -n "$new" || die "The generated .bashrc is not valid; $bashrc was left unchanged"
  write_file "$bashrc" <"$new"
}

summary() {
  printf '\n'
  if [[ $WARNINGS -eq 0 ]]; then
    printf '%s%sSetup complete.%s\n' "$BOLD" "$GREEN" "$RESET"
  else
    printf '%s%sSetup finished with %d warning(s).%s\n' "$BOLD" "$YELLOW" "$WARNINGS" "$RESET"
  fi
  printf '  Log:         %s\n' "$LOG_FILE"
  printf '  Next step:   %sexec bash%s\n\n' "$CYAN" "$RESET"
}

# ------------------------------------------------------------------------------
# Main
# ------------------------------------------------------------------------------
main() {
  setup_colors

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --tools) INSTALL_TOOLS=true ;;
      --docker) INSTALL_DOCKER=true ;;
      --tailscale) INSTALL_TAILSCALE=true ;;
      --full)
        FULL=true
        INSTALL_TOOLS=true
        INSTALL_DOCKER=true
        INSTALL_TAILSCALE=true
        ;;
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

  if $INSTALL_TOOLS; then TOTAL_STEPS=$((TOTAL_STEPS + 1)); fi
  if $INSTALL_DOCKER; then TOTAL_STEPS=$((TOTAL_STEPS + 1)); fi
  if $INSTALL_TAILSCALE; then TOTAL_STEPS=$((TOTAL_STEPS + 1)); fi

  [[ "$(uname -s)" == "Linux" ]] || die "This script supports Linux only"

  mkdir -p "$LOG_DIR"
  : >"$LOG_FILE"
  TMP_DIR="$(mktemp -d)"
  trap cleanup EXIT
  trap 'error "Command failed on line $LINENO: $BASH_COMMAND"' ERR

  banner
  preflight
  if $INSTALL_TAILSCALE; then ask_tailscale_key; fi
  install_prerequisites
  if $INSTALL_TOOLS; then install_tools; fi
  if $INSTALL_DOCKER; then install_docker; fi
  if $INSTALL_TAILSCALE; then install_tailscale; fi
  configure_shell
  summary
}

# Called last so that a partially downloaded script never runs
main "$@"

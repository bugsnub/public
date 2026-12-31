#!/bin/sh
#
# Test the scripts inside a throwaway container, as root:
#   docker run --rm -v "$PWD:/repo:ro" ubuntu:24.04 sh /repo/tests/run.sh
#
# This changes files in /etc and the home folder: never run it on a real machine.

set -eu
if [ ! -e /.dockerenv ]; then
  echo "Run this in a container only" >&2
  exit 1
fi

cd "$(dirname "$0")/.."
export PYTHONDONTWRITEBYTECODE=1 TERM=dumb
. /etc/os-release

section() { printf '\n===== %s: %s\n' "$PRETTY_NAME" "$*"; }
fail() {
  echo "FAILED: $*" >&2
  exit 1
}

section "install Python"
{
  case "$ID" in
    ubuntu) apt-get update && apt-get install -y python3 curl ca-certificates ;;
    alpine) apk add python3 curl openrc ;;
    amzn) yum install -y python3 ;;
    rocky) dnf install -y python3 ;;
  esac
} >/tmp/install.log 2>&1 || {
  tail -n 20 /tmp/install.log
  fail "Python could not be installed"
}
python3 --version

if command -v python2 >/dev/null; then
  section "Python 2 is refused"
  for script in set-limits.py bash.py rke2.py; do
    if python2 - <"$script" 2>/tmp/err; then fail "$script ran on Python 2"; fi
    cat /tmp/err
    grep -q 'needs Python 3.7 or later, not 2.7' /tmp/err || fail "$script gave no clear warning"
  done
fi

section "unit tests"
python3 -m unittest discover -s tests

section "set-limits.py"
before="$(ls /etc/sysctl.d 2>/dev/null || true)"
python3 - --dry-run <set-limits.py >/tmp/dry 2>&1 || {
  cat /tmp/dry
  fail "dry run"
}
[ "$(ls /etc/sysctl.d 2>/dev/null || true)" = "$before" ] || fail "the dry run changed files"
[ ! -e "$HOME/.cache/limits-setup" ] || fail "the dry run left a log"
# Containers cannot change most kernel settings, so expect warnings here
python3 - --yes <set-limits.py
grep -q '^fs.inotify.max_user_instances = ' /etc/sysctl.d/98-inotify.conf || fail "no inotify limit"
if [ "$ID" = ubuntu ]; then
  [ "$(grep -c pam_limits /etc/pam.d/common-session)" -eq 1 ] || fail "pam_limits line"
  grep -q pam_unix /etc/pam.d/common-session || fail "pam_unix was lost"
fi
if [ "$ID" = alpine ]; then grep -q '^rc_ulimit=' /etc/rc.conf || fail "rc_ulimit"; fi
python3 - --yes <set-limits.py >/tmp/again 2>&1 || fail "second run"
if grep Wrote /tmp/again; then fail "the second run changed files again"; fi

section "bash.py"
printf 'alias keep=me\n' >"$HOME/.bashrc"
python3 - --yes <bash.py
grep -q 'alias keep=me' "$HOME/.bashrc" || fail ".bashrc content was lost"
bash -n "$HOME/.bashrc" || fail ".bashrc is not valid"
python3 - --yes <bash.py >/tmp/again 2>&1 || fail "second run"
if grep Wrote /tmp/again; then fail "the second run changed files again"; fi
python3 - --full --dry-run <bash.py

section "rke2.py"
# There is no systemd in a container, so it has to stop with a clear message
if python3 - --yes <rke2.py >/tmp/rke2 2>&1; then fail "rke2.py ran without systemd"; fi
cat /tmp/rke2
grep -Eq "'systemctl' is required|running systemd" /tmp/rke2 || fail "unclear message"

section "all passed"

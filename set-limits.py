#!/usr/bin/env python3
"""Raise file, inotify and kernel limits on Linux.

Safe to re-run: files are backed up before they change, and limits that are
already higher than the values below are kept.

Needs Python 3.9 or later, and only the standard library. See README.md for usage.
"""

import argparse
import collections
import difflib
import glob
import logging
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback

PROC_SYS = "/proc/sys"
SYSCTL_DIR = "/etc/sysctl.d"
NOFILE = 1048576
MODULES = ("br_netfilter", "overlay", "nf_conntrack")

# RKE2's own ports and the NodePort range. Outgoing connections must not use them,
# as ip_local_port_range below includes them. Services can still listen on them.
RESERVED_PORTS = "2379-2381,6443,8472,9099,9345,10250,30000-32767"

# "min" keeps a current value that is already higher; "set" uses exactly this value;
# "add" adds these ports to the ones already listed.
KERNEL_SETTINGS = {}
KERNEL_SETTINGS["bbr"] = (
    "96-bbr.conf",
    (
        ("set", "net.core.default_qdisc", "fq"),
        ("set", "net.ipv4.tcp_congestion_control", "bbr"),
    ),
)
KERNEL_SETTINGS["network"] = (
    "97-kubernetes-network.conf",
    (
        ("set", "net.ipv4.ip_forward", "1"),
        ("min", "net.core.somaxconn", "32768"),
        ("min", "net.core.netdev_max_backlog", "16384"),
        ("min", "net.ipv4.tcp_max_syn_backlog", "8192"),
        ("min", "net.core.rmem_max", "134217728"),
        ("min", "net.core.wmem_max", "134217728"),
        ("set", "net.ipv4.tcp_rmem", "4096 131072 33554432"),
        ("set", "net.ipv4.tcp_wmem", "4096 65536 67108864"),
        ("add", "net.ipv4.ip_local_reserved_ports", RESERVED_PORTS),
        ("set", "net.ipv4.ip_local_port_range", "1024 65535"),
        ("min", "net.ipv4.neigh.default.gc_thresh1", "8192"),
        ("min", "net.ipv4.neigh.default.gc_thresh2", "32768"),
        ("min", "net.ipv4.neigh.default.gc_thresh3", "65536"),
        ("min", "net.netfilter.nf_conntrack_max", "1048576"),
        ("set", "net.netfilter.nf_conntrack_tcp_timeout_established", "86400"),
        ("min", "net.core.netdev_budget", "600"),
        ("min", "net.core.netdev_budget_usecs", "8000"),
        ("set", "vm.swappiness", "1"),
        ("min", "vm.max_map_count", "262144"),
        ("min", "fs.nr_open", "2097152"),
        ("min", "kernel.pid_max", "4194304"),
    ),
)
KERNEL_SETTINGS["bridge"] = (
    "97-kubernetes-bridge.conf",
    (
        ("set", "net.bridge.bridge-nf-call-iptables", "1"),
        ("set", "net.bridge.bridge-nf-call-ip6tables", "1"),
    ),
)
# Running out of inotify instances is also reported as "too many open files"
KERNEL_SETTINGS["inotify"] = (
    "98-inotify.conf",
    (
        ("min", "fs.inotify.max_queued_events", "32768"),
        ("min", "fs.inotify.max_user_instances", "8192"),
        ("min", "fs.inotify.max_user_watches", "1048576"),
        ("min", "fs.file-max", "2097152"),
    ),
)
IPV6_SETTINGS = (
    "99-disable-ipv6.conf",
    (
        ("set", "net.ipv6.conf.all.disable_ipv6", "1"),
        ("set", "net.ipv6.conf.default.disable_ipv6", "1"),
    ),
)
GROUPS = ["modules"] + list(KERNEL_SETTINGS) + ["nofile"]


# ------------------------------------------------------------------------------
# Shared helpers: keep this section identical in every script. Each script is
# downloaded on its own, so they cannot import a common module. The syntax must
# also stay readable for Python 2.7, or it cannot show that it is unsupported.
# ------------------------------------------------------------------------------
VERSION = "v1.0.2"
BASE_URL = "https://raw.githubusercontent.com/bugsnub/public/" + VERSION
# The current and the previous release of each distribution (LTS only for Ubuntu),
# except Amazon Linux and Oracle Linux, where only one release is supported.
# A major version also covers its minor releases, such as 9.9.
SUPPORTED = {
    "ubuntu": ("26.04", "24.04"),
    "rocky": ("10", "9"),
    "alpine": ("3.25", "3.24"),
    "amzn": ("2023",),
    "ol": ("9",),
}
SUPPORTED_NAMES = (
    "Ubuntu 26.04 and 24.04, Rocky Linux 10 and 9, Alpine 3.25 and 3.24, "
    "Amazon Linux 2023, and Oracle Linux 9"
)
STAMP = time.strftime("%Y%m%d-%H%M%S")
STEP, OK = 22, 25
SECRET = re.compile(r"((?:token|password|secret)[\w.-]*[\"']?\s*[:=]).*", re.IGNORECASE)

OPTIONS = argparse.Namespace(dry_run=False, yes=False, log_file=None)
TEMP_DIR = tempfile.gettempdir()
WARNINGS = []

log = logging.getLogger("setup")
Result = collections.namedtuple("Result", "ok out err")


class SetupError(Exception):
    """A problem that stops the script, worded for the person running it."""


def to_text(data):
    """Decode bytes so that to_bytes() can turn them back unchanged."""
    return data.decode("utf-8", "surrogateescape")


def to_bytes(text):
    return text.encode("utf-8", "surrogateescape")


# Logging ----------------------------------------------------------------------
class ConsoleFormatter(logging.Formatter):
    COLORS = {"DEBUG": "2", "INFO": "34", "OK": "32", "WARN": "33", "ERROR": "31"}

    def __init__(self, color):
        super().__init__()
        self.color = color

    def paint(self, code, text):
        return "\033[{0}m{1}\033[0m".format(code, text) if self.color else text

    def format(self, record):
        message = record.getMessage()
        if record.levelno == STEP:
            return "\n" + self.paint("1;35", message)
        level = self.paint(self.COLORS[record.levelname], record.levelname.ljust(5))
        return "{0} {1} {2}".format(self.paint("2", time.strftime("%H:%M:%S")), level, message)


class WarningCollector(logging.Handler):
    def emit(self, record):
        if record.levelno == logging.WARNING:
            WARNINGS.append(record.getMessage())


class BelowWarning(logging.Filter):
    def filter(self, record):
        return record.levelno < logging.WARNING


def use_color(stream):
    return (
        not getattr(OPTIONS, "no_color", False)
        and not os.environ.get("NO_COLOR")
        and os.environ.get("TERM", "dumb") != "dumb"
        and stream.isatty()
    )


def setup_logging(name):
    """Log to the terminal, and in full detail to a file."""
    logging.raiseExceptions = False
    for level, label in ((STEP, "STEP"), (OK, "OK"), (logging.WARNING, "WARN")):
        logging.addLevelName(level, label)
    log.setLevel(logging.DEBUG)
    log.propagate = False

    for stream, level in ((sys.stdout, logging.INFO), (sys.stderr, logging.WARNING)):
        handler = logging.StreamHandler(stream)
        handler.setFormatter(ConsoleFormatter(use_color(stream)))
        if stream is sys.stdout:
            handler.addFilter(BelowWarning())
            if OPTIONS.verbose:
                level = logging.DEBUG
            elif OPTIONS.quiet:
                level = logging.WARNING
        handler.setLevel(level)
        log.addHandler(handler)
    log.addHandler(WarningCollector())

    # A dry run leaves nothing behind unless a log file is asked for
    if OPTIONS.dry_run and not OPTIONS.log_file:
        return
    path = OPTIONS.log_file or os.path.join(home(), ".cache", name, STAMP + ".log")
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        handler = logging.FileHandler(path, encoding="utf-8")
    except OSError as error:
        OPTIONS.log_file = None
        log.warning("Continuing without a log file: %s", error)
        return
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-5s %(message)s"))
    log.addHandler(handler)
    OPTIONS.log_file = path


def log_lines(level, text):
    """Log untrusted text line by line, without secrets or undecodable bytes."""
    for line in text.splitlines():
        line = line.encode("utf-8", "replace").decode("utf-8")
        log.log(level, "    %s", SECRET.sub(r"\1 [hidden]", line))


# Prompts ----------------------------------------------------------------------
def has_terminal():
    try:
        os.close(os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY))
        return True
    except OSError:
        return False


def can_ask():
    return not OPTIONS.yes and not OPTIONS.dry_run and has_terminal()


def ask(question):
    """Ask on the terminal, as stdin is the script itself under 'curl | python3 -'."""
    with open("/dev/tty", "wb", 0) as terminal:
        terminal.write(to_bytes("\n  {0} ".format(question)))
    with open("/dev/tty", "rb", 0) as terminal:
        answer = terminal.readline()
    if not answer:  # Ctrl-D
        raise KeyboardInterrupt
    return to_text(answer).strip()


def confirm(question, default):
    """Ask a yes or no question. Without a terminal, or with --yes, use the default."""
    if not can_ask():
        return default
    while True:
        answer = ask("{0} [{1}]".format(question, "Y/n" if default else "y/N")).lower()
        if answer in ("", "y", "yes", "n", "no"):
            return answer.startswith("y") if answer else default


# Commands ---------------------------------------------------------------------
def as_root(command):
    if os.geteuid() == 0:
        return list(command)
    return ["sudo" if shutil.which("sudo") else "doas"] + list(command)


def run(command, root=False, stdin="", private=False):
    """Run a command and log it. With private, its output is kept out of the log."""
    command = as_root(command) if root else list(command)
    log.debug("$ %s", " ".join(command))
    try:
        process = subprocess.run(command, input=to_bytes(stdin), capture_output=True)
    except OSError as error:
        log.debug("    %s", error)
        return Result(False, "", str(error))
    result = Result(process.returncode == 0, to_text(process.stdout), to_text(process.stderr))
    if not private:
        log_lines(logging.DEBUG, result.out + result.err)
    if not result.ok:
        log.debug("    exit code %d", process.returncode)
    return result


def must_run(command, problem, root=False):
    result = run(command, root=root)
    if not result.ok:
        raise SetupError(problem)
    return result


def get_root_access():
    if os.geteuid() == 0 or OPTIONS.dry_run:
        return
    if not shutil.which("sudo") and not shutil.which("doas"):
        raise SetupError("Run this as root, or install sudo or doas")
    if shutil.which("sudo") and run(["sudo", "-n", "true"]).ok:
        return
    log.info("Administrator access is needed")
    if subprocess.call(["sudo", "-v"] if shutil.which("sudo") else ["doas", "true"]) != 0:
        raise SetupError("Could not get administrator access")


# Files ------------------------------------------------------------------------
def home():
    return os.path.expanduser("~")


def read_file(path):
    """Return the contents of a file, or None if it is missing or unreadable."""
    try:
        with open(path, "rb") as source:
            return to_text(source.read())
    except PermissionError:
        if OPTIONS.dry_run or os.geteuid() == 0:
            return None
    except OSError:
        return None
    result = run(["cat", path], root=True, private=True)
    return result.out if result.ok else None


def needs_change(path, text):
    """Report whether a file differs from text, showing the changes."""
    old = read_file(path)
    if old == text:
        log.log(OK, "%s is up to date", path)
        return False
    level = logging.DEBUG
    if OPTIONS.dry_run:
        level = logging.INFO
        log.info("Would %s %s:", "create" if old is None else "change", path)
    changes = difflib.unified_diff((old or "").splitlines(), text.splitlines(), n=0, lineterm="")
    log_lines(level, "\n".join(line for line in changes if line[:3] not in ("---", "+++", "@@ ")))
    return True


def write_root_file(path, text):
    """Write a root-owned file, backing up the old one. Return True if it changed."""
    path = os.path.realpath(path)
    if not needs_change(path, text):
        return False
    if OPTIONS.dry_run:
        return True
    source = os.path.join(TEMP_DIR, "new-file")
    with open(source, "wb") as target:
        target.write(to_bytes(text))
    problem = "Could not write " + path
    must_run(["mkdir", "-p", os.path.dirname(path)], problem, root=True)
    if run(["test", "-f", path], root=True).ok:
        backup = "{0}.bak-{1}".format(path, STAMP)
        must_run(["cp", "-p", path, backup], "Could not back up " + path, root=True)
        log.info("Backed up %s to %s", path, backup)
    # Copy next to the target, then rename, so the file is never half written
    new = "{0}.tmp-{1}".format(path, STAMP)
    must_run(["cp", source, new], problem, root=True)
    must_run(["chown", "0:0", new], problem, root=True)
    must_run(["chmod", "644", new], problem, root=True)
    must_run(["mv", "-f", new, path], problem, root=True)
    log.log(OK, "Wrote %s", path)
    return True


# Start and finish -------------------------------------------------------------
def new_parser(description, epilog):
    parser = argparse.ArgumentParser(
        description=description,
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=VERSION)
    common = parser.add_argument_group("common options")
    common.add_argument("-y", "--yes", action="store_true", help="do not ask any questions")
    common.add_argument(
        "-n", "--dry-run", action="store_true", help="show what would change, and change nothing"
    )
    detail = common.add_mutually_exclusive_group()
    detail.add_argument("-v", "--verbose", action="store_true", help="also show commands run")
    detail.add_argument("-q", "--quiet", action="store_true", help="only show warnings and errors")
    common.add_argument("--no-color", action="store_true", help="disable coloured output")
    common.add_argument("--log-file", metavar="PATH", help="write the log to this file")
    return parser


def os_release():
    values = {}
    for line in (read_file("/etc/os-release") or "").splitlines():
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip("\"'")
    return values


def show_system():
    name = os_release().get("PRETTY_NAME") or "Linux"
    log.info("System: %s (%s), Python %s", name, platform.machine(), platform.python_version())


def run_steps(steps):
    for number, (title, action) in enumerate(steps, 1):
        log.log(STEP, "[%d/%d] %s", number, len(steps), title)
        action()


def refuse(reason):
    sys.stderr.write("WARN  {0}. Nothing was changed.\n".format(reason))
    sys.exit(1)


def check_support():
    """Warn and exit on anything but a supported Python, system and distribution."""
    if sys.version_info < (3, 9):
        refuse("This script needs Python 3.9 or later, not " + platform.python_version())
    system = platform.system()
    if system != "Linux":
        name = {"Darwin": "macOS"}.get(system, system or "this system")
        refuse("This script only runs on Linux, not on " + name)
    release = os_release()
    version = release.get("VERSION_ID", "")
    for supported in SUPPORTED.get(release.get("ID"), ()):
        if version == supported or version.startswith(supported + "."):
            return
    name = release.get("PRETTY_NAME") or "this distribution"
    refuse("This script supports {0}, not {1}".format(SUPPORTED_NAMES, name))


def stop(_signal, _frame):
    sys.exit(143)


def start(main):
    """Run main() with the checks, temporary folder and error handling it needs."""
    global TEMP_DIR
    check_support()
    signal.signal(signal.SIGTERM, stop)
    # Root tools are often missing from a normal user's PATH
    path = os.environ.get("PATH") or "/usr/bin"
    os.environ["PATH"] = path + ":/usr/local/bin:/usr/sbin:/sbin:/bin"
    TEMP_DIR = tempfile.mkdtemp(prefix="setup-")
    code = 1
    try:
        main()
        code = 0
    except SetupError as error:
        log.error("%s", error)
    except KeyboardInterrupt:
        log.error("Cancelled")
        code = 130
    except Exception as error:
        log.error("Unexpected problem: %s: %s", type(error).__name__, error)
        log_lines(logging.DEBUG, traceback.format_exc())
    finally:
        shutil.rmtree(TEMP_DIR, ignore_errors=True)
    if code and OPTIONS.log_file:
        log.error("Setup did not complete. Log: %s", OPTIONS.log_file)
    sys.exit(code)


# ------------------------------------------------------------------------------
# Kernel settings
# ------------------------------------------------------------------------------
def kernel_path(key):
    return os.path.join(PROC_SYS, key.replace(".", "/"))


def kernel_get(key):
    """Return the running value with single spaces, or None if there is none."""
    value = read_file(kernel_path(key))
    return None if value is None else " ".join(value.split())


def kernel_set(key, value):
    # /proc/sys is used directly, as minimal systems have no sysctl command
    run(["tee", kernel_path(key)], root=True, stdin=value + "\n")
    return kernel_get(key) == value


def merge_ports(*lists):
    """Combine port lists such as "80,90-99", written the way the kernel shows them."""
    ports = set()
    for item in ",".join(lists).split(","):
        if item.strip():
            first, _, last = item.partition("-")
            ports.update(range(int(first), int(last or first) + 1))
    ranges = []
    for port in sorted(ports):
        if ranges and port == ranges[-1][1] + 1:
            ranges[-1][1] = port
        else:
            ranges.append([port, port])
    return ",".join(str(a) if a == b else "{0}-{1}".format(a, b) for a, b in ranges)


def load_modules():
    write_root_file("/etc/modules-load.d/k8s.conf", "\n".join(MODULES) + "\n")
    if OPTIONS.dry_run:
        return
    # The bridge and conntrack settings only exist once these are loaded
    for module in MODULES:
        if not run(["modprobe", module], root=True).ok:
            log.info("Could not load %s now (it may be built in)", module)


def apply_settings(settings):
    """Apply settings to the running kernel and return the values to save."""
    values, failed = {}, []
    for mode, key, value in settings:
        current = kernel_get(key)
        if mode == "min" and current and int(current) > int(value):
            value = current
        elif mode == "add":
            value = merge_ports(current or "", value)
        values[key] = value
        if current == value:
            continue
        shown = "not available" if current is None else current or "none"
        if OPTIONS.dry_run:
            log.info("Would set %s: %s -> %s", key, shown, value)
        elif kernel_set(key, value):
            log.log(OK, "%s: %s -> %s", key, shown, value)
        else:
            failed.append(key)
    if failed:
        log.warning("Saved, but not active on the running kernel: %s", " ".join(failed))
    return values


def parse_sysctl(path):
    values = {}
    for line in (read_file(path) or "").splitlines():
        key, equals, value = line.strip().partition("=")
        if equals and key[0:1] not in ("#", ";"):
            values[key.strip().lstrip("-").replace("/", ".")] = " ".join(value.split())
    return values


def check_overrides(saved):
    """Warn about files that are read later and so undo these settings at boot."""
    final = {}
    for path in sorted(set(glob.glob(SYSCTL_DIR + "/*.conf")) | set(saved)) + ["/etc/sysctl.conf"]:
        for key, value in (saved.get(path) or parse_sysctl(path)).items():
            final[key] = (value, path)
    for values in saved.values():
        for key, value in values.items():
            if final[key][0] != value:
                log.warning("%s has a different %s, which may win at boot", final[key][1], key)


def kernel_settings():
    chosen = [group for name, group in KERNEL_SETTINGS.items() if name not in OPTIONS.skip]
    if OPTIONS.disable_ipv6:
        chosen.append(IPV6_SETTINGS)
    saved = {}
    for filename, settings in chosen:
        path = os.path.join(SYSCTL_DIR, filename)
        saved[path] = apply_settings(settings)
        lines = ["{0} = {1}\n".format(key, value) for key, value in saved[path].items()]
        write_root_file(path, "".join(lines))
    check_overrides(saved)


# ------------------------------------------------------------------------------
# Open file limits
# ------------------------------------------------------------------------------
def login_limits():
    if not os.path.isdir("/etc/security"):
        log.info("PAM limits are not used on this system")
        return
    # A login limit above fs.nr_open would lock users out
    highest = kernel_get("fs.nr_open") or "0"
    if int(highest) < NOFILE:
        log.warning("fs.nr_open is %s, so login limits were left alone", highest)
        return
    lines = [
        "{0} {1} nofile {2}\n".format(who, kind, NOFILE)
        for who in ("*", "root")
        for kind in ("soft", "hard")
    ]
    write_root_file("/etc/security/limits.d/99-nofile.conf", "".join(lines))

    # Ubuntu only; the other distributions enable pam_limits themselves.
    # Add the line if it is missing: replacing the file would break logins.
    if os_release().get("ID") != "ubuntu":
        return
    for path in ("/etc/pam.d/common-session", "/etc/pam.d/common-session-noninteractive"):
        text = read_file(path)
        if text and not re.search(r"^\s*session\s.*pam_limits\.so", text, re.MULTILINE):
            write_root_file(path, text.rstrip("\n") + "\nsession required pam_limits.so\n")


def service_limits():
    if shutil.which("systemctl"):
        write_root_file(
            "/etc/systemd/system.conf.d/99-kubernetes-nofile.conf",
            "[Manager]\nDefaultLimitNOFILE={0}\n".format(NOFILE),
        )
        write_root_file(
            "/etc/systemd/system/containerd.service.d/override-limitnofile.conf",
            "[Service]\nLimitNOFILE={0}\n".format(NOFILE),
        )
        if os.path.isdir("/run/systemd/system") and not OPTIONS.dry_run:
            if not run(["systemctl", "daemon-reload"], root=True).ok:
                log.warning("Could not reload systemd")
        return
    text = read_file("/etc/rc.conf")
    if not shutil.which("openrc") or text is None:
        log.info("No systemd or OpenRC found; service limits were left alone")
    elif re.search(r"^\s*rc_ulimit=", text, re.MULTILINE):
        log.info("rc_ulimit is already set in /etc/rc.conf; left as it is")
    else:
        write_root_file("/etc/rc.conf", '{0}\nrc_ulimit="-n {1}"\n'.format(text, NOFILE))


def file_limits():
    login_limits()
    service_limits()


def restart_services():
    if not os.path.isdir("/run/systemd/system"):
        log.warning("--restart needs systemd; restart your services yourself")
        return
    for service in ("systemd-journald", "containerd", "kubelet"):
        if not run(["systemctl", "is-active", "--quiet", service]).ok:
            continue
        if OPTIONS.dry_run:
            log.info("Would restart %s", service)
        elif run(["systemctl", "restart", service], root=True).ok:
            log.log(OK, "Restarted %s", service)
        else:
            log.warning("Could not restart %s", service)
    # kubelet starts a new kube-proxy container; other nodes are not touched
    if shutil.which("crictl") and not OPTIONS.dry_run:
        for container in run(["crictl", "ps", "-q", "--name", "kube-proxy"], root=True).out.split():
            if not run(["crictl", "stop", container], root=True).ok:
                log.warning("Could not restart kube-proxy")


# ------------------------------------------------------------------------------
# Main
# ------------------------------------------------------------------------------
def parse_args():
    parser = new_parser(
        "Raise file, inotify and kernel limits on Linux.",
        "example:\n  curl -fsSL {0}/set-limits.py | python3 - --dry-run".format(BASE_URL),
    )
    parser.add_argument(
        "--skip",
        action="append",
        choices=GROUPS,
        default=[],
        help="leave out one group of settings; can be repeated",
    )
    parser.add_argument(
        "--disable-ipv6",
        action="store_true",
        help="also turn IPv6 off, which drops IPv6 connections including SSH",
    )
    parser.add_argument(
        "--restart",
        action="store_true",
        help="also restart containerd, kubelet, journald and this node's kube-proxy, "
        "so they use the new file limits (systemd only)",
    )
    parser.parse_args(namespace=OPTIONS)


def main():
    parse_args()
    setup_logging("limits-setup")
    show_system()

    steps = []
    if "modules" not in OPTIONS.skip:
        steps.append(("Loading kernel modules", load_modules))
    steps.append(("Applying kernel settings", kernel_settings))
    if "nofile" not in OPTIONS.skip:
        steps.append(("Raising open file limits", file_limits))
    if OPTIONS.restart:
        steps.append(("Restarting services", restart_services))

    if can_ask():
        log.info("This changes kernel settings and files in /etc. Use --dry-run to preview it.")
        if OPTIONS.disable_ipv6:
            log.info("IPv6 will be turned off, which drops SSH sessions that use it")
        if not confirm("Raise the limits on this machine?", True):
            log.info("Nothing was changed")
            return
    get_root_access()
    run_steps(steps)

    log.log(STEP, "Summary")
    if OPTIONS.dry_run:
        log.log(OK, "Dry run finished; nothing was changed")
        return
    if WARNINGS:
        log.info("Finished with %d warning(s)", len(WARNINGS))
    else:
        log.log(OK, "All limits are in place")
    log.info("Log in again for the new shell limits; running services need a restart for theirs")
    if OPTIONS.log_file:
        log.info("Log: %s", OPTIONS.log_file)


# Called last so that a partially downloaded script never runs
if __name__ == "__main__":
    start(main)

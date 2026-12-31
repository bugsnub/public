#!/usr/bin/env python3
"""Install and configure a single RKE2 server node.

Runs set-limits.py first, to raise the file, inotify and kernel limits.

Safe to re-run: files are backed up before they change, TLS SANs already
configured are kept, and an installed RKE2 is not upgraded.

Needs Python 3.9 or later, and only the standard library. See README.md for usage.
"""

import argparse
import collections
import difflib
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

INSTALLER_URL = "https://get.rke2.io"
CONFIG_DIR = "/etc/rancher/rke2"
DATA_DIR = "/var/lib/rancher/rke2"
KUBECTL = DATA_DIR + "/bin/kubectl"
RESOLV_CONF = "/run/systemd/resolve/resolv.conf"
START_TIMEOUT = 900
READY_TIMEOUT = 300

KUBELET_CONFIG = """\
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
"""

# Name the DNS service kube-dns, so kube-dns.kube-system.svc.cluster.local
# resolves at startup.
COREDNS_CONFIG = """\
apiVersion: helm.cattle.io/v1
kind: HelmChartConfig
metadata:
  name: rke2-coredns
  namespace: kube-system
spec:
  valuesContent: |-
    service:
      name: kube-dns
"""

# Calico (canal) marks default to 0xffff0000, overlapping Tailscale's 0xff0000
# bits: replies to Tailscale clients then route out eth0 instead of tailscale0.
# Keep Felix on the top byte.
CANAL_CONFIG = """\
apiVersion: helm.cattle.io/v1
kind: HelmChartConfig
metadata:
  name: rke2-canal
  namespace: kube-system
spec:
  valuesContent: |-
    calico:
      felixIptablesMarkMask: "0xff000000"
"""

# Set by one step and used by a later one
STATE = {"sans": ["127.0.0.1", "localhost", "::1"], "restart": False}


# ------------------------------------------------------------------------------
# Shared helpers: keep this section identical in every script. Each script is
# downloaded on its own, so they cannot import a common module. The syntax must
# also stay readable for Python 2.7, or it cannot show that it is unsupported.
# ------------------------------------------------------------------------------
VERSION = "v1.0.5"
BASE_URL = "https://raw.githubusercontent.com/bugsnub/scripts/" + VERSION
# The current and the previous release of each distribution (LTS only for Ubuntu),
# except Amazon Linux and Oracle Linux, where only one release is supported.
# A major version also covers its minor releases, such as 9.9.
SUPPORTED = {
    "ubuntu": ("26.04", "24.04"),
    "rocky": ("10", "9"),
    "amzn": ("2023",),
    "ol": ("9",),
}
SUPPORTED_NAMES = (
    "Ubuntu 26.04 and 24.04, Rocky Linux 10 and 9, Amazon Linux 2023, and Oracle Linux 9"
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
# TLS SANs
# ------------------------------------------------------------------------------
def valid_san(san):
    """Accept an IPv4 address, an IPv6 address or a DNS name."""
    if re.match(r"^[0-9.]+$", san):
        parts = san.split(".")
        return len(parts) == 4 and all(re.match(r"^\d{1,3}$", p) and int(p) < 256 for p in parts)
    if ":" in san:
        return san.count(":") > 1 and re.match(r"^[0-9A-Fa-f:.]+$", san) is not None
    label = r"[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?"
    return re.match(r"^(\*\.)?({0}\.)*{0}$".format(label), san) is not None


def san_list(text):
    """Split a list separated by commas or spaces, rejecting it if any entry is invalid."""
    sans = text.replace(",", " ").split()
    for san in sans:
        if not valid_san(san):
            raise argparse.ArgumentTypeError("not a valid IP address or hostname: " + san)
    return sans


def add_sans(sans):
    for san in sans:
        if san not in STATE["sans"]:
            STATE["sans"].append(san)


def host_addresses():
    """Return every IPv4 and IPv6 address of this machine that stays the same."""
    # Kubernetes creates these after the install. Including them would change the
    # configuration, and so restart RKE2, each time this script runs.
    skip = r"veth|cali|cni|flannel|cilium|lxc|kube|nodelocaldns"
    found = []
    for line in run(["ip", "-o", "addr", "show", "up", "scope", "global"]).out.splitlines():
        fields = line.split()
        if len(fields) < 4 or fields[2] not in ("inet", "inet6") or re.match(skip, fields[1]):
            continue
        # IPv6 privacy addresses are replaced daily
        if "temporary" not in fields and "deprecated" not in fields:
            found.append(fields[3].split("/")[0])
    return found


def configured_sans():
    found, in_list = [], False
    for line in (read_file(CONFIG_DIR + "/config.yaml") or "").splitlines():
        if line.startswith("tls-san:"):
            in_list = True
        elif in_list and line.strip().startswith("-"):
            found.append(line.strip()[1:].strip().strip("\"'"))
        else:
            in_list = False
    return [san for san in found if valid_san(san)]


def choose_sans():
    add_sans(host_addresses() + configured_sans())
    log.info("Included by default: %s", ", ".join(STATE["sans"]))
    for sans in OPTIONS.tls_san:
        add_sans(sans)
    if not OPTIONS.tls_san and can_ask():
        log.info("Add any other IP or hostname you will use to reach this cluster,")
        log.info("such as a public IP or DNS name. Separate several with commas.")
        while True:
            try:
                add_sans(san_list(ask("Extra TLS SANs (press Enter for none):")))
                break
            except argparse.ArgumentTypeError as error:
                log.error("Try again: %s", error)
    log.log(OK, "Using %d TLS SANs: %s", len(STATE["sans"]), ", ".join(STATE["sans"]))


# ------------------------------------------------------------------------------
# Steps
# ------------------------------------------------------------------------------
def is_active(service):
    return run(["systemctl", "is-active", "--quiet", service]).ok


def check_system():
    if platform.machine() not in ("x86_64", "amd64", "aarch64", "arm64"):
        raise SetupError("RKE2 supports x86_64 and arm64 only")
    for command in ("curl", "tar", "systemctl"):
        if not shutil.which(command):
            raise SetupError("'{0}' is required".format(command))
    if not os.path.isdir("/run/systemd/system"):
        raise SetupError("RKE2 needs a system running systemd")
    if is_active("rke2-agent"):
        raise SetupError("This machine is already an RKE2 agent")
    if is_active("k3s"):
        raise SetupError("K3s is running on this machine and would conflict with RKE2")
    user = os.environ.get("SUDO_USER", "root")
    if os.geteuid() == 0 and user != "root":
        log.warning("Running under sudo: the kubeconfig goes to %s, not %s's home", home(), user)
    get_root_access()
    log.log(OK, "This machine can run RKE2")


def needs_kernel_modules():
    release = os_release()
    return release.get("ID") == "rocky" and release.get("VERSION_ID", "").startswith("10")


def install_kernel_modules():
    """Install the modules RKE2 needs on Rocky Linux 10, for the running kernel."""
    name = "kernel-modules-extra"
    package = "{0}-{1}".format(name, platform.release())
    if run(["rpm", "-q", package]).ok:
        log.log(OK, "Already installed: %s", package)
    elif is_active("rke2-server"):
        log.info("RKE2 is already running; %s was not installed", name)
    elif OPTIONS.dry_run:
        log.info("Would install %s", package)
    elif run(["dnf", "install", "-y", package], root=True).ok:
        log.log(OK, "Installed %s", package)
    else:
        # Package mirrors only keep the modules of recent kernels
        must_run(["dnf", "install", "-y", name], "Could not install " + name, root=True)
        raise SetupError(
            "Installed {0} for a newer kernel: reboot, then run this again".format(name)
        )


def set_limits():
    """Run set-limits.py. RKE2 also works without it, so a problem is only a warning."""
    if OPTIONS.dry_run:
        log.info("Would download and run %s", BASE_URL + "/set-limits.py")
        return
    script = os.path.join(TEMP_DIR, "set-limits.py")
    if not run(["curl", "-fsSL", BASE_URL + "/set-limits.py", "-o", script]).ok:
        log.warning("Could not download set-limits.py; the system limits were not changed")
        return
    options = ["--yes", "--no-color", "--log-file", os.devnull]
    result = run([sys.executable or "python3", script] + options, root=True)
    for line in result.err.splitlines():
        if " WARN " in line:
            log.warning("set-limits.py: %s", line.split(" WARN ", 1)[1].strip())
    if result.ok:
        log.log(OK, "Applied set-limits.py")
    else:
        log.warning("set-limits.py did not complete; continuing without it")


def find_rke2():
    # sudo's PATH often leaves out /usr/local/bin, so use the full path
    for path in ("/usr/local/bin/rke2", "/usr/bin/rke2", "/opt/rke2/bin/rke2"):
        if os.access(path, os.X_OK):
            return path
    return None


def rke2_version():
    return (run([find_rke2(), "--version"]).out.splitlines() or ["unknown version"])[0]


def install_rke2():
    if find_rke2():
        log.log(OK, "Already installed: %s", rke2_version())
        if OPTIONS.rke2_version or OPTIONS.channel:
            log.warning("--rke2-version and --channel do not change an installed RKE2")
        return
    settings = []
    if OPTIONS.rke2_version:
        settings.append("INSTALL_RKE2_VERSION=" + OPTIONS.rke2_version)
    if OPTIONS.channel:
        settings.append("INSTALL_RKE2_CHANNEL=" + OPTIONS.channel)
    if OPTIONS.dry_run:
        log.info("Would install RKE2 from %s %s", INSTALLER_URL, " ".join(settings))
        return
    log.info("Downloading and installing RKE2 (this can take a few minutes)")
    script = os.path.join(TEMP_DIR, "rke2-install.sh")
    must_run(["curl", "-fsSL", INSTALLER_URL, "-o", script], "Could not download the installer")
    must_run(["env"] + settings + ["sh", script], "RKE2 installation failed", root=True)
    if not find_rke2():
        raise SetupError("RKE2 was not installed")
    log.log(OK, "Installed %s", rke2_version())


def server_config():
    # The kubeconfig gives full access to the cluster, so only root may read it
    lines = ['write-kubeconfig-mode: "0600"', "disable-cloud-controller: true"]
    # Only present where systemd-resolved is in use
    if os.path.isfile(RESOLV_CONF):
        lines.append("resolv-conf: " + RESOLV_CONF)
    lines.append("tls-san:")
    lines += ['  - "{0}"'.format(san) for san in STATE["sans"]]
    lines += [
        "debug: true",
        "kube-controller-manager-arg:",
        "  - node-cidr-mask-size=23",
        # RKE2 reads this at startup; without it, it lowers the limit from set-limits.py
        "kube-proxy-arg:",
        "  - conntrack-min=1048576",
        "kubelet-arg:",
        "  - --config={0}/kubelet.yaml".format(CONFIG_DIR),
        "disable:",
        "  - rke2-traefik",
    ]
    return "\n".join(lines) + "\n"


def write_config():
    kubelet = write_root_file(CONFIG_DIR + "/kubelet.yaml", KUBELET_CONFIG)
    server = write_root_file(CONFIG_DIR + "/config.yaml", server_config())
    STATE["restart"] = kubelet or server
    # RKE2 applies changes to these manifests by itself, without a restart
    manifests = DATA_DIR + "/server/manifests"
    write_root_file(manifests + "/rke2-coredns-config.yaml", COREDNS_CONFIG)
    write_root_file(manifests + "/rke2-canal-config.yaml", CANAL_CONFIG)


def wait_for(message, timeout, check):
    """Poll until check() returns True. Stop early if it returns None."""
    live = sys.stdout.isatty() and not OPTIONS.quiet and not OPTIONS.verbose
    if not live:
        log.info(message)
    started = time.time()
    while True:
        state = check()
        waited = int(time.time() - started)
        if state or state is None or waited >= timeout:
            break
        if live:
            sys.stdout.write("\r{0} {1} ({2}s) ".format("|/-\\"[waited % 4], message, waited))
            sys.stdout.flush()
        time.sleep(1)
    if live:
        sys.stdout.write("\r\033[K")
        sys.stdout.flush()
    return bool(state)


def server_started():
    """Return True when running, None when it keeps crashing, and False while starting."""
    if is_active("rke2-server"):
        return True
    restarts = run(["systemctl", "show", "-p", "NRestarts", "rke2-server"]).out.strip()
    count = restarts.partition("=")[2]
    return None if count.isdigit() and int(count) >= 5 else False


def node_ready():
    command = [KUBECTL, "--kubeconfig", CONFIG_DIR + "/rke2.yaml", "get", "nodes", "--no-headers"]
    return re.search(r"\sReady\s", run(command, root=True).out) is not None


def show_server_errors():
    journal = ["journalctl", "-u", "rke2-server", "--no-pager", "-o", "cat", "-n", "500"]
    lines = run(journal, root=True).out.splitlines()
    log.error("Last errors from rke2-server:")
    log_lines(
        logging.ERROR, "\n".join([x for x in lines if re.search("level=(error|fatal)", x)][-5:])
    )


def start_rke2():
    active = is_active("rke2-server")
    if OPTIONS.dry_run:
        if not active:
            log.info("Would enable and start rke2-server")
        elif STATE["restart"]:
            log.info("Would restart rke2-server to apply the new configuration")
        else:
            log.log(OK, "rke2-server is already running with this configuration")
        return
    must_run(["systemctl", "enable", "rke2-server"], "Could not enable rke2-server", root=True)
    if active and not STATE["restart"]:
        log.log(OK, "rke2-server is already running with this configuration")
    elif active and not confirm("Restart rke2-server now to apply the new configuration?", True):
        log.warning("Restart rke2-server yourself to apply the new configuration")
    else:
        # 'restart' also starts a stopped service
        command = ["systemctl", "restart", "--no-block", "rke2-server"]
        must_run(command, "Could not start rke2-server", root=True)
        time.sleep(2)  # let systemd leave the old 'active' state
        message = "Waiting for rke2-server (the first start takes a few minutes)"
        if not wait_for(message, START_TIMEOUT, server_started):
            show_server_errors()
            raise SetupError("rke2-server did not start")
        log.log(OK, "rke2-server is enabled and running")

    if wait_for("Waiting for the node to be Ready", READY_TIMEOUT, node_ready):
        log.log(OK, "Node is Ready")
    else:
        log.warning("The node is not Ready yet; check it with 'kubectl get nodes'")


def setup_kubeconfig():
    target = os.path.join(home(), ".kube", "config")
    if OPTIONS.dry_run:
        log.info("Would copy the cluster's admin kubeconfig to %s", target)
        return
    text = read_file(CONFIG_DIR + "/rke2.yaml")
    if text is None:
        raise SetupError("Could not read {0}/rke2.yaml".format(CONFIG_DIR))
    old = read_file(target)
    if old == text:
        log.log(OK, "%s is up to date", target)
        return
    if old is None:
        os.makedirs(os.path.dirname(target), exist_ok=True)
    else:
        backup = "{0}.bak-{1}".format(target, STAMP)
        shutil.copy2(target, backup)
        log.info("Backed up %s to %s", target, backup)
    # Private from the start, as it gives full access to the cluster
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as config:
        config.write(to_bytes(text))
    os.chmod(target, 0o600)
    log.log(OK, "Wrote %s", target)


def save_snapshot():
    if OPTIONS.dry_run:
        log.info("Would save an etcd snapshot")
    elif run([find_rke2(), "etcd-snapshot", "save"], root=True).ok:
        log.log(OK, "Snapshot saved in %s/server/db/snapshots", DATA_DIR)
    else:
        log.warning("Could not save an etcd snapshot")


def show_summary():
    log.log(STEP, "Summary")
    if OPTIONS.dry_run:
        log.log(OK, "Dry run finished; nothing was changed")
        return
    if WARNINGS:
        log.info("Setup finished with %d warning(s)", len(WARNINGS))
    else:
        log.log(OK, "RKE2 is ready")
    rows = [
        ("Version", rke2_version()),
        ("TLS SANs", ", ".join(STATE["sans"])),
        ("Kubeconfig", os.path.join(home(), ".kube", "config")),
        ("Log", OPTIONS.log_file or "none"),
    ]
    if not shutil.which("kubectl"):
        rows.append(("Add kubectl", 'export PATH="$PATH:{0}/bin"'.format(DATA_DIR)))
    rows += [
        ("Nodes", "kubectl get nodes -o wide"),
        ("Status", "sudo systemctl status rke2-server"),
        ("Follow logs", "sudo journalctl -u rke2-server -f"),
        ("Join token", "sudo cat {0}/server/node-token".format(DATA_DIR)),
    ]
    for name, value in rows:
        log.info("%-12s %s", name, value)


# ------------------------------------------------------------------------------
# Main
# ------------------------------------------------------------------------------
def parse_args():
    parser = new_parser(
        "Install and configure a single RKE2 server node.",
        "The loopback names, all of this machine's IP addresses and any TLS SANs already in\n"
        "{0}/config.yaml are always included.\n\n"
        "example:\n  curl -fsSL {1}/rke2.py | python3 - --tls-san 203.0.113.10".format(
            CONFIG_DIR, BASE_URL
        ),
    )
    parser.add_argument(
        "--tls-san",
        action="append",
        type=san_list,
        default=[],
        metavar="LIST",
        help="extra IPs or hostnames for the API server certificate, separated by commas; "
        "can be repeated, and skips the question",
    )
    release = parser.add_mutually_exclusive_group()
    release.add_argument("--channel", help="RKE2 release channel to install (default: stable)")
    release.add_argument("--rke2-version", metavar="VERSION", help="exact RKE2 version to install")
    parser.add_argument("--skip-limits", action="store_true", help="do not run set-limits.py")
    parser.parse_args(namespace=OPTIONS)


def main():
    parse_args()
    setup_logging("rke2-setup")
    show_system()
    steps = [
        ("Checking the system", check_system),
        ("Choosing API server addresses (TLS SANs)", choose_sans),
        ("Raising system limits", set_limits),
        ("Installing RKE2", install_rke2),
        ("Writing configuration", write_config),
        ("Starting RKE2", start_rke2),
        ("Setting up kubectl access", setup_kubeconfig),
        ("Saving an etcd snapshot", save_snapshot),
    ]
    if needs_kernel_modules():
        steps.insert(2, ("Installing kernel modules", install_kernel_modules))
    if OPTIONS.skip_limits:
        steps = [step for step in steps if step[1] is not set_limits]
    run_steps(steps)
    show_summary()


# Called last so that a partially downloaded script never runs
if __name__ == "__main__":
    start(main)

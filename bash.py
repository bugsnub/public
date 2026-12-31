#!/usr/bin/env python3
"""Set up a Linux shell: CLI tools, bash and fzf.

Safe to re-run: files are backed up before they change, and the ~/.bashrc
block is replaced rather than appended again.

Needs Python 3.7 or later, and only the standard library. See README.md for usage.
"""

import argparse
import collections
import difflib
import getpass
import json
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

BLOCK_BEGIN = "# >>> bash-setup >>>"
BLOCK_END = "# <<< bash-setup <<<"

PREREQUISITES = ["bash", "curl", "git", "gzip", "less", "tar", "unzip", "vim"]
ESSENTIAL_TOOLS = (
    "argocd cosign crane dyff fzf gh grype helm helmfile jq k9s kind krew "
    "kubecolor kubectl kustomize rclone rg sofka syft task trivy yq"
).split()
EXTRA_TOOLS = (
    "alloy claude cmctl clusterctl docker-compose eksctl fd flux hey k3d k3s "
    "kube-linter kubecm ktop popeye sops stern terraform terragrunt xq"
).split()
# Published for x86_64 only
ESSENTIAL_TOOLS_X86 = ["jg"]
EXTRA_TOOLS_X86 = ["replicated", "vagrant"]

# Package manager, and how it installs and removes packages
PACKAGE_MANAGERS = (
    ("apt-get", ["install", "-y"], ["purge", "-y"]),
    ("dnf", ["install", "-y"], ["remove", "-y"]),
    ("yum", ["install", "-y"], ["remove", "-y"]),
    ("apk", ["add"], ["del"]),
)

FZF_CONFIG = """\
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
"""

BASHRC_BLOCK = """\
# Managed by bash.py. Changes inside this block are lost on the next run.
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
"""

# The Tailscale key is held in memory only: never logged, saved or passed as an argument
STATE = {"tailscale_key": ""}


# ------------------------------------------------------------------------------
# Shared helpers: keep this section identical in every script. Each script is
# downloaded on its own, so they cannot import a common module. The syntax must
# also stay readable for Python 2.7, or it cannot show that it is unsupported.
# ------------------------------------------------------------------------------
VERSION = "v1.0.0"
BASE_URL = "https://raw.githubusercontent.com/bugsnub/public/" + VERSION
# The current and the previous release of each distribution (LTS only for Ubuntu)
SUPPORTED = {
    "ubuntu": ("26.04", "24.04"),
    "rocky": ("10", "9"),
    "alpine": ("3.25", "3.24"),
    "amzn": ("2023", "2"),
}
SUPPORTED_NAMES = (
    "Ubuntu 26.04 and 24.04, Rocky Linux 10 and 9, Alpine 3.25 and 3.24, "
    "and Amazon Linux 2023 and 2"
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
    if sys.version_info < (3, 7):
        refuse("This script needs Python 3.7 or later, not " + platform.python_version())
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
# Packages
# ------------------------------------------------------------------------------
def package_command(action, packages):
    """Return the command that installs or removes packages, or None."""
    for name, install, remove in PACKAGE_MANAGERS:
        if shutil.which(name):
            command = [name] + (install if action == "install" else remove) + packages
            return ["env", "DEBIAN_FRONTEND=noninteractive"] + command
    return None


def install_prerequisites():
    missing = [name for name in PREREQUISITES if not shutil.which(name)]
    if not missing:
        log.log(OK, "All prerequisites are present")
        return
    if OPTIONS.dry_run:
        log.info("Would install: %s", " ".join(missing))
        return
    log.info("Installing: %s", " ".join(missing))
    if shutil.which("apt-get"):
        run(["apt-get", "update"], root=True)
    command = package_command("install", missing)
    installed = command is not None and run(command, root=True).ok
    for name in ("bash", "curl", "git", "tar"):
        if not shutil.which(name):
            raise SetupError("'{0}' is required and could not be installed".format(name))
    if installed:
        log.log(OK, "Prerequisites installed")
    else:
        log.warning("Some prerequisites could not be installed: %s", " ".join(missing))


def install_tools():
    tools = list(ESSENTIAL_TOOLS)
    if OPTIONS.all_tools:
        tools += EXTRA_TOOLS
    if platform.machine() == "x86_64":
        tools += ESSENTIAL_TOOLS_X86 + (EXTRA_TOOLS_X86 if OPTIONS.all_tools else [])
    folder = OPTIONS.bin_dir
    if OPTIONS.dry_run:
        log.info("Would install arkade and %d tools to %s:", len(tools), folder)
        log_lines(logging.INFO, " ".join(tools))
        return

    log.info("Installing arkade to %s", folder)
    script = os.path.join(TEMP_DIR, "arkade.sh")
    download = ["curl", "-fsSL", "https://get.arkade.dev", "-o", script]
    must_run(download, "Could not download the arkade installer")
    must_run(["mkdir", "-p", folder], "Could not create " + folder, root=True)
    must_run(["sh", script, "--bin-dir", folder], "arkade installation failed", root=True)
    arkade = os.path.join(folder, "arkade")
    if not os.access(arkade, os.X_OK):
        raise SetupError("arkade was not installed to " + folder)

    log.info("Downloading %d tools to %s (this can take a few minutes)", len(tools), folder)
    command = [arkade, "get"] + tools
    command += ["--path=" + folder, "--arch=" + platform.machine()]
    if sys.stdout.isatty() and not OPTIONS.quiet:
        # Let arkade draw its live progress display
        with open(os.devnull) as nothing:
            command = as_root(command + ["--progress=true"])
            complete = subprocess.call(command, stdin=nothing) == 0
    else:
        complete = run(command + ["--progress=false"], root=True).ok
    missing = [name for name in tools if not os.access(os.path.join(folder, name), os.X_OK)]
    if missing:
        log.warning("Not installed: %s", " ".join(missing))
    if complete:
        log.log(OK, "%d of %d tools available", len(tools) - len(missing), len(tools))
    else:
        log.warning("arkade reported a failed download; re-run to retry")


# ------------------------------------------------------------------------------
# Docker
# ------------------------------------------------------------------------------
def install_docker_engine():
    release = os_release()
    # get.docker.com supports neither Amazon Linux nor Alpine; both ship a package
    if release.get("ID") == "amzn" and release.get("VERSION_ID") == "2":
        return run(["amazon-linux-extras", "install", "-y", "docker"], root=True).ok
    if release.get("ID") in ("amzn", "alpine"):
        return run(package_command("install", ["docker"]), root=True).ok
    script = os.path.join(TEMP_DIR, "docker.sh")
    return (
        run(["curl", "-fsSL", "https://get.docker.com", "-o", script]).ok
        and run(["sh", script], root=True).ok
    )


def enable_service(name):
    """Start a service now and at boot, with systemd or OpenRC."""
    if shutil.which("systemctl"):
        started = run(["systemctl", "enable", "--now", name], root=True).ok
    elif shutil.which("rc-update"):
        added = run(["rc-update", "add", name, "default"], root=True).ok
        started = run(["rc-service", name, "start"], root=True).ok and added
    else:
        started = False
    if started:
        log.log(OK, "The %s service is enabled and running", name)
    else:
        log.warning("Could not start the %s service", name)


def install_docker():
    if shutil.which("docker"):
        log.log(OK, "Already installed: %s", run(["docker", "--version"]).out.strip())
    elif OPTIONS.dry_run:
        log.info("Would install Docker Engine")
    else:
        log.info("Installing Docker Engine (this can take a few minutes)")
        if not install_docker_engine() or not shutil.which("docker"):
            log.warning("Docker could not be installed")
            return
        log.log(OK, "Installed %s", run(["docker", "--version"]).out.strip())

    user = run(["id", "-un"]).out.strip()
    if OPTIONS.dry_run:
        log.info("Would start the Docker service")
        if os.geteuid() != 0:
            log.info("Would add %s to the docker group", user)
        return
    enable_service("docker")
    add_to_group = ["usermod", "--append", "--groups", "docker", user]
    if os_release().get("ID") == "alpine":  # it has no usermod
        add_to_group = ["addgroup", user, "docker"]
    if os.geteuid() == 0:
        log.info("Running as root; no docker group change is needed")
    elif "docker" in run(["id", "-nG", user]).out.split():
        log.log(OK, "%s is already in the docker group", user)
    elif run(add_to_group, root=True).ok:
        log.log(OK, "Added %s to the docker group", user)
        log.info("Log out and back in to use docker without sudo")
    else:
        log.warning("Could not add %s to the docker group", user)


# ------------------------------------------------------------------------------
# Tailscale
# ------------------------------------------------------------------------------
def tailscale_connected():
    if not shutil.which("tailscale"):
        return False
    try:
        status = json.loads(run(["tailscale", "status", "--json"], private=True).out)
    except ValueError:
        return False
    return status.get("BackendState") == "Running"


def get_tailscale_key():
    """Get the key before the long steps, so that the rest needs no attention."""
    if OPTIONS.dry_run or tailscale_connected():
        return
    key = ""
    if OPTIONS.tailscale_key_file:
        key = read_file(OPTIONS.tailscale_key_file)
        if key is None:
            raise SetupError("Could not read " + OPTIONS.tailscale_key_file)
    elif can_ask():
        key = getpass.getpass("\n  Tailscale auth key (input is hidden, press Enter to skip): ")
    STATE["tailscale_key"] = "".join(key.split())
    if STATE["tailscale_key"]:
        log.log(OK, "Tailscale auth key received")
    else:
        log.warning("No Tailscale auth key; Tailscale will be skipped")


def remove_tailscale():
    """Remove an existing package and its state, so the machine registers afresh."""
    log.info("Removing the existing Tailscale installation and its state")
    command = package_command("remove", ["tailscale"])
    if command:
        run(command, root=True)
    run(["rm", "-rf", "/var/lib/tailscale"], root=True)


def install_tailscale():
    if tailscale_connected():
        log.log(OK, "Tailscale is already connected; leaving it unchanged")
        return
    if OPTIONS.dry_run:
        log.info("Would install Tailscale and connect it with your auth key")
        return
    key = STATE["tailscale_key"]
    if not key:
        log.info("Skipped: no auth key")
        return
    if shutil.which("tailscale") or os.path.isdir("/var/lib/tailscale"):
        remove_tailscale()

    log.info("Installing the Tailscale package")
    script = os.path.join(TEMP_DIR, "tailscale.sh")
    if (
        not run(["curl", "-fsSL", "https://tailscale.com/install.sh", "-o", script]).ok
        or not run(["sh", script], root=True).ok
        or not shutil.which("tailscale")
    ):
        log.warning("Tailscale could not be installed")
        return
    log.log(OK, "Tailscale installed")
    # Alpine names the service after the package
    enable_service("tailscaled" if shutil.which("systemctl") else "tailscale")

    # The key goes through a pipe: as an argument it would be visible in 'ps'
    log.info("Connecting to Tailscale")
    command = ["tailscale", "up", "--auth-key=file:/dev/stdin", "--timeout=60s"]
    result = run(command, root=True, stdin=key, private=True)
    log_lines(logging.DEBUG, (result.out + result.err).replace(key, "[hidden]"))
    if not result.ok:
        log.warning("Could not connect to Tailscale; check that the auth key is valid")
        return
    log.log(OK, "Connected with address %s", run(["tailscale", "ip", "-4"]).out.strip())
    if not run(["tailscale", "set", "--ssh=false"], root=True).ok:
        log.warning("Could not turn off Tailscale SSH")
    if not run(["tailscale", "set", "--auto-update"], root=True).ok:
        log.warning("Could not turn on Tailscale auto-update")


# ------------------------------------------------------------------------------
# Shell
# ------------------------------------------------------------------------------
def write_user_file(path, text):
    """Write a file in place, so that symlinks and permissions are kept."""
    if not needs_change(path, text) or OPTIONS.dry_run:
        return
    if os.path.exists(path):
        backup = "{0}.bak-{1}".format(path, STAMP)
        shutil.copy2(path, backup)
        log.info("Backed up %s to %s", path, backup)
    with open(path, "wb") as target:
        target.write(to_bytes(text))
    log.log(OK, "Wrote %s", path)


def new_bashrc(old):
    """Replace the block managed by this script, keeping everything else."""
    lines = old.splitlines()
    if BLOCK_BEGIN in lines and BLOCK_END not in lines:
        problem = "~/.bashrc has '{0}' without '{1}'; fix it and re-run"
        raise SetupError(problem.format(BLOCK_BEGIN, BLOCK_END))
    kept, inside = [], False
    for line in lines:
        if line == BLOCK_BEGIN:
            inside = True
        if not inside:
            kept.append(line)
        if line == BLOCK_END:
            inside = False
    return "\n".join(kept + [BLOCK_BEGIN, BASHRC_BLOCK + BLOCK_END]) + "\n"


def configure_shell():
    write_user_file(os.path.join(home(), ".fzfrc"), FZF_CONFIG)
    bashrc = os.path.join(home(), ".bashrc")
    old = read_file(bashrc)
    if old is None and os.path.exists(bashrc):
        raise SetupError("Could not read " + bashrc)
    text = new_bashrc(old or "")
    if shutil.which("bash") and not run(["bash", "-n"], stdin=text).ok:
        raise SetupError("The new .bashrc would not be valid; {0} was left alone".format(bashrc))
    write_user_file(bashrc, text)


# ------------------------------------------------------------------------------
# Main
# ------------------------------------------------------------------------------
def parse_args():
    parser = new_parser(
        "Set up a Linux shell: CLI tools, bash and fzf.",
        "Prerequisites and the bash and fzf configuration are always applied. Without any\n"
        "install option, you are asked what else to install.\n\n"
        "example:\n  curl -fsSL {0}/bash.py | python3 - --tools --docker".format(BASE_URL),
    )
    parser.add_argument("--tools", action="store_true", help="install the essential CLI tools")
    parser.add_argument(
        "--all-tools", action="store_true", help="install the essential and the extra CLI tools"
    )
    parser.add_argument(
        "--docker",
        action="store_true",
        help="install Docker Engine and add the current user to the docker group",
    )
    parser.add_argument(
        "--tailscale", action="store_true", help="install Tailscale and connect with an auth key"
    )
    parser.add_argument(
        "--tailscale-key-file",
        metavar="PATH",
        help="read the Tailscale auth key from this file instead of asking; implies --tailscale",
    )
    parser.add_argument(
        "--full", action="store_true", help="install all CLI tools, Docker and Tailscale"
    )
    parser.add_argument(
        "--bin-dir",
        metavar="PATH",
        default=os.environ.get("BIN_DIR") or "/usr/bin",
        help="where to install the CLI tools (default: /usr/bin)",
    )
    parser.parse_args(namespace=OPTIONS)
    if OPTIONS.full:
        OPTIONS.all_tools = OPTIONS.docker = OPTIONS.tailscale = True
    OPTIONS.tools = OPTIONS.tools or OPTIONS.all_tools
    OPTIONS.tailscale = OPTIONS.tailscale or bool(OPTIONS.tailscale_key_file)
    OPTIONS.bin_dir = os.path.abspath(OPTIONS.bin_dir)


def choose_components():
    if OPTIONS.tools or OPTIONS.docker or OPTIONS.tailscale or not can_ask():
        return
    log.info("This sets up bash and fzf. Choose what else to install:")
    OPTIONS.tools = confirm("Install the essential CLI tools (kubectl, helm, jq...)?", False)
    if OPTIONS.tools:
        OPTIONS.all_tools = confirm("Also install the extra CLI tools (terraform, k3s...)?", False)
    OPTIONS.docker = confirm("Install Docker?", False)
    OPTIONS.tailscale = confirm("Install Tailscale? You need an auth key.", False)


def main():
    parse_args()
    setup_logging("bash-setup")
    show_system()
    user = os.environ.get("SUDO_USER", "root")
    if os.geteuid() == 0 and user != "root":
        log.warning("Running under sudo: this configures %s, not %s's home", home(), user)
    choose_components()
    get_root_access()

    steps = [("Installing prerequisites", install_prerequisites)]
    if OPTIONS.tools:
        steps.append(("Installing CLI tools", install_tools))
    if OPTIONS.docker:
        steps.append(("Installing Docker", install_docker))
    if OPTIONS.tailscale:
        get_tailscale_key()
        steps.append(("Installing Tailscale", install_tailscale))
    steps.append(("Configuring bash and fzf", configure_shell))
    run_steps(steps)

    log.log(STEP, "Summary")
    if OPTIONS.dry_run:
        log.log(OK, "Dry run finished; nothing was changed")
        return
    if WARNINGS:
        log.info("Setup finished with %d warning(s)", len(WARNINGS))
    else:
        log.log(OK, "Setup complete")
    log.info("Log: %s", OPTIONS.log_file or "none")
    log.info("Next step: exec bash")


# Called last so that a partially downloaded script never runs
if __name__ == "__main__":
    start(main)

"""Tests that need nothing but Python and Linux. They change no system files."""

import argparse
import glob
import importlib.util
import os
import pty
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = ("set-limits.py", "tools.py", "rke2.py")


def load(filename):
    name = "script_" + re.sub(r"\W", "_", filename)
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.OPTIONS.__dict__.update(quiet=False, verbose=False, no_color=True)
    module.log.addHandler(module.logging.NullHandler())
    module.log.propagate = False
    return module


def source(filename):
    with open(os.path.join(ROOT, filename)) as script:
        return script.read()


class Shared(unittest.TestCase):
    def test_helpers_are_identical(self):
        pattern = r"# Shared helpers: keep.*?\ndef start\(.*?\n\n\n"
        sections = {re.search(pattern, source(name), re.DOTALL).group() for name in SCRIPTS}
        self.assertEqual(len(sections), 1)

    def test_readme_uses_one_released_version(self):
        refs = re.findall(r"githubusercontent\.com/bugsnub/scripts/([^/]+)/", source("README.md"))
        self.assertEqual(len(set(refs)), 1)
        self.assertRegex(refs[0], r"^v\d+\.\d+\.\d+$")

    def refused(self, **changes):
        module = load("set-limits.py")
        with mock.patch.multiple(module, **changes), mock.patch.object(sys, "stderr") as stderr:
            with self.assertRaises(SystemExit) as stopped:
                module.start(lambda: self.fail("the script must not run"))
        self.assertEqual(stopped.exception.code, 1)
        return stderr.write.call_args[0][0]

    def test_other_systems_are_refused(self):
        for system, name in (("Darwin", "macOS"), ("Windows", "Windows")):
            fake = mock.Mock(system=lambda system=system: system)
            self.assertIn("only runs on Linux, not on " + name, self.refused(platform=fake))

    def test_other_distributions_are_refused(self):
        others = (
            "debian 13",
            "ubuntu 22.04",
            "rocky 8.10",
            "ol 8.10",
            "ol 10.1",
            "amzn 2",
            "alpine 3.25",
            " ",
        )
        for name, version in (other.split(" ") for other in others):
            release = {"ID": name, "VERSION_ID": version, "PRETTY_NAME": "Other"}
            message = self.refused(os_release=lambda release=release: release)
            self.assertIn("not Other", message)

    def test_secrets_are_hidden(self):
        module = load("rke2.py")
        with self.assertLogs(module.log, "DEBUG") as logs:
            module.log_lines(module.logging.INFO, "token: abc123\nagent-token: 'x1'\nport: 9345")
        text = "\n".join(logs.output)
        self.assertNotIn("abc123", text)
        self.assertNotIn("x1", text)
        self.assertIn("9345", text)


class Limits(unittest.TestCase):
    def test_higher_values_are_kept(self):
        module = load("set-limits.py")
        with tempfile.TemporaryDirectory() as folder:
            os.makedirs(os.path.join(folder, "fs"))
            current = {
                "fs/file-max": "9223372036854775807",
                "fs/nr_open": "1024",
                "rmem": "1\t2\t3",
            }
            for name, value in current.items():
                with open(os.path.join(folder, name), "w") as setting:
                    setting.write(value + "\n")
            settings = (
                ("min", "fs.file-max", "2097152"),
                ("min", "fs.nr_open", "2097152"),
                ("set", "rmem", "4 5 6"),
                ("min", "missing", "7"),
            )
            as_user = mock.patch.object(module, "as_root", list)
            with mock.patch.object(module, "PROC_SYS", folder), as_user:
                values = module.apply_settings(settings)
                self.assertEqual(module.kernel_get("rmem"), "4 5 6")
                self.assertEqual(module.kernel_get("fs.nr_open"), "2097152")
        self.assertEqual(list(values.values()), ["9223372036854775807", "2097152", "4 5 6", "7"])

    def test_reserved_ports_are_added(self):
        module = load("set-limits.py")
        ports = module.RESERVED_PORTS
        self.assertEqual(module.merge_ports("", ports), ports)
        self.assertEqual(module.merge_ports(ports, ports), ports)
        self.assertEqual(module.merge_ports("8080,30-31,32", "8081,31-40"), "30-40,8080-8081")
        key = "net.ipv4.ip_local_reserved_ports"
        with mock.patch.object(module, "kernel_get", lambda _: "8080"):
            with mock.patch.object(module, "kernel_set", lambda _, value: True):
                values = module.apply_settings((("add", key, "6443"),))
        self.assertEqual(values, {key: "6443,8080"})

    def test_later_files_that_win_are_reported(self):
        module = load("set-limits.py")
        with tempfile.TemporaryDirectory() as folder:
            with open(os.path.join(folder, "99-zz.conf"), "w") as override:
                override.write("# note = 1\nfs/inotify/x=128\nother = 5\n")
            ours = {os.path.join(folder, "98-inotify.conf"): {"fs.inotify.x": "8192", "other": "5"}}
            with mock.patch.object(module, "SYSCTL_DIR", folder):
                with self.assertLogs(module.log, "WARNING") as logs:
                    module.check_overrides(ours)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("99-zz.conf has a different fs.inotify.x", logs.output[0])


class Tools(unittest.TestCase):
    def test_only_the_managed_block_is_replaced(self):
        module = load("tools.py")
        first = module.new_bashrc("alias a=b\n")
        self.assertTrue(first.startswith("alias a=b\n"))
        self.assertEqual(module.new_bashrc(first), first)
        changed = module.new_bashrc(first.replace("## fzf ##", "## old ##") + "alias c=d\n")
        self.assertEqual(changed.count(module.BLOCK_BEGIN), 1)
        self.assertNotIn("## old ##", changed)
        self.assertIn("alias c=d\n", changed)
        with self.assertRaises(module.SetupError):
            module.new_bashrc(module.BLOCK_BEGIN + "\n")

    def test_undecodable_bytes_survive(self):
        module = load("tools.py")
        self.assertEqual(module.to_bytes(module.to_text(b"caf\xe9 \xc3\xa9")), b"caf\xe9 \xc3\xa9")


class Rke2(unittest.TestCase):
    def test_tls_sans(self):
        module = load("rke2.py")
        good = ["10.0.0.1", "::1", "2001:db8::1", "localhost", "k8s.example.com", "*.example.com"]
        self.assertEqual(module.san_list(",".join(good)), good)
        for bad in ("10.0.0.256", "10.0.0", "a:b", "-a.com", "a b!", 'x"', "a..b"):
            with self.assertRaises(argparse.ArgumentTypeError):
                module.san_list(bad)

    def test_all_stable_host_addresses_are_found(self):
        lines = (
            "2: eth0    inet 192.168.0.6/24 brd 192.168.0.255 scope global dynamic eth0",
            "2: eth0    inet6 2001:db8::6/64 scope global dynamic mngtmpaddr noprefixroute",
            "2: eth0    inet6 2001:db8::bad/64 scope global temporary dynamic",
            "2: eth0    inet6 2001:db8::01d/64 scope global deprecated dynamic mngtmpaddr",
            "3: tailscale0    inet 100.76.147.38/32 scope global tailscale0",
            "3: tailscale0    inet6 fd7a:115c:a1e0::1/128 scope global",
            "4: docker0    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0",
            "5: br-0a1b2c    inet 172.18.0.1/16 brd 172.18.255.255 scope global br-0a1b2c",
            "6: ppp0    inet 10.8.0.2 peer 10.8.0.1/32 scope global ppp0",
            "7: flannel.1    inet 10.42.0.0/32 scope global flannel.1",
            "8: cni0    inet 10.42.0.1/24 brd 10.42.0.255 scope global cni0",
        )
        module = load("rke2.py")
        module.run = lambda *args, **kwargs: module.Result(True, "\n".join(lines), "")
        found = module.host_addresses()
        self.assertEqual(
            found,
            ["192.168.0.6", "2001:db8::6", "100.76.147.38", "fd7a:115c:a1e0::1"]
            + ["172.17.0.1", "172.18.0.1", "10.8.0.2"],
        )
        self.assertTrue(all(map(module.valid_san, found)))

    def test_configured_sans_are_read_back(self):
        module = load("rke2.py")
        module.STATE["sans"] = ["127.0.0.1", "::1", "k8s.example.com"]
        with mock.patch.object(module, "read_file", lambda path: module.server_config()):
            self.assertEqual(module.configured_sans(), module.STATE["sans"])

    def test_kernel_modules_match_the_running_kernel(self):
        module = load("rke2.py")
        for system, expected in (("rocky 10.1", True), ("rocky 9.9", False), ("ol 9.9", False)):
            name, version = system.split()
            release = {"ID": name, "VERSION_ID": version}
            with mock.patch.object(module, "os_release", lambda release=release: release):
                self.assertEqual(module.needs_kernel_modules(), expected)

        # Neither installed nor available for this kernel: install the latest and stop
        commands = []

        def run(command, **_):
            commands.append(command)
            return module.Result(command[-1] == "kernel-modules-extra", "", "")

        with mock.patch.object(module, "run", run):
            with self.assertRaisesRegex(module.SetupError, "reboot"):
                module.install_kernel_modules()
        package = "kernel-modules-extra-" + module.platform.release()
        self.assertEqual(commands[0], ["rpm", "-q", package])
        self.assertEqual(commands[-2][-1], package)

    def test_limits_come_from_the_same_version(self):
        self.assertIn('BASE_URL + "/set-limits.py"', source("rke2.py"))


class Prompt(unittest.TestCase):
    """Run a script as people do, piped into Python with a terminal to answer on."""

    def answer(self, reply):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        child, terminal = pty.fork()
        if child == 0:
            os.environ["HOME"] = folder.name  # for the log
            script = os.path.join(ROOT, "set-limits.py")
            os.execvp("sh", ["sh", "-c", 'cat "$1" | "$0" -', sys.executable, script])
        shown = b""
        while True:
            try:
                data = os.read(terminal, 1024)
            except OSError:
                break
            if not data:
                break
            shown += data
            if b"[Y/n]" in shown and reply:
                os.write(terminal, reply)
                reply = b""
        status = os.waitpid(child, 0)[1]
        return os.WEXITSTATUS(status), shown.decode()

    def test_no_changes_nothing(self):
        before = glob.glob("/etc/sysctl.d/*")
        code, shown = self.answer(b"n\n")
        self.assertEqual(code, 0, shown)
        self.assertIn("Nothing was changed", shown)
        self.assertEqual(glob.glob("/etc/sysctl.d/*"), before)

    def test_ctrl_d_cancels(self):
        code, shown = self.answer(b"\x04")
        self.assertEqual(code, 130, shown)
        self.assertIn("Cancelled", shown)


class Options(unittest.TestCase):
    def test_help_and_version(self):
        for name in SCRIPTS:
            for option in ("--help", "--version"):
                command = [sys.executable, os.path.join(ROOT, name), option]
                self.assertEqual(subprocess.call(command, stdout=subprocess.DEVNULL), 0)


if __name__ == "__main__":
    unittest.main()

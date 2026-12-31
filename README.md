# Setup scripts

Python scripts for setting up Linux machines, each run with a single `curl` command.

| Script | What it does |
|---|---|
| [`tools.py`](#toolspy) | Installs CLI tools, Docker and Tailscale, and sets up bash and fzf |
| [`set-limits.py`](#set-limitspy) | Raises open file, inotify and kernel limits |
| [`rke2.py`](#rke2py) | Raises the limits, then installs a single-node RKE2 Kubernetes server |

## Requirements

The scripts need `curl`, Python 3.9 or later, and one of these systems:

| System | Versions | If Python 3 is missing |
|---|---|---|
| Ubuntu LTS | 26.04, 24.04 | `sudo apt-get update && sudo apt-get install -y python3` |
| Rocky Linux | 10, 9 | `sudo dnf install -y python3` |
| Amazon Linux | 2023 | `sudo dnf install -y python3` |
| Oracle Linux | 9 (including 9.9) | `sudo dnf install -y python3` |

On anything else, including macOS, Windows and Python 2, the scripts show a warning and exit without changing anything.

You also need root access: run the scripts as root, or as a user with `sudo` or `doas`.

## Common options

These work with every script:

| Option | What it does |
|---|---|
| `-n`, `--dry-run` | Shows what would change, and changes nothing |
| `-y`, `--yes` | Does not ask any questions |
| `-v`, `--verbose` | Also shows the commands that are run |
| `-q`, `--quiet` | Only shows warnings and errors |
| `--no-color` | Turns colours off (so does setting `NO_COLOR`) |
| `--log-file PATH` | Writes the log to this file |
| `--version` | Shows the version |
| `-h`, `--help` | Shows all options |

Options go after `python3 -`. Without a terminal, such as in cloud-init, no questions are asked.

The scripts can be run again safely. A file is saved as `<file>.bak-<date>-<time>` before it changes.

## tools.py

Installs tools on Linux, and sets up bash and fzf. It was called `bash.py` up to v1.0.2.

### Commands

Set up bash and fzf, and choose what else to install:

```bash
curl -fsSL https://raw.githubusercontent.com/bugsnub/scripts/v1.0.5/tools.py | python3 -
```

Set up bash and fzf only, without questions:

```bash
curl -fsSL https://raw.githubusercontent.com/bugsnub/scripts/v1.0.5/tools.py | python3 - --yes
```

Also install the essential CLI tools and Docker:

```bash
curl -fsSL https://raw.githubusercontent.com/bugsnub/scripts/v1.0.5/tools.py | python3 - --tools --docker
```

Install everything (asks for a Tailscale auth key):

```bash
curl -fsSL https://raw.githubusercontent.com/bugsnub/scripts/v1.0.5/tools.py | python3 - --full
```

### Options

| Option | What it does |
|---|---|
| `--tools` | Installs the essential CLI tools |
| `--all-tools` | Installs the essential and the extra CLI tools |
| `--docker` | Installs Docker Engine |
| `--tailscale` | Installs Tailscale and asks for an auth key |
| `--tailscale-key-file PATH` | Reads the auth key from a file instead; implies `--tailscale` |
| `--full` | Same as `--all-tools --docker --tailscale` |
| `--bin-dir PATH` | Installs the CLI tools here instead of `/usr/bin` |

### What it does

Every run:

1. Installs any of `bash`, `curl`, `git`, `gzip`, `less`, `tar`, `unzip` and `vim` that are missing.
2. Writes fzf settings to `~/.fzfrc`.
3. Adds a marked block to `~/.bashrc` that turns on fzf key bindings and adds krew's `bin` directory to `PATH`, where those are installed. The rest of `~/.bashrc` is kept.

fzf itself comes with the CLI tools.

With options:

- **Essential CLI tools:** installs [arkade](https://github.com/alexellis/arkade) and uses it to download argocd, crane, dyff, fzf, gh, helm, helmfile, jq, k9s, kubectl, kustomize, rclone, rg, syft, trivy, xq and yq. On x86_64 it adds jg.
- **Extra CLI tools:** alloy, claude, cmctl, clusterctl, cosign, docker-compose, eksctl, fd, flux, grype, hey, k3d, k3s, kind, krew, ktop, kube-linter, kubecm, kubecolor, popeye, sofka, sops, stern, task, terraform and terragrunt. On x86_64 it adds replicated and vagrant.
- **Docker:** installs Docker Engine if it is missing, starts the service, and adds your user to the `docker` group. Members of that group effectively have root access.
- **Tailscale:** installs Tailscale, connects with your auth key, turns Tailscale SSH off and turns automatic updates on. A machine that is already connected is left alone. If Tailscale is installed but not connected, it is removed with its saved state, so the machine registers as a new one.

Logs are saved in `~/.cache/tools-setup`. Run `exec bash` afterwards to load the new settings.

## set-limits.py

Raises the limits behind "too many open files" errors, and applies kernel settings suited to Kubernetes nodes.

### Commands

Show what would change, without changing anything:

```bash
curl -fsSL https://raw.githubusercontent.com/bugsnub/scripts/v1.0.5/set-limits.py | python3 - --dry-run
```

Raise the limits, after asking you to confirm:

```bash
curl -fsSL https://raw.githubusercontent.com/bugsnub/scripts/v1.0.5/set-limits.py | python3 -
```

Raise only the open file and inotify limits:

```bash
curl -fsSL https://raw.githubusercontent.com/bugsnub/scripts/v1.0.5/set-limits.py | python3 - --skip modules --skip bbr --skip network --skip bridge
```

### Options

| Option | What it does |
|---|---|
| `--skip GROUP` | Leaves out a group from the table below; can be repeated |
| `--restart` | Also restarts containerd, kubelet, journald and this node's kube-proxy, so they use the new file limits (systemd only) |
| `--disable-ipv6` | Also turns IPv6 off. This drops IPv6 connections, including an SSH session that uses IPv6 |

### What it does

Kernel settings take effect immediately and are saved for the next boot:

| Group | File | What it sets |
|---|---|---|
| `modules` | `/etc/modules-load.d/k8s.conf` | Loads `br_netfilter`, `overlay` and `nf_conntrack` |
| `bbr` | `/etc/sysctl.d/96-bbr.conf` | BBR congestion control with the `fq` queue |
| `network` | `/etc/sysctl.d/97-kubernetes-network.conf` | IP forwarding, network buffers and queues, connection tracking, ports reserved for RKE2 and NodePorts, swappiness 1, process, memory map and per-process file limits |
| `bridge` | `/etc/sysctl.d/97-kubernetes-bridge.conf` | Passes bridged traffic through iptables |
| `inotify` | `/etc/sysctl.d/98-inotify.conf` | 8192 inotify instances and 1048576 watches per user, and the system-wide file limit |
| `nofile` | `/etc/security/limits.d/99-nofile.conf` | 1048576 open files per login session |
| `nofile` | `/etc/systemd/system.conf.d/99-kubernetes-nofile.conf` | 1048576 open files for systemd services by default |
| `nofile` | `/etc/systemd/system/containerd.service.d/override-limitnofile.conf` | 1048576 open files for containerd |

- Limits that are already higher are kept. Settings that are not limits, such as swappiness and TCP buffer sizes, are set to the script's value.
- Outgoing connections can use ports 1024 to 65535, except those used by RKE2 and NodePorts (30000-32767). Services can still listen on these reserved ports, and any ports you already reserved are kept.
- On Ubuntu it adds `pam_limits.so` to the PAM session files if it is missing.
- `--disable-ipv6` writes `/etc/sysctl.d/99-disable-ipv6.conf`.
- It warns if a later file in `/etc/sysctl.d`, or `/etc/sysctl.conf`, sets a different value.

Log in again to get the new open file limit in your shell. Running services need a restart to get theirs. Run it on the host: containers cannot normally change these settings. Logs are saved in `~/.cache/limits-setup`.

## rke2.py

Raises the limits with [`set-limits.py`](#set-limitspy), then installs [RKE2](https://docs.rke2.io) and starts it as a single Kubernetes server node. Needs x86_64 or arm64. It stops if the machine is already an RKE2 agent or is running K3s.

If `firewalld` is running, as is common on Oracle Linux and Rocky Linux, turn it off first: it [conflicts with RKE2's networking](https://docs.rke2.io/known_issues#firewalld-conflicts-with-default-networking). The script does not change it.

### Commands

Install, and ask for extra API server addresses:

```bash
curl -fsSL https://raw.githubusercontent.com/bugsnub/scripts/v1.0.5/rke2.py | python3 -
```

Install without questions, using the default addresses:

```bash
curl -fsSL https://raw.githubusercontent.com/bugsnub/scripts/v1.0.5/rke2.py | python3 - --yes
```

Install with extra addresses, such as a public IP or DNS name you will use to reach the cluster:

```bash
curl -fsSL https://raw.githubusercontent.com/bugsnub/scripts/v1.0.5/rke2.py | python3 - --tls-san 203.0.113.10,k8s.example.com
```

### Options

| Option | What it does |
|---|---|
| `--tls-san LIST` | Adds IPs or hostnames to the API server certificate, separated by commas; can be repeated |
| `--channel NAME` | Installs from this RKE2 release channel instead of `stable` |
| `--rke2-version VERSION` | Installs this exact RKE2 version |
| `--skip-limits` | Does not run `set-limits.py` |

### What it does

1. Checks that the system is supported. On Rocky Linux 10 it also installs `kernel-modules-extra`, which [RKE2 needs there](https://docs.rke2.io/install/requirements). If that needs a newer kernel, it stops and asks you to reboot.
2. Chooses the names and addresses for the API server certificate: loopback, all of this machine's IPv4 and IPv6 addresses, any already configured, and the ones you add. A cloud VM's public IP is usually not on the machine itself, so add it with `--tls-san`.
3. Downloads the same version of [`set-limits.py`](#set-limitspy) and runs it, so the limits are in place before RKE2 starts. If it fails, you get a warning and the installation continues.
4. Installs RKE2 with the official installer. An installed version is not upgraded.
5. Writes the configuration in `/etc/rancher/rke2`:
   - up to 400 pods per node, with CPU, memory and disk reserved for the system
   - connection tracking limit of at least 1048576, which RKE2 would otherwise lower when it starts
   - the bundled Traefik ingress and the cloud controller turned off
   - debug logging on
   - CoreDNS service named `kube-dns`, and Calico packet marks that do not clash with Tailscale
6. Enables and starts `rke2-server`, then waits for the node to be ready. If it is already running and the main configuration changed, it asks before restarting it; with `--yes` it restarts without asking.
7. Copies the cluster's admin kubeconfig to `~/.kube/config`, replacing the file there after backing it up.
8. Saves an etcd snapshot.

Both kubeconfig files give full access to the cluster. Only root can read the original, `/etc/rancher/rke2/rke2.yaml`, and only you can read your copy. Other users on the machine need their own copy.

Logs are saved in `~/.cache/rke2-setup`. When it finishes, check the node with:

```bash
kubectl get nodes -o wide
```

If `kubectl` is not found, add the copy that comes with RKE2:

```bash
export PATH="$PATH:/var/lib/rancher/rke2/bin"
```

## Development

Run the tests for one system in a throwaway container:

```bash
docker run --rm -v "$PWD:/repo:ro" ubuntu:24.04 sh /repo/tests/run.sh
```

To release a new version, set `VERSION` in all three scripts, commit, then push a tag with the same name, such as `v1.0.1`. GitHub Actions then tests the scripts on every supported system and updates the commands in this file to the new tag.

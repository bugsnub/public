# Setup scripts

Scripts for setting up Linux machines, each run with a single `curl` command.

| Script | What it does | Runs on |
|---|---|---|
| [`bash.sh`](#bashsh) | Sets up bash and fzf; can install CLI tools, Docker and Tailscale | Linux |
| [`limits.sh`](#limitssh) | Raises open file, inotify and kernel limits | Linux, macOS |
| [`rke2.sh`](#rke2sh) | Raises the system limits, then installs a single-node RKE2 Kubernetes server | Linux with systemd |

All three scripts:

- need root access: run them as root, or as a user with `sudo` (`limits.sh` also accepts `doas`)
- can be run again safely, and back up a file as `<file>.bak-<date>-<time>` before changing it
- accept `--help`, and turn colours off when `NO_COLOR` is set

To read a script before running it:

```bash
curl -fsSL https://raw.githubusercontent.com/bugsnub/public/main/limits.sh | less
```

## bash.sh

Sets up a Linux shell. Extra tools are only installed when you ask for them.

### Commands

Set up bash and fzf only:

```bash
curl -fsSL https://raw.githubusercontent.com/bugsnub/public/main/bash.sh | bash
```

Also install the essential CLI tools:

```bash
curl -fsSL https://raw.githubusercontent.com/bugsnub/public/main/bash.sh | bash -s -- --tools
```

Also install Docker:

```bash
curl -fsSL https://raw.githubusercontent.com/bugsnub/public/main/bash.sh | bash -s -- --docker
```

Also install Tailscale (asks for an auth key):

```bash
curl -fsSL https://raw.githubusercontent.com/bugsnub/public/main/bash.sh | bash -s -- --tailscale
```

Install everything, including the extra CLI tools:

```bash
curl -fsSL https://raw.githubusercontent.com/bugsnub/public/main/bash.sh | bash -s -- --full
```

Options can be combined, for example `--tools --docker`. To install the CLI tools somewhere other than `/usr/bin`, set `BIN_DIR`:

```bash
curl -fsSL https://raw.githubusercontent.com/bugsnub/public/main/bash.sh | BIN_DIR=/usr/local/bin bash -s -- --tools
```

### What it does

Every run:

1. Installs any of `curl`, `git`, `gzip`, `less`, `tar`, `unzip` and `vim` that are missing, using the system package manager.
2. Writes fzf settings to `~/.fzfrc`.
3. Adds a marked block to `~/.bashrc` that turns on fzf key bindings and adds krew's `bin` directory to `PATH`, where those are installed. The rest of `~/.bashrc` is kept.

fzf itself comes with `--tools` or `--full`.

With options:

- **`--tools`** installs [arkade](https://github.com/alexellis/arkade) and uses it to download argocd, cosign, crane, dyff, fzf, gh, grype, helm, helmfile, jq, k9s, kind, krew, kubecolor, kubectl, kustomize, rclone, rg, sofka, syft, task, trivy and yq. On x86_64 it adds jg.
- **`--docker`** installs Docker Engine if it is missing, starts the service, and adds your user to the `docker` group. Members of that group effectively have root access.
- **`--tailscale`** installs Tailscale, connects with your auth key, turns Tailscale SSH off and turns automatic updates on. A machine that is already connected is left alone. If Tailscale is installed but not connected, it is removed with its saved state, so the machine registers as a new one.
- **`--full`** does all of the above and adds alloy, claude, cmctl, clusterctl, docker-compose, eksctl, fd, flux, hey, k3d, k3s, kube-linter, kubecm, ktop, popeye, sops, stern, terraform, terragrunt and xq. On x86_64 it also adds replicated and vagrant.

Logs are saved in `~/.cache/bash-setup`. Run `exec bash` afterwards to load the new settings.

## limits.sh

Raises the limits behind "too many open files" errors, and applies kernel settings suited to Kubernetes nodes. It is plain `sh`, so it also works where bash is not installed, such as Alpine.

### Commands

Show what would change, without changing anything:

```bash
curl -fsSL https://raw.githubusercontent.com/bugsnub/public/main/limits.sh | sh -s -- --dry-run
```

Apply the limits:

```bash
curl -fsSL https://raw.githubusercontent.com/bugsnub/public/main/limits.sh | sh
```

Also restart containerd, kubelet, journald and this node's kube-proxy, so they use the new file limits (systemd only):

```bash
curl -fsSL https://raw.githubusercontent.com/bugsnub/public/main/limits.sh | sh -s -- --restart
```

Also turn IPv6 off (Linux only). This drops IPv6 connections, including an SSH session that uses IPv6:

```bash
curl -fsSL https://raw.githubusercontent.com/bugsnub/public/main/limits.sh | sh -s -- --disable-ipv6
```

### What it does

On Linux, kernel settings take effect immediately and are saved for the next boot:

| File | What it sets |
|---|---|
| `/etc/modules-load.d/k8s.conf` | Loads `br_netfilter`, `overlay` and `nf_conntrack` |
| `/etc/sysctl.d/96-bbr.conf` | BBR congestion control with the `fq` queue |
| `/etc/sysctl.d/97-kubernetes-network.conf` | IP forwarding, network buffers and queues, connection tracking, swappiness 1, process and memory map limits |
| `/etc/sysctl.d/97-kubernetes-bridge.conf` | Passes bridged traffic through iptables |
| `/etc/sysctl.d/98-inotify.conf` | 8192 inotify instances and 1048576 watches per user |
| `/etc/sysctl.d/99-disable-ipv6.conf` | Turns IPv6 off (only with `--disable-ipv6`) |
| `/etc/security/limits.d/99-nofile.conf` | 1048576 open files per login session |
| `/etc/systemd/system.conf.d/99-kubernetes-nofile.conf` | 1048576 open files for systemd services by default |
| `/etc/systemd/system/containerd.service.d/override-limitnofile.conf` | 1048576 open files for containerd |

- Limits that are already higher are kept. Settings that are not limits, such as swappiness and TCP buffer sizes, are set to the script's value.
- On Debian and Ubuntu it adds `pam_limits.so` to the PAM session files if it is missing.
- With OpenRC, it sets `rc_ulimit` in `/etc/rc.conf` instead of the systemd files, unless it is already set.
- It warns if a later file in `/etc/sysctl.d`, or `/etc/sysctl.conf`, sets a different value.
- NixOS is not supported, because it manages `/etc` itself.

On macOS it only raises `kern.maxfiles` and `kern.maxfilesperproc`, and adds `/Library/LaunchDaemons/com.bugsnub.limits.plist` to set them again at boot.

Log in again to get the new open file limit in your shell. Running services need a restart to get theirs. Run it on the host: containers cannot normally change these settings.

## rke2.sh

Raises the system limits with [`limits.sh`](#limitssh), then installs [RKE2](https://docs.rke2.io) and starts it as a single Kubernetes server node. Needs x86_64 or arm64. It stops if the machine is already an RKE2 agent or is running K3s.

### Commands

Install, and ask for extra API server addresses:

```bash
curl -fsSL https://raw.githubusercontent.com/bugsnub/public/main/rke2.sh | bash
```

Install without questions, using the default addresses:

```bash
curl -fsSL https://raw.githubusercontent.com/bugsnub/public/main/rke2.sh | bash -s -- --yes
```

Install with extra addresses, such as a public IP or DNS name you will use to reach the cluster:

```bash
curl -fsSL https://raw.githubusercontent.com/bugsnub/public/main/rke2.sh | bash -s -- --tls-san 203.0.113.10,k8s.example.com
```

### What it does

1. Checks that the system is supported.
2. Chooses the names and addresses for the API server certificate: loopback, this machine's IPv4 addresses, any already configured, and the ones you add.
3. Downloads [`limits.sh`](#limitssh) from this repository and runs it without options, so the limits are in place before RKE2 starts. See [its section](#limitssh) for everything it changes. If it fails, you get a warning and the installation continues.
4. Installs RKE2 with the official installer. An installed version is not upgraded.
5. Writes the configuration in `/etc/rancher/rke2`:
   - up to 400 pods per node, with CPU, memory and disk reserved for the system
   - the bundled Traefik ingress and the cloud controller turned off
   - debug logging on
   - CoreDNS service named `kube-dns`, and Calico packet marks that do not clash with Tailscale
6. Enables and starts `rke2-server`, then waits for the node to be ready. On later runs it restarts the service only if the main configuration changed.
7. Copies the cluster's admin kubeconfig to `~/.kube/config`, replacing the file there after backing it up.
8. Saves an etcd snapshot.

The original kubeconfig, `/etc/rancher/rke2/rke2.yaml`, is readable by every user on the machine and gives full access to the cluster.

Logs are saved in `~/.cache/rke2-setup`. When it finishes, check the node with:

```bash
kubectl get nodes -o wide
```

If `kubectl` is not found, add the copy that comes with RKE2:

```bash
export PATH="$PATH:/var/lib/rancher/rke2/bin"
```

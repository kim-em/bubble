# bubble

Containerized development environments,
with opinionated presets for users of the [Lean](https://lean-lang.org/) programming language,
powered by [Incus](https://linuxcontainers.org/incus/).
We assume that you work using VSCode, emacs, or neovim, and that you collaborate via GitHub.

## Quick Start

```bash
# Install
uv tool install git+https://github.com/kim-em/bubble.git

# Open a bubble for a GitHub PR — just paste the URL, and you get a containerized VSCode window!
bubble https://github.com/leanprover-community/mathlib4/pull/35219

# List your bubbles
bubble list
```

See [Examples](#examples) for branches, local repos, issues, remote, and non-interactive use.

## Use cases

You might be worried about:
* Reviewing and running Lean code from strangers.
* Running an AI agent like Claude in "yolo" mode.
* Managing work and AI threads across many repositories and branches.

The `bubble` tool attempts to provide a fast, low-friction, secure solution to these problems.
It launches containers pre-built for working with Lean (and your favorite AI tools),
and handles repository management and caches behind the scenes.

By working in containers, you can prevent AI tools from accidentally damaging your system
(or other repositories you have access to)
and handle potentially adversarial code from other humans or agents.
Opening Lean files from untrusted sources
(e.g. reviewing code, or supply chain attacks on your upstream dependencies)
can execute arbitrary code, so if you regularly do this you should be using containers.

`bubble` also allows you to limit how your GitHub access can be used:
containers don't have direct access to GitHub, and never see your authorization token,
but interact through a restricted proxy.
You can choose via the `bubble security` tool the capability/security trade-off you prefer.

## Examples

```bash
# Shorter forms work too
bubble leanprover-community/mathlib4/pull/35219
bubble mathlib4/pull/35219    # after first use, short names are learned

# Branch or commit
bubble leanprover-community/mathlib4/tree/some-branch
bubble leanprover-community/mathlib4/commit/abc123

# Default branch
bubble leanprover-community/mathlib4

# From a local git repo — opens the current branch in a bubble
bubble .
bubble ./path/to/repo

# GitHub issues
bubble https://github.com/owner/repo/issues/42
bubble mathlib4/issues/42

# PR or issue number shorthand (when in a cloned repo, requires gh CLI)
bubble 123                   # auto-detects PR vs issue via GitHub API

# Drop into an SSH session instead of VSCode
bubble leanprover/lean4 --shell

# Just create, don't open anything
bubble leanprover/lean4 --no-interactive

# Run on a remote host
bubble leanprover/lean4 --ssh myserver
bubble leanprover/lean4 --ssh user@host:2222
bubble remote set-default myserver         # all future bubbles go remote
bubble leanprover/lean4 --local            # override remote default

# Pause a bubble
bubble pause mathlib4-pr-35219

# Pop (destroy permanently)
bubble pop mathlib4-pr-35219
```

## Development Install

```bash
# Install from a local clone (editable — always uses latest code)
git clone https://github.com/kim-em/bubble.git
uv tool install --force --editable bubble
```

## How It Works

Each "bubble" is a lightweight Linux container (via Incus) with:
- Your project cloned and ready to work on
- SSH server for VSCode Remote connection
- Network restricted to allowed domains only
- Language-specific tooling when detected (e.g. Lean 4 via elan)

**URL-first interface**: The primary command is `bubble <target>`. Targets can be full GitHub URLs, partial URLs, org/repo paths, or learned short names. If a bubble already exists for that target, it re-attaches instead of creating a new one.

**Shared git objects**: A bare mirror of each repo is maintained on the host. Containers clone via `git --reference`, sharing the immutable object store. This means creating a new bubble for a mathlib PR downloads only the few new commits, not the entire 1.5GB repo.

**Issue targets**: When you open an issue, bubble creates a branch named `issue-<number>` from the default branch, ready for you to start working on the fix.

**Language hooks**: bubble automatically detects the project's language and selects the right image. For Lean 4 projects (detected via `lean-toolchain`), the container includes elan, pre-installed VS Code extensions, and auto-downloads the mathlib cache when needed.

**Host-global artifact cache**: Mathlib downloads are routed through a host daemon that accepts only `GET`/`HEAD`, caches successful public responses, and is shared across isolated `BUBBLE_HOME` stores. Mathlib's official cache endpoint is tried first, followed by the legacy Azure stores. Projects with their own anonymous Lake cache can opt in explicitly:

```bash
bubble TauCetiProject/TauCeti \
  --lake-cache-service tauceti-public \
  https://example.invalid/artifacts \
  https://example.invalid/revisions
```

Bubble writes the matching Lake system configuration inside the container. The upstream URLs stay host-side; the container receives a per-bubble read capability and cannot upload or choose another origin.

**Network allowlisting**: Containers can only reach allowed domains (language-specific domains like `releases.lean-lang.org` for Lean, plus any configured in `~/.bubble/config.toml`). Direct GitHub access is blocked by iptables — all GitHub traffic is forced through the auth proxy, which enforces repo-scoping and rate limits. IPv6 is blocked, DNS is restricted to the container resolver, and outbound SSH is blocked.

## Requirements

- **macOS**: Homebrew, then `brew install colima incus`
- **Linux**: Incus installed natively ([install guide](https://linuxcontainers.org/incus/docs/main/installing/))
- **Editor**: [VSCode](https://code.visualstudio.com/) with Remote SSH extension (or `--shell` for plain SSH)

## Commands

| Command | Description |
|---------|-------------|
| `bubble <target>` | Open (or create) a bubble for a GitHub URL/repo |
| `bubble list` | List all bubbles |
| `bubble pause <name>` | Freeze a bubble |
| `bubble pop <name>` | Pop a bubble (delete permanently) |
| `bubble cleanup` | Pop all clean bubbles (no unsaved work) |
| `bubble images list\|build\|delete\|prune` | Manage base images |
| `bubble cache status\|start\|stop\|prune\|clear` | Manage the host-global artifact cache |
| `bubble git update` | Refresh shared git mirrors |
| `bubble network apply\|remove <name>` | Manage network restrictions |
| `bubble automation install\|remove\|status` | Manage periodic jobs |
| `bubble relay enable\|disable\|status` | Manage bubble-in-bubble relay |
| `bubble remote set-default\|clear-default\|status` | Manage remote SSH host |
| `bubble cloud provision\|destroy\|start\|stop\|status` | Manage Hetzner Cloud server |
| `bubble cloud default on\|off` | Set cloud as the default for all bubbles |
| `bubble cloud ssh` | SSH directly to the cloud server |
| `bubble tools list\|set\|status` | Manage tools installed in container images |
| `bubble security [set\|permissive\|lockdown\|default]` | Review and manage security posture |
| `bubble doctor` | Diagnose and fix common issues |

## Security

- **No sudo**: The `user` account has no sudo access and a locked password
- **Network allowlisting**: iptables rules restrict outbound connections to allowed domains only
- **IPv6 blocked**: All IPv6 traffic is dropped
- **DNS restricted**: DNS queries only go to the container's configured resolver
- **No outbound SSH**: Containers cannot SSH out (VSCode uses `incus exec` ProxyCommand)
- **SSH key-only auth**: Password authentication is disabled. By default only `~/.ssh/id_ed25519.pub` is injected as `authorized_keys` (with `id_rsa.pub`/`id_ecdsa.pub` as fallbacks if no ed25519 key exists). Override with `[ssh] authorized_keys = "~/.ssh/yubikey.pub"` (or a list) in `~/.bubble/config.toml`, or with the `BUBBLE_AUTHORIZED_KEYS` env var (colon-separated paths).
- **File ownership on native Incus (Linux)**: by default, files you mount into a bubble belong to `nobody` inside it, so the container's `user` can read only what is world-readable and cannot write to them. Once an administrator delegates your uid and primary gid to root in `/etc/subuid` and `/etc/subgid` (for uid and gid 1000, the line `root:1000:1` in each file; bubble names the lines to add when it can do so safely), every bubble created on that host maps your uid and gid onto `user` with `raw.idmap`, as Colima already does on macOS. There is no separate setting: the subid lines are the opt-in, and bubbles created after they are removed no longer get bubble's map (bubbles that already carry it keep it). With the mapping, `user` acts as you on every mounted path: it can read your mode-0600 files on read-only mounts and write on read-write ones, including the editor data directories, which are mounted read-write by default (turn that off with `bubble security set editor-data-write off`). Host root (uid or gid 0) and privileged groups (incus-admin, sudo, docker, the Incus socket's group, ...) are never mapped, and nothing is mapped when bubble runs as root or talks to a remote, clustered or forwarded Incus daemon; if Incus refuses the map, or a profile makes the container privileged, bubble says why and starts the bubble without its map, so ownership is whatever the Incus profile gives (normally `nobody`). Files an unmapped bubble created on a writable mount belong on the host to the container's shifted id, not to you, and a mapped bubble sees them as `nobody`.
- **Shell injection hardening**: All user-supplied values are quoted with `shlex.quote()`
- **Per-repo git mount**: Trusted mirrors are shared host-wide under `~/.bubble/git/github.com/<owner>/<repo>.git`, but each container only sees its own bare repo, not the entire git store
- **Bubble-in-bubble relay**: Containers can open new bubbles on the host, but only for repos already cloned in `~/.bubble/git/`. Disable with `bubble security set relay off`
- **GitHub auth proxy**: Host token never enters containers. Git and REST API are repo-scoped. **GraphQL queries are read-only but account-wide** — can read any data the host token can access. API access can be set to `off`, `on` (read-only, the default), or `read-write` (enables mutations) via `bubble security set github-api`
- **Shared Lean caches**: Mathlib's `lake exe cache` cache at `~/.bubble/mathlib-cache/` and Lake's built-in artifact cache at `~/.bubble/lake-cache/` are shared across Lean containers. Modes: `on` (default) = read-write (a compromised container could poison cached artifacts), `off` = read-only (prevents poisoning), `overlay` = per-container writable views with isolated writes (overlayfs on Linux; clonefile-seeded writable copies on macOS/Colima, where overlayfs can't run over virtiofs). These caches are *not* shared with cache commands run outside a bubble. Configure with `bubble security set shared-cache`. If you suspect poisoning, delete the corresponding cache directory.
- **GET-only upstream cache**: Public Mathlib and explicitly configured Lake downloads also pass through the host-global cache at `~/.bubble/artifact-cache/`. Supported routes are revision- or content-addressed and therefore immutable; replacing data at an already-published revision URL is unsupported (clear the host cache if an upstream violates that contract). The cache is bounded to 50 GiB by default, validates per-container route grants, follows no redirects, accepts no query-selected origins, and rejects every upload method. Manage it with `bubble cache`; customize it with `[artifact_cache] max_size = "100GiB"`, or disable automatic Mathlib proxy setup with `[artifact_cache] enabled = false`. Mathlib can still download directly when proxy setup is unavailable; an explicit `--lake-cache-service` fails closed because Bubble cannot otherwise configure that named service safely.

## Images

Images are built automatically on first use. Any enabled [tools](#tools) are installed in the `base` image and inherited by all derived images. Physical Incus aliases are keyed by the complete trusted build recipe (parent, scripts, tools, customization, editor commit, and toolchain), so isolated `BUBBLE_HOME` stores reuse an identical host image without allowing one configuration to replace another's image.

| Image | Contents |
|-------|----------|
| `base` | Ubuntu 24.04, git, curl, jq, openssh-server, build-essential, plus configured tools |
| `lean` | base + leantar (+ elan fallback if not installed as a tool) |
| `python` | base + uv, ruff |
| `lean-v4.X.Y` | lean + specific toolchain pre-installed (built lazily on demand) |

`base`, `lean`, and `python` are static images you can rebuild with `bubble images build <name>`. Versioned `lean-v4.X.Y` images are built automatically in the background when a project uses a stable/RC toolchain not yet cached — the current bubble proceeds immediately with elan downloading the toolchain on demand, and the next bubble for that version starts instantly.

Recipe changes select a new image variant rather than deleting existing derived images. Legacy mutable aliases are left untouched during migration. `bubble images list` shows Bubble's logical and physical names; `bubble images prune --older-than 30` previews removable old variants, and `--execute` performs the deletion while retaining current, newest, and in-use variants.

When VS Code is the configured editor and elan is installed, the base image also includes pre-baked VS Code Lean 4 extensions and an auto-cache extension. For mathlib or mathlib-dependent projects, a VS Code terminal automatically runs `lake exe cache get` when the workspace opens.

## Configuration

Config lives at `~/.bubble/config.toml`. Created automatically on first use.

Set `BUBBLE_HOME` to override the data directory (default: `~/.bubble`):
```bash
export BUBBLE_HOME=/data/bubble
```

This isolates configuration and per-bubble state. Incus images, trusted Git mirrors, the GET-only artifact cache, host daemons, and their coordination locks remain host-global and are safely shared by build, repository, or upstream-response identity. Configure the host-global cache's `max_size` and `port` in the real login home's `~/.bubble/config.toml`, not an isolated `BUBBLE_HOME`.

```toml
[runtime]
backend = "incus"
colima_cpu = 24          # macOS: CPUs for the Colima VM
colima_memory = 16       # macOS: GB of RAM
colima_vm_type = "vz"    # macOS: Apple Virtualization.Framework

[network]
allowlist = [
  "github.com",
  "raw.githubusercontent.com",
  "release-assets.githubusercontent.com",
  "objects.githubusercontent.com",
  "codeload.githubusercontent.com",
]

[remote]
default_host = ""        # e.g. "user@myserver" or "user@host:2222"

[tools]
claude = "auto"     # "yes" | "no" | "auto" (detect from host)
codex = "auto"
kiro = "auto"       # Kiro CLI (native, checksum-pinned bundle)
vibe = "auto"       # Mistral Vibe / Leanstral (Lean 4 agent)
```

### Tools

Coding agents like Claude Code, OpenAI Codex, Kiro CLI, and Mistral Vibe (the home of the Leanstral Lean 4 agent) can be installed in container images. Each tool defaults to `"auto"`, which installs it if the corresponding command is found on your host.

```bash
bubble tools list                  # show all tools and their settings
bubble tools set claude yes        # always install
bubble tools set codex no          # never install
bubble tools status                # show what would actually be installed
```

When the resolved tool set changes, a background image rebuild is triggered automatically.

### Claude Code Integration

When a bubble is opened for a GitHub issue with VS Code (the default editor), bubble can set up [Claude Code](https://claude.ai/claude-code) as an autonomous coding agent. It fetches the issue title, body, and comments via the GitHub API, generates a prompt, and injects a VS Code task that launches Claude Code when the workspace opens.

```bash
# Creates a containerized environment; when VS Code opens, Claude starts working on the issue
bubble mathlib4/issues/42
```

Claude is instructed to read the issue, implement a fix on the `issue-<number>` branch, and open a PR. This turns `bubble 42` (for an issue) into an autonomous coding agent workflow.

You can also provide a custom prompt for any bubble via the `BUBBLE_AI_PROMPT` environment variable:

```bash
BUBBLE_AI_PROMPT="Refactor the parser module" bubble leanprover/lean4
```

Requirements: Claude Code must be installed in the container (see tool settings above), the `gh` CLI must be available on the host (for fetching issue/PR metadata), and the default VS Code editor must be used. With `--shell` or `--no-interactive`, the prompt is not injected. If `gh` is unavailable or the API call fails, bubble proceeds without injecting a prompt.

## Hetzner Cloud

Run bubbles on auto-provisioned Hetzner Cloud servers. The server shuts down automatically when idle to minimize costs, and restarts on demand when you open a new bubble.

### Setup

1. Create a Hetzner Cloud account at [console.hetzner.cloud](https://console.hetzner.cloud)
2. Go to your project → Security → API Tokens → Generate API Token (read/write)
3. Set the token in your environment:
   ```bash
   export HCLOUD_TOKEN="your-token-here"
   ```
4. Install the cloud dependency:
   ```bash
   uv pip install 'dev-bubble[cloud]'
   ```
5. Provision a server:
   ```bash
   bubble cloud provision                    # default: cx43 (8 shared vCPU, 16GB RAM)
   bubble cloud provision --type ccx43       # 16 dedicated vCPU, 64GB RAM
   bubble cloud provision --type cx53 --location hel1  # specific type and datacenter
   ```

Bubble generates its own SSH keypair (`~/.bubble/cloud_key`) — no need to configure SSH keys manually.

### Usage

```bash
# Open a bubble on the cloud server
bubble --cloud leanprover-community/mathlib4/pull/35219

# Set cloud as the default (no --cloud flag needed)
bubble cloud default on
bubble leanprover-community/mathlib4     # goes to cloud automatically
bubble leanprover/lean4 --local          # override: run locally instead
```

Multiple bubbles share one cloud server. If the server is stopped (manually or by idle auto-shutdown), it restarts automatically when you run `bubble --cloud <target>` or `bubble <target>` with cloud as default.

### Server Types and Pricing

```bash
bubble cloud provision --list            # show all types with current pricing
```

Common types:

| Type | Specs | Approximate Cost |
|------|-------|-----------------|
| `cx33` | 4 shared vCPU, 8 GB RAM | ~€0.01/hr |
| `cx43` | 8 shared vCPU, 16 GB RAM (default) | ~€0.02/hr |
| `cx53` | 16 shared vCPU, 32 GB RAM | ~€0.04/hr |
| `ccx33` | 8 dedicated vCPU, 32 GB RAM | ~€0.09/hr |
| `ccx43` | 16 dedicated vCPU, 64 GB RAM | ~€0.17/hr |

Prices are approximate and vary by datacenter. Run `bubble cloud provision --list` for current pricing from the Hetzner API.

Dedicated vCPU types (`ccx*`) may require a limit increase on new Hetzner accounts — the CLI will guide you if so.

Hetzner bills servers hourly while they exist, even when powered off. To stop billing entirely, use `bubble cloud destroy`. The idle auto-shutdown reduces costs by keeping the server off when not in use, but the only way to fully stop charges is to destroy the server.

### Idle Auto-Shutdown

A systemd timer checks every 5 minutes for SSH connections and CPU load. If there are **no SSH connections** and **low CPU** (normalized load < 0.5) for the configured idle timeout (default: 15 minutes), the server shuts down automatically. A 15-minute boot grace period prevents shutdown during initial setup, so a freshly booted idle server won't shut down for roughly 25 minutes.

- Running containers do **not** prevent shutdown — only active SSH sessions and high CPU load do
- Containers survive shutdown: they're still on disk when the server restarts
- The server restarts automatically on your next `bubble --cloud <target>` command

### Lifecycle Commands

```bash
bubble cloud status                      # show server info and current state
bubble cloud stop                        # power off manually
bubble cloud start                       # power on and wait for SSH
bubble cloud destroy                     # delete server and all containers permanently
bubble cloud ssh                         # SSH directly to the cloud server (requires server running)
```

### Configuration

Cloud settings in `~/.bubble/config.toml`:

```toml
[cloud]
server_type = "cx43"         # default server type for provision
location = "fsn1"            # datacenter: fsn1, nbg1, hel1, ash, hil
idle_timeout = 900           # seconds before idle shutdown (default: 900 = 15min)
```

The `HCLOUD_TOKEN` environment variable is always required — the token is never stored on disk.

## Bubble-in-Bubble

You can run `bubble` from inside a container to open another bubble on the host. This is enabled by default and is useful when reviewing a related PR while working on a feature branch.

```bash
# Inside a container: open another bubble
bubble leanprover/lean4/pull/456
bubble mathlib4
```

The relay only allows opening repos already cloned in `~/.bubble/git/` — it cannot trigger cloning of new repos. Local paths are rejected. To disable the relay, run `bubble security set relay off`.

## Other Security Limitations

These are inherent consequences of the architecture, not bugs. Understanding them helps you make informed trust decisions.

1. **DNS exfiltration**: The network allowlist restricts IP connectivity, but DNS queries still reach the internet via the container resolver. Data can be encoded in DNS queries to exfiltrate information. This is inherent to any iptables-based approach that allows DNS.

2. **/24 CIDR over-allowance**: Domain allowlisting resolves to /24 CIDR blocks (256 IPs) to handle CDN IP rotation. Other services sharing the same /24 block are also reachable.

3. **iptables defense depth**: Network rules are enforced by iptables inside the container. The `user` account cannot modify them (no sudo), but a kernel exploit or other root escalation within the container could flush the rules. There is no external enforcement layer (e.g., Incus ACLs).

4. **Boot-time network window**: There is a brief window between container launch and iptables rule application during which the container has unrestricted network access. No user code runs during this window with stock images.

5. **Auth proxy token visibility**: The per-container auth proxy token (an internal bubble token, not a GitHub token) is stored in the user's git config and in `/etc/profile.d/bubble-gh.sh` (mode 644). Any process in the container can read it and use it to make requests through the auth proxy. The proxy enforces repo-scoping for git and REST API requests, but GraphQL queries (level 3+) are not repo-scoped and can read any data the host's GitHub token can access.

## License

Apache 2.0 — see [LICENSE](LICENSE).

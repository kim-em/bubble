# bubble Behavioral Specification

This document specifies the observable behavior of `bubble`, a CLI tool that
creates containerized development environments from GitHub repositories. The
spec is **prescriptive about observable behavior** (what the user sees, what
files are created, what external commands are run) but **relaxed about
implementation details** (language, data structures, concurrency model).

Two implementations that produce the same behavior from the user's perspective
are both correct.

The spec is organized into stages, each building on the last. Each stage
produces a usable tool.

---

## Data directory

All persistent state lives under `~/.bubble/` (overridable via
`BUBBLE_HOME` environment variable). The implementation MUST create this
directory and its children on demand.

---

## Stage 1 — Local containers from GitHub URLs

The minimum viable product: parse a GitHub URL, clone the repo into an Incus
container, and open it in an editor.

### 1.1 CLI surface

```
bubble TARGET [OPTIONS]
bubble COMMAND [ARGS]...
```

The first positional argument is auto-routed to the implicit `open` command
unless it matches a known subcommand name. This means `bubble <url>` is
equivalent to `bubble open <url>`.

**Open command flags (Stage 1):**

| Flag | Type | Default | Description |
|------|------|---------|-------------|
| `--editor` | `vscode\|emacs\|neovim\|shell` | config or `vscode` | Editor to use |
| `--shell` | flag | | Shortcut for `--editor shell` |
| `--emacs` | flag | | Shortcut for `--editor emacs` |
| `--neovim` | flag | | Shortcut for `--editor neovim` |
| `--no-interactive` | flag | | Create but don't attach |
| `--machine-readable` | flag (hidden) | | Output JSON for orchestration |
| `--network/--no-network` | flag | `--network` | Apply network allowlist |
| `--lake-cache-service NAME ARTIFACT_URL REVISION_URL` | triple (repeatable) | | Add an anonymous Lake download service through the host-global cache (local only) |
| `--name` | string | | Custom container name |
| `--command` | string | | Run command via SSH (implies shell) |
| `--path` | flag | | Force interpretation as local path |
| `-b`, `--new-branch` | string | | Create a new branch |
| `--base` | string | | Base branch for `-b` |
| `--mount` | string (repeatable) | | Mount host dir into container |
| `--ai-config/--no-ai-config` | flag | enabled | Mount AI provider configs read-only |
| `--claude-credentials/--no-claude-credentials` | flag | enabled | Mount Claude credentials |
| `--codex-credentials/--no-codex-credentials` | flag | enabled | Mount Codex credentials |
| `--claude-config/--no-claude-config` | flag | enabled | Mount Claude config items (CLAUDE.md, skills, commands, ...) |
| `--codex-config/--no-codex-config` | flag | enabled | Mount Codex config items |
| `--ssh HOST` | string | | Run on remote host |
| `--cloud` | flag | | Run on Hetzner Cloud server |
| `--local` | flag | | Force local execution |
| `--no-clone` | flag (hidden) | | Fail if bare repo missing (relay) |
| `-h`, `--help` | flag | | Show help |
| `--version` | flag | | Show version |

Note: Many of these flags correspond to features defined in later stages. An
implementation MAY defer adding these flags until the relevant stage is
implemented. They are listed here for completeness since the `open` command is
the central entry point through which most features are accessed.

### 1.2 Target parsing

A target string is parsed into `(owner, repo, kind, ref)` where `kind` is one
of: `pr`, `issue`, `branch`, `commit`, `repo`.

**GitHub URLs:**

| Input | Parsed as |
|-------|-----------|
| `https://github.com/owner/repo/pull/123` | kind=pr, ref=123 |
| `https://github.com/owner/repo/issues/456` | kind=issue, ref=456 |
| `https://github.com/owner/repo/tree/branch-name` | kind=branch, ref=branch-name |
| `https://github.com/owner/repo/commit/abc123` | kind=commit, ref=abc123 |
| `https://github.com/owner/repo` | kind=repo, ref="" |
| `github.com/owner/repo/pull/123` | Same (scheme optional) |
| `owner/repo/pull/123` | Same (host optional) |
| `owner/repo` | kind=repo |

URL fragments (`#issuecomment-...`) and query strings (`?query=...`) are
stripped before parsing. Trailing slashes are stripped.

**Error cases:**
- Empty target after stripping → error
- Non-numeric PR/issue number → error
- Unparseable format → error with suggestion to use `owner/repo` format

### 1.3 Git store (bare repo management)

**Location:** `~/.bubble/git/github.com/<owner>/`

On first use of a repository, create a bare mirror:

```
git clone --bare https://github.com/owner/repo.git ~/.bubble/git/github.com/owner/repo.git
```

Then configure fetch refs:

```
git -C ~/.bubble/git/github.com/owner/repo.git config --replace-all remote.origin.fetch '+refs/heads/*:refs/heads/*'
git -C ~/.bubble/git/github.com/owner/repo.git config --add remote.origin.fetch '+refs/tags/*:refs/tags/*'
git -C ~/.bubble/git/github.com/owner/repo.git config --add remote.origin.fetch '+refs/pull/*/head:refs/pull/*/head'
```

The bare repo path is derived from the normalized full repository identity:
`~/.bubble/git/github.com/<owner>/<repo>.git`.

Older flat mirrors at `~/.bubble/git/<repo>.git` are adopted only when their
origin matches the requested owner and repository. Migration is atomic, leaves
a compatibility symlink at the flat path, and preserves the previous Git config
if updating its fetch rules fails.

**PR ref fetching:** When the target is a PR, fetch the specific ref:

```
git -C ~/.bubble/git/github.com/owner/repo.git fetch origin refs/pull/123/head:refs/pull/123/head
```

**Concurrency:** Bare repo operations (init, fetch) MUST use per-repo file
locking (`~/.bubble/locks/git/<repository-hash>.lock`) to prevent concurrent git operations
from corrupting the repo.

**Idempotency:** `init_bare_repo` is idempotent — if the bare repo exists,
return immediately.

### 1.4 Container naming

Names follow the pattern `<repo>-<source>-<id>`:

| Target | Name |
|--------|------|
| PR #12345 of mathlib4 | `mathlib4-pr-12345` |
| Branch `fix-grind` of batteries | `batteries-branch-fix-grind` |
| Issue #456 of lean4 | `lean4-issue-456` |
| Commit abc123def012 of lean4 | `lean4-commit-abc123def012` |
| Default branch of lean4 | `lean4-main-20260312` (today's date) |

**Sanitization rules:**
- Lowercase all characters
- Replace non-alphanumeric characters (except hyphens) with hyphens
- Collapse multiple consecutive hyphens
- Strip leading/trailing hyphens
- If name starts with a digit, prepend `b-`

**Deduplication:** If a name already exists among running containers, append
`-2`, `-3`, etc. up to `-999`.

### 1.5 Image building

Images are built by launching a container from a parent image, running a setup
script inside it, stopping it, and publishing it as a new image.

**Image hierarchy:**

| Image | Parent | Script |
|-------|--------|--------|
| `base` | `images:ubuntu/24.04` (Incus remote) | `base.sh` |

**Base image contents:**
- Ubuntu 24.04 with: `git`, `curl`, `build-essential`, `cmake`, `openssh-server`, `ca-certificates`, `netcat-openbsd`, `iptables`
- User `user` (no sudo, password locked, shell `/bin/bash`)
- SSH configured: key-based auth only, root login disabled
- Mount points: `/shared/git/` (for bare repos), `/bubble/` (for relay socket)
- Relay client stub at `/usr/local/bin/bubble`
- Shell hook in `/home/user/.profile` for auto-build marker consumption

**Builder container naming:** `<image>-builder` (e.g., `base-builder`). Cleaned
up after build completes. On failure, leftover builders are force-deleted on next
build attempt.

**Build locking:** Image builds use per-image file locks
(`/tmp/bubble-build-locks/<image>.lock`) to prevent concurrent builds.

**Waiting for container readiness:** After launching a builder, wait for:
1. Container to be exec-able (up to 60s)
2. IPv4 + DNS to work (up to 15s for DHCP)
3. If DHCP/DNS fail, apply workarounds (static IPv4, DNS proxy device)

### 1.6 Container provisioning

Given a target, bare repo path, and image name:

1. Launch an Incus container from the image
   - On the host's own Incus daemon (a unix-socket remote whose daemon is not
     clustered and reports this host's name; never a remote such as Colima's), when
     `/etc/subuid` and `/etc/subgid` delegate the operator's uid and primary gid
     to root, the container is created stopped, `raw.idmap` maps those ids onto
     the container's `user` (ids read from its `/etc/passwd`), and it is started:
     files the operator mounts in belong to `user`. There is no bubble setting: the subid
     lines are the opt-in, and apply to every bubble created on that host. `user` then acts
     as the operator on every mount, read-write ones included (editor data directories are
     read-write unless `security.editor_data_write` is off). Host root (uid or gid 0) and
     privileged groups (incus-admin, sudo, docker, the Incus socket's group, ...)
     are never mapped. An existing map (a profile's) is extended, not replaced;
     only incus-user's identity lines for the operator's ids are overridden.
   - Otherwise, when the container is privileged (`security.privileged` from a
     profile), or when Incus rejects the map (at `config set` or at start), the
     container is launched without bubble's map, as before, and bubble says why; the
     operator's files then have whatever ownership the profile gives (nobody, without
     a profile map). Without the subid lines, bubble says so, and names the lines to
     add for a file that already gives `root` a base range.
   - Disk devices are always plain mounts, never `shift=true`: a shifted mount
     makes container root host root on it, and would undo the map.
2. Wait for it to be ready (exec-able + network)
3. Mount the bare repo read-only at `/shared/git/<repo>.git` (Incus disk device)
4. Start sshd
5. Inject SSH public keys from `~/.ssh/*.pub`
6. Clone the repo inside the container:
   ```
   git clone --reference /shared/git/repo.git https://github.com/owner/repo.git /home/user/<repo>
   ```
7. Checkout the appropriate ref (see 1.7)
8. Configure git identity (`user.name`, `user.email`) from host
9. Apply network allowlist (if `--network`, see Stage 5)
10. Generate SSH config entry (see 1.8)
11. Register in lifecycle registry (see Stage 4)
12. Open editor (see 1.9)

**Failure cleanup:** If provisioning fails at any point after the container is
created, force-delete the partially-provisioned container.

### 1.7 Repo checkout

After cloning the default branch, checkout depends on the target kind:

| Kind | Behavior |
|------|----------|
| `repo` | Stay on default branch |
| `branch` | `git switch <branch>` |
| `commit` | `git checkout <sha>` |
| `pr` | Query GitHub API for head branch info. If same-repo PR: fetch and checkout with tracking. If fork PR: add fork remote, fetch, checkout with tracking. Fallback: `git fetch origin pull/N/head:pr-N && git checkout pr-N` |
| `issue` | Create branch `issue-<N>` from default branch |

**New branch mode (`-b`):** When `-b <branch>` is specified, create a new
branch from `--base` (or the default branch if `--base` is omitted).

### 1.8 SSH configuration

**Config file:** `~/.ssh/config.d/bubble`

**Include directive:** Prepend `Include ~/.ssh/config.d/*` to `~/.ssh/config`
if not already present.

**Entry format:**
```
Host bubble-<name>
  User user
  ProxyCommand incus exec <runtime-target> -- su - user -c "nc localhost 22"
  StrictHostKeyChecking no
  UserKnownHostsFile /dev/null
  LogLevel ERROR
```

The ProxyCommand uses `incus exec` instead of port forwarding because port
forwarding doesn't work reliably through Colima on macOS. `<runtime-target>`
is `<name>` for the default runtime and `bubble-colima:<name>` for Bubble's
named, non-default Incus remote on macOS.

### 1.9 Editor launching

| Editor | Behavior |
|--------|----------|
| `vscode` | `code --disable-workspace-trust --folder-uri vscode-remote://ssh-remote+bubble-<name>/home/user/<repo>` |
| `emacs` | `ssh bubble-<name> -t "cd /home/user/<repo> && emacs ."` |
| `neovim` | `ssh bubble-<name> -t "cd /home/user/<repo> && nvim ."` |
| `shell` | `ssh bubble-<name>` |

For `--command CMD`: `ssh bubble-<name> <CMD>` — the `CMD` string is passed
to ssh as a single argument, so it is parsed by the remote shell exactly
as if typed after `ssh bubble-<name>` interactively. Quoting is preserved
verbatim; no host-side `shlex.split` is performed.

### 1.10 Reattachment

Before creating a new container, check if one already exists for the target:
1. Check by exact container name match against running containers
2. Check by generated name match against running containers
3. Check by registry lookup — but only for `pr` and `branch` kinds (matches
   on `org_repo` + `kind` + `ref`). Other kinds (`repo`, `issue`, `commit`)
   do not support registry-based reattachment.

If found:
- Ensure it's running (start if stopped/frozen)
- If working tree is clean and branch has an upstream, `git pull --ff-only`
- Open the editor

**Idempotency:** Running `bubble <target>` twice produces the same result — the
second invocation reattaches to the existing container.

### 1.11 macOS support (Colima)

Incus requires Linux. On macOS, a Colima VM provides the Linux environment:
- VM type: Apple Virtualization.Framework (`--vm-type vz`)
- Default resources: all host CPUs, 16 GB RAM, 60 GB disk
- Configurable via `[runtime]` config section

The implementation MUST start Colima automatically if needed.

### 1.12 Automation

On first container creation, install periodic automation:

**macOS (launchd):**
- `com.bubble.git-update` — hourly `bubble git update` (fetch all bare repos)
- `com.bubble.image-refresh` — weekly (Sunday 3am) `bubble images build base`

**Linux (systemd user timers):**
- `bubble-git-update.timer` — hourly
- `bubble-image-refresh.timer` — weekly (Sunday 3am)

---

## Stage 2 — Language hooks and images

Hooks detect project types and customize the container accordingly.

### 2.1 Hook interface

A hook provides:
- `detect(bare_repo_path, ref) → bool` — check bare repo for language markers
- `image_name() → string` — container image to use
- `post_clone(container, project_dir)` — run after cloning
- `network_domains() → list[string]` — extra domains for allowlist
- `shared_mounts() → list[(host_dir, container_path, env_var)]` — writable shared mounts
- `git_dependencies() → list[GitDependency]` — deps to pre-populate
- `workspace_file(project_dir) → string|null` — VS Code workspace file path

Hook detection runs against the host bare repo via `git show <ref>:<file>` — no
container needed.

### 2.2 Lean 4 hook

**Detection:** `lean-toolchain` file exists at the target ref.

**Image selection:**
- Stable/RC version (matches `v\d+\.\d+\.\d+(-rc\d+)?`): image `lean-v4.X.Y`
- Nightly or unknown: image `lean`

**Image hierarchy:**

| Image | Parent | Script |
|-------|--------|--------|
| `lean` | `base` | `lean.sh` (fallback elan install) |
| `lean-v4.X.Y` | `lean` | `lean-toolchain.sh` (installs specific toolchain) |

**Lean toolchain images are lazy-built:** If `lean-v4.X.Y` doesn't exist, use
the plain `lean` image (elan downloads on demand) and trigger a background build
of the versioned image for next time.

**Shared mounts:** If the project uses Mathlib (is `mathlib4` itself, or has a
`mathlib` dependency in `lake-manifest.json`):
- `~/.bubble/mathlib-cache/` ↔ `/shared/mathlib-cache/` (read-write)
- Environment variable `MATHLIB_CACHE_DIR=/shared/mathlib-cache`

> **Security note:** The shared cache is mounted read-write by default, so a
> compromised container could write poisoned `.olean` files that subsequent
> containers would pick up via `lake exe cache get`. The cache is *not* shared
> with `lake exe cache` run on the host — only bubble containers are affected.
> Three modes are available via `bubble security set shared-cache`:
> - `on` (default): shared read-write — fastest, but vulnerable to cache
>   poisoning across containers
> - `overlay`: per-container writable view of the shared cache with isolated
>   writes that don't affect other containers — fast reads with no cross-
>   container poisoning (recommended for security-conscious use). On Linux this
>   is an overlayfs mount (shared cache as lowerdir); on macOS/Colima, where
>   overlayfs can't run over virtiofs, each bubble instead gets a writable copy
>   seeded from the shared cache via APFS clonefile (cheap, copy-on-write).
> - `off`: shared cache mounted read-only — prevents future poisoning
>
> If you suspect the cache has already been compromised, delete
> `~/.bubble/mathlib-cache/`.

**Host-global upstream cache:** Bubble MUST route Mathlib's anonymous downloads
through a host-global HTTP cache, independent of `BUBBLE_HOME`. The container
receives a per-container unguessable capability URL in
`MATHLIB_CACHE_GET_URL`; it never receives an upstream URL. The route tries the
current `mathlib4-master` Azure container and then the legacy `mathlib4`
container on a 404. The daemon accepts `GET` and `HEAD` only, follows no
redirects, caches only successful responses atomically, preserves response
content types, bounds storage with LRU eviction (50 GiB by default), and
revokes the capability when the bubble is popped. Every supported cache path
is revision- or content-addressed and treated as immutable. Set
`[artifact_cache] enabled = false` to skip proxy setup and use direct public
downloads instead.

`--lake-cache-service NAME ARTIFACT_URL REVISION_URL` adds a named anonymous
Lake S3-style download service. Bubble validates both upstreams as plain HTTPS
base URLs, grants separate artifact and revision routes, writes a Lake system
configuration at Lake's default `~/.lake/config.toml` path inside the container,
and sets `LAKE_ARTIFACT_CACHE=true` and `LAKE_RESTORE_ARTIFACTS=true`. Multiple services
are allowed; the first is the generated default. The flag is creation-only and
local-only. It does not grant PUT/POST access or configure an upload key.

**Post-clone behavior:**
- Pre-populate Lake dependencies from `lake-manifest.json` (see 2.4)
- Write auto-build command to `~/.bubble-fetch-cache` marker file
- For Mathlib-using projects: `cd <dir> && lake exe cache get && lake build`
- For the lean4 repo itself: cmake + make build
- For other Lean projects: `cd <dir> && lake build`

**Network domains:** `releases.lean-lang.org`, `reservoir.lean-lang.org`,
`reservoir.lean-cache.cloud`, `mathlib4.lean-cache.cloud`, and
`lakecache.blob.core.windows.net`. The public cache hosts remain a direct
fallback if the optional host daemon cannot start during bubble creation;
successful proxy setup directs normal Mathlib traffic through the host-global
cache. The supervised daemon restarts automatically after crashes. Explicitly
running `bubble cache stop` warns that cache downloads in existing bubbles will
fail until `bubble cache start` is run.

### 2.3 Python hook

**Detection:** `pyproject.toml` file exists at the target ref.

**Image:**

| Image | Parent | Script |
|-------|--------|--------|
| `python` | `base` | `python.sh` |

**Post-clone behavior:**
- Writes `cd <dir> && uv sync` to `~/.bubble-fetch-cache` marker file
- `uv sync` runs automatically on first SSH login

**Network domains:** `pypi.org`, `files.pythonhosted.org`

### 2.4 Lake dependency pre-population

Parse `lake-manifest.json` from the bare repo. For each git dependency with a
GitHub URL:

1. Init/fetch the dependency's bare repo on the host
2. Verify the manifest's commit SHA is available
3. Mount the dependency bare repo into the container
4. Clone using `--reference` for zero-copy object sharing:
   ```
   git clone --reference /shared/git/dep.git file:///shared/git/dep.git .lake/packages/<name>
   ```
5. Set the remote URL to the original GitHub URL
6. Checkout the exact manifest revision

This is best-effort — failures are non-fatal (Lake will clone the dep normally).

**Validation:** Package names must match `[A-Za-z0-9._-]+`. Revisions must be
40-character hex SHAs. Non-GitHub URLs are skipped.

### 2.5 Build marker consumption

The `~/.bubble-fetch-cache` file contains a shell command. It is consumed:
- By the `.profile` shell hook on SSH login (for shell/emacs/neovim editors)
- By the editor launcher for emacs/neovim (reads file, starts command in background)
- By the VS Code Lean extension (if installed)

The marker is only consumed when `SSH_CONNECTION` is set (to avoid triggering
during provisioning).

---

## Stage 3 — Target shorthand and local paths

### 3.1 Short names and the repo registry

**File:** `~/.bubble/repos.json`

```json
{
  "repos": {
    "mathlib4": {"owner": "leanprover-community", "repo": "mathlib4"}
  },
  "ambiguous": {
    "core": ["owner1/core", "owner2/core"]
  }
}
```

**Learning:** When a target is successfully parsed with a full `owner/repo`,
register the short name. If the short name already maps to a different
owner/repo, move it to the `ambiguous` set.

**Built-in defaults:** A bundled `default_repos.json` provides fallback
resolution for well-known repositories. User-learned repos take precedence.

**Additional target forms:**

| Input | Parsed as |
|-------|-----------|
| `mathlib4` | Resolved via registry → kind=repo |
| `mathlib4/pull/123` | Resolved via registry → kind=pr |
| `mathlib4/issues/456` | Resolved via registry → kind=issue |
| `mathlib4/tree/branch` | Resolved via registry → kind=branch |

**Error cases:**
- Ambiguous short name → error listing options
- Unknown short name → error suggesting full `owner/repo` format, with hint about `./name` for local paths

### 3.2 Bare PR/issue numbers

```
bubble 123
```

When the target is a bare number:
1. Extract `owner/repo` from the current directory's git remote (origin)
2. Query GitHub API (`gh api repos/owner/repo/pulls/123`) to determine if it's a PR or issue
3. Default to PR if the API is unavailable

**Error:** If the current directory is not a git repo with a GitHub remote, error.

### 3.3 Local paths

Targets starting with `.`, `..`, or `/` are treated as local filesystem paths.

**Validation:**
- Path must exist
- Must be a git repo (has `.git`)
- Must have an `origin` remote pointing to GitHub
- Working tree must be clean (no modified/staged files; untracked OK)
- HEAD must not be detached

**Behavior:** The local `.git` directory is used as the `--reference` source
(instead of a bare repo), enabling containers to access unpushed branches.

**`--path` flag:** Forces interpretation as a local path (useful for names that
could be short names, e.g., `bubble --path mydir`). Prepends `./` if the target
doesn't already start with `/`, `.`, or `..`.

### 3.4 Multiple targets

```
bubble 12 13 14
```

Multiple targets open multiple bubbles sequentially. Errors for individual
targets are collected and reported at the end.

**Restrictions with multiple targets:**
- `--name` cannot be used (ambiguous)
- `-b` cannot be used (ambiguous)
- `--machine-readable` cannot be used

### 3.5 `-b` without explicit target

```
bubble -b my-branch
```

When `-b` is used without a target, infer `owner/repo` from the current
directory's git remote.

---

## Stage 4 — Lifecycle management

### 4.1 Commands

**`bubble list [--json] [-v|--verbose] [-c|--clean]`**

List active bubbles. Shows local containers and remote bubbles. Verbose mode
includes IP and disk usage. Clean mode checks each container's cleanness
status.

JSON output format:
```json
[
  {
    "name": "mathlib4-pr-12345",
    "state": "running",
    "location": "local",
    "created_at": "2026-03-12T10:30:00+00:00",
    "last_used_at": "2026-03-12T10:30:00+00:00"
  }
]
```

With `-v`/`--verbose`, adds `ipv4` (string) and `disk_usage` (bytes, number).
With `-c`/`--clean`, adds `clean` (object with `status` bool and `reasons`
list, or null on error).

**`bubble pause NAME`**

Freeze a running container. Auto-routes to remote host if the bubble's registry
entry has `remote_host` set.

**`bubble pop NAME [-f|--force]`**

Destroy a bubble permanently:
1. With `-f`: skip cleanness checks entirely.
2. Without `-f`: check if clean (see 4.2). If clean, prompt for confirmation.
   If dirty, show the reasons then prompt for confirmation. The user can
   always confirm to proceed — `pop` does not refuse, it warns.
3. Delete the container (`incus delete --force`)
4. Remove SSH config entry
5. Remove auth proxy tokens
6. Remove relay tokens
7. Unregister from registry

### 4.2 Cleanness checking

A container is "clean" (safe to discard) when ALL of:
1. No unexpected non-hidden files in `/home/user/` besides the project directory
2. Git working tree is clean (no modified/staged/untracked files)
3. No git stashes
4. No unpushed commits (checks all branches against their upstream, or against the initial commit SHA for branches without upstream)

**Reasons returned:**
- `extra_files` — unexpected files in home
- `dirty_worktree` — uncommitted changes
- `stashes` — git stashes exist
- `unpushed:<branch>` — commits not pushed on named branch
- `untracked_branch:<branch>` — branch with no upstream and no initial commit to compare

### 4.3 Registry

**File:** `~/.bubble/registry.json`

```json
{
  "bubbles": {
    "mathlib4-pr-12345": {
      "org_repo": "leanprover-community/mathlib4",
      "branch": "pr-12345",
      "commit": "",
      "pr": 12345,
      "created_at": "2026-03-12T10:30:00+00:00",
      "base_image": "lean-v4.16.0",
      "remote_host": "user@example.com"
    }
  }
}
```

**Always present:** `org_repo`, `branch`, `commit`, `pr`, `created_at`.
**Conditionally present** (only written when truthy): `base_image`,
`remote_host`.

Registry modifications MUST use file locking to prevent concurrent corruption.
Writes MUST be atomic (write to temp file, rename).

### 4.4 `bubble git update`

Update all nested bare repos in `~/.bubble/git/github.com/`:

```
git -C ~/.bubble/git/github.com/<owner>/<repo>.git fetch --all --prune
```

For each `*.git` directory found. Uses per-repo file locking.

### 4.5 `bubble images build IMAGE`

Build or rebuild a specific image. When rebuilding `base`, all derived images
(`lean`, `lean-v4.X.Y`, etc.) are purged so they rebuild from the fresh base
on next use.

---

## Stage 5 — Network isolation

### 5.1 Mechanism

Network allowlisting uses iptables rules **inside the container** (not Incus
ACLs), for portability across runtimes (e.g., Colima on macOS, native Incus on
Linux). Rules are applied by `incus exec` as root — the `user` account has no
sudo and cannot modify them.

### 5.2 Rules

**IPv6:** Blocked entirely (DROP policy on OUTPUT, only loopback allowed).

**IPv4 OUTPUT chain:**
1. Allow loopback
2. Allow established/related connections
3. Allow DNS to container's configured resolver (from `/etc/resolv.conf`)
4. Allow DNS to upstream servers (from `resolvectl dns`)
5. For each allowed domain: resolve to IPs, allow the `/24` CIDR block
6. Default policy: DROP

**Why /24 CIDRs:** CDN domains (e.g., `*.githubusercontent.com`) rotate IPs
within their allocation. A point-in-time resolution may miss IPs returned later.

**SSH is NOT allowed outbound.** VS Code uses the ProxyCommand (incus exec)
which bypasses the container network entirely.

### 5.3 Domain sources

Domains come from three sources, merged into a single allowlist:
1. **Config:** `[network] allowlist` in config.toml
2. **Hook:** `network_domains()` from the detected language hook
3. **Tools:** `runtime_domains` from enabled tools (see Stage 6)

**Default allowlist:**
- `github.com`
- `raw.githubusercontent.com`
- `release-assets.githubusercontent.com`
- `objects.githubusercontent.com`
- `codeload.githubusercontent.com`

### 5.4 Domain validation

Domains must match `[a-zA-Z0-9.*-]+`. Wildcard domains (e.g., `*.example.com`)
resolve the base domain.

---

## Stage 6 — Pluggable tools

### 6.1 Tool registry

Each tool has:
- `script`: install script filename (in a tools script directory)
- `host_cmd`: command to check on host for auto-detection
- `network_domains`: extra domains needed during image build
- `runtime_domains`: domains needed at container runtime
- `priority`: install order (lower = first)

**Built-in tools:**

| Tool | Priority | Host cmd | Runtime domains |
|------|----------|----------|-----------------|
| `elan` | 10 | `elan` | — |
| `claude` | 50 | `claude` | `api.anthropic.com` |
| `codex` | 50 | `codex` | `api.openai.com` |
| `pi` | 50 | `pi` | `openrouter.ai` |
| `vibe` | 50 | `vibe` | `api.mistral.ai` |
| `gh` | 50 | `gh` | — |
| `vscode` | 90 | `code` | VS Code marketplace domains |
| `emacs` | 90 | `emacs` | — |
| `neovim` | 90 | `nvim` | — |

### 6.2 Tool resolution

Each tool's config value is `"yes"`, `"no"`, or `"auto"` (default):
- `"yes"`: always install
- `"no"`: never install
- `"auto"`: install if the corresponding host command is found

**Editor tools are special:** The configured editor (from `editor` config key,
default `vscode`) is treated as `"yes"` unless explicitly set to `"no"` in
`[tools]`. Other editors are only installed if force-enabled.

**Configuration:**
```toml
[tools]
claude = "yes"
elan = "auto"
vscode = "no"
```

### 6.3 Installation

Tools are installed into the `base` image during build, in priority order
(language tools before editors). The combined install script includes pinned
versions from a `pins.json` file.

**`bubble tools set TOOL yes|no|auto`** — configure a tool.

**VS Code extension auto-install:** When both `claude` and `vscode` tools are
enabled, the Claude Code VS Code extension (`anthropic.claude-code`) is
pre-installed in the base image.

### 6.4 Drift detection

A content-aware hash of the enabled tool set (tool names + script contents +
pinned versions) is stored in `~/.bubble/tools-hash`. On each `bubble open`, if
the current hash differs, trigger a background rebuild of the base image.

Similarly:
- VS Code commit hash (`~/.bubble/vscode-commit`) — rebuild if VS Code updates
- Customize script hash (`~/.bubble/customize-hash`) — rebuild if script changes

### 6.5 User customization

Users can place `~/.bubble/customize.sh` to run custom setup in all container
images. The script runs as root as the final build step.

---

## Stage 7 — Remote SSH hosts

### 7.1 `--ssh HOST`

Run the bubble on a remote machine instead of locally.

**Host specification formats:**
- `host`
- `user@host`
- `host:port`
- `user@host:port`

**Validation:** Hostname and user must match `[a-zA-Z0-9_][a-zA-Z0-9._-]*`
(prevents SSH option injection).

### 7.2 Remote deployment

On first use (or version mismatch), deploy bubble to the remote:
1. Bundle the local bubble package + dependencies into a tarball
2. SCP to `/tmp/bubble-remote/` on the remote
3. Verify: `PYTHONPATH=/tmp/bubble-remote python3 -m bubble --version`
4. Write version marker (`/tmp/bubble-remote/.version`)

The remote must have Python >= 3.10.

### 7.3 Remote open flow

1. Deploy bubble if needed
2. Run `bubble open --no-interactive --machine-readable <target>` on remote via SSH
3. Parse JSON result from stdout
4. Inject local SSH keys into the remote container
5. Set up GitHub auth tunnel (see Stage 10)
6. Write local SSH config with chained ProxyCommand:
   ```
   ProxyCommand ssh [options] user@host 'incus exec <runtime-target> -- su - user -c "nc localhost 22"'
   ```
   The remote reports `<runtime-target>` in the optional `container_target`
   field of its machine-readable result; older remotes fall back to `<name>`.
7. Register locally with `remote_host` field
8. Open editor locally (connects through the chained proxy)

### 7.4 Remote lifecycle routing

`pause`, `pop`, and `list` auto-route to the remote host when the registry
entry has a `remote_host` field. The command is forwarded via
`bubble <command>` on the remote.

### 7.5 Priority chain

```
--local > --ssh HOST > --cloud > [cloud] default > [remote] default_host
```

`--local` forces local execution, overriding all remote/cloud config.

---

## Stage 8 — Cloud provisioning (Hetzner)

### 8.1 Requirements

- `HCLOUD_TOKEN` environment variable (never stored)
- `hcloud` Python package (optional dependency)

### 8.2 Commands

**`bubble cloud provision [--type TYPE] [--location LOC]`**

1. Generate ed25519 SSH keypair at `~/.bubble/cloud_key` (mode 0600)
2. Register key with Hetzner API
3. Create server with cloud-init that:
   - Installs Incus via Zabbly
   - Runs `incus admin init --auto`
   - Installs idle auto-shutdown timer
4. Wait for server to be SSH-reachable and cloud-init complete
5. Save state to `~/.bubble/cloud.json`

**State file:** `~/.bubble/cloud.json`
```json
{
  "provider": "hetzner",
  "server_id": 12345,
  "server_name": "bubble-cloud",
  "ipv4": "1.2.3.4",
  "server_type": "cx43",
  "location": "fsn1",
  "ssh_key_id": 67890
}
```

**`bubble cloud destroy [-f]`** — destroy server, clean up SSH key from Hetzner.

**`bubble cloud status`** — show server status.

**`bubble cloud stop`** — power off (stops billing).

**`bubble cloud start`** — power on, wait for SSH.

**`bubble cloud ssh [ARGS]`** — SSH directly to cloud server.

### 8.3 Idle auto-shutdown

A systemd timer on the cloud server checks every 5 minutes. After
`idle_timeout` seconds (default 900) with no SSH connections AND low CPU, the
server powers off. Containers survive shutdown.

Running containers do NOT prevent shutdown — only active SSH connections and
high CPU load do.

### 8.4 `--cloud` flag

`bubble open --cloud <target>` auto-provisions or auto-starts the cloud server,
then uses the existing remote flow (Stage 7).

### 8.5 Cloud SSH options

When connecting to the cloud server, always use:
```
-i ~/.bubble/cloud_key -o IdentitiesOnly=yes
-o UserKnownHostsFile=~/.bubble/known_hosts -o StrictHostKeyChecking=accept-new
```

---

## Stage 9 — Relay (bubble-in-bubble)

### 9.1 Architecture

```
Container                              Host
────────                              ────
/usr/local/bin/bubble (stub)          bubble relay daemon
  → /bubble/relay.sock                ← ~/.bubble/relay.sock
  sends {"target": "...", "token": "..."}
  reads {"status": "...", "message": "..."}
```

### 9.2 Relay daemon

**macOS:** TCP listener on `127.0.0.1` (Unix sockets can't traverse Colima's
virtio-fs). Port saved to `~/.bubble/relay.port`.

**Linux:** Unix socket at `~/.bubble/relay.sock` (mode 0600).

**Managed via:** launchd (`com.bubble.relay-daemon`, KeepAlive) or systemd
(`bubble-relay.service`, Restart=always).

### 9.3 Request validation

1. **Token authentication:** Each container gets a relay token at creation time,
   stored in `~/.bubble/relay-tokens.json` (mode 0600). The token maps to a
   container name. Requests without a valid token are rejected.

2. **Target validation:**
   - No local paths (starting with `.`, `/`, `~`)
   - No CLI options (starting with `-`)
   - No `--path` flag
   - No shell metacharacters (`;|&$`\\(){}[]!#`)
   - No `..` path traversal
   - Must parse as a valid target
   - Owner and repo names must match `[a-zA-Z0-9._-]+`
   - Repo must exist in `~/.bubble/git/` (no new clones from containers)

3. **Rate limiting per container:** 3/minute, 10/10 minutes, 20/hour.
   Global: 30/hour.

4. **All requests logged** to `~/.bubble/relay.log`.

### 9.4 Request format

```json
{"target": "owner/repo/pull/123", "token": "hex_token"}
```

### 9.5 Response format

```json
{"status": "ok|error|unknown_repo|rate_limited", "message": "..."}
```

### 9.6 Relay action

On success, the daemon runs:
```
bubble open --local --no-clone --no-interactive <target>
```

`--no-clone` prevents creating new bare repos (TOCTOU protection — the
validation already confirmed the repo exists).

---

## Stage 10 — Credential forwarding and auth proxies

### 10.1 Claude Code config mounting

When `--ai-config` is enabled (default), mount specific items from
`~/.claude/` into `/home/user/.claude/` read-only:
- `CLAUDE.md`, `settings.json`, `skills/`, `keybindings.json`, `commands/`

Credential files (`.credentials.json`) are mounted by default. Disable with
`--no-claude-credentials` or set `claude.credentials = false` in config.

**Symlink safety:** Reject symlinks that escape `~/.claude/` to prevent
exposing arbitrary host files.

**Settings pre-population:** During container finalization, `~/.claude.json` is
written in all containers (not just those with AI task injection). Allowlisted
settings (theme, onboarding state) are copied from the host, project trust is
pre-configured for the container's project directory, and
`hasCompletedOnboarding` is set to skip the first-run wizard.

### 10.2 Codex config mounting

Similar to Claude. Config: `config.toml` (read-only). Credentials: `auth.json`
(mounted by default; disable via `--no-codex-credentials` or config).

### 10.3 Editor config mounting

**Emacs:**
- Config: `~/.config/emacs/` or `~/.emacs.d/` (read-only, first found)
  - Writable subdirectory overlays for: `elpa`, `eln-cache`, `straight`, `elpaca`, `auto-save-list`, `transient`, `.cache`
- Data: `~/.local/share/emacs/`, `~/.cache/emacs/` (read-write)

**Neovim:**
- Config: `~/.config/nvim/` (read-only)
- Data: `~/.local/share/nvim/`, `~/.local/state/nvim/`, `~/.cache/nvim/` (read-write)

### 10.4 GitHub auth proxy

An HTTP reverse proxy on the host provides GitHub authentication without
exposing the host's token. The access level is controlled by the unified
`github` security setting, which picks one level from a graduated escalation
ladder (see Security section).

**Port:** 7654 (default, configurable).

**Git flow:** Container git → `url.insteadOf` rewrites to
`http://127.0.0.1:7654/git/...` → proxy validates `X-Bubble-Token` header →
checks path matches allowed `owner/repo` → adds `Authorization` header →
forwards to `https://github.com` → returns response.

**gh CLI flow:** `gh` configured with `http_unix_socket: /bubble/gh-proxy.sock`
(via `GH_CONFIG_DIR=/etc/bubble/gh`) → sends requests through Unix socket →
proxy validates token → enforces access level (REST repo-scoping, GraphQL
allowlist validation) → adds real token → forwards to `https://api.github.com`.

**Token format:** `~/.bubble/auth-tokens.json`
```json
{
  "hex_token": {
    "container": "name",
    "owner": "owner",
    "repo": "repo",
    "graphql_read": "whitelisted",
    "graphql_write": "whitelisted"
  }
}

**Allowed paths (git smart HTTP only):**
- `GET /git/{owner}/{repo}[.git]/info/refs?service=git-upload-pack`
- `GET /git/{owner}/{repo}[.git]/info/refs?service=git-receive-pack`
- `POST /git/{owner}/{repo}[.git]/git-upload-pack`
- `POST /git/{owner}/{repo}[.git]/git-receive-pack`

**Access levels** (set via `bubble security set github <level>`):

| `github` level | Behavior |
|----------------|----------|
| `off` | No GitHub access at all |
| `basic` | Git push/pull only (proxy rewrites, repo-scoped) |
| `rest` | + repo-scoped REST API |
| `allowlist-read-graphql` | + allowlisted read-only GraphQL queries |
| `allowlist-write-graphql` (default) | + allowlisted GraphQL mutations |
| `write-graphql` | + arbitrary GraphQL, no allowlist filtering |
| `direct` | Inject the raw token into the container, no proxy |

**`direct` mode:** The host's `GH_TOKEN` and `GITHUB_TOKEN` environment
variables are injected into the container via `/etc/profile.d`. No proxy is
used — git and `gh` connect directly to GitHub. Network allowlisting permits
direct GitHub access (iptables allows `github.com`).

**GraphQL validation** (`allowlist-read-graphql` and `allowlist-write-graphql`
levels): GraphQL access is controlled by two independent axes — `graphql_read`
and `graphql_write` — each supporting `whitelisted`, `unrestricted`, or `none`
modes. In whitelisted mode, a lightweight tokenizer/parser validates structure
(single operation, single top-level field, no aliases/directives, no fragments
in mutations) and semantics. Read validation repo-scopes `repository` queries
via variables and verifies `node` queries via pre-flight ownership checks.
Write validation checks mutations against an allowlist with repo-scoping via
repositoryId comparison or pre-flight node ownership verification.

**REST security:** REST paths validated against `/repos/{owner}/{repo}/...`
(repo-scoped). API redirects (e.g., CI log downloads) followed with hardened
rules: GET/HEAD only, HTTPS only, allowlisted hosts
(`*.blob.core.windows.net`, `*.githubusercontent.com`), max 2 hops, auth
headers stripped. GitHub 4xx errors are passed through to clients.

**Security:**
- Path canonicalization: reject encoded separators, dot-segments, duplicate slashes
- Pinned to `github.com:443` with TLS verification
- Ignores `HTTPS_PROXY`/`ALL_PROXY` environment variables
- Rate limited: 60/minute, 600/hour per container
- Maximum request body: 256 MB

**Local containers:** Exposed via Incus proxy devices — TCP for git, Unix
socket for gh (`listen=unix:/bubble/gh-proxy.sock`).

**Remote containers:** SSH reverse tunnel forwards the local proxy port to the
remote host. Incus proxy devices on the remote expose both TCP and Unix socket
endpoints. Tunnel PID files in `~/.bubble/tunnels/`. One tunnel per remote
host (shared across containers).

**Daemon management:** launchd (`com.bubble.auth-proxy`) or systemd
(`bubble-auth-proxy.service`).

### 10.5 User mounts

Users can mount host directories into containers:

**CLI:** `--mount /host/path:/container/path[:ro|rw]` (repeatable, default: ro)

**Config:**
```toml
[[mounts]]
source = "/path/to/mount"
target = "/container/path"
mode = "ro"
exclude = ["subdir1", "subdir2"]
```

**Validation:**
- Source must exist on host
- No duplicate container targets
- No overlap with auto-mounts (Claude, editor, etc.)
- Rejected entirely when `security.user-mounts = "off"`

---

## Configuration

### Config file

**Location:** `~/.bubble/config.toml` (TOML format)

**Default config:**

```toml
editor = "vscode"

[runtime]
backend = "incus"
colima_cpu = <host_cpu_count>
colima_memory = 16
colima_disk = 60
colima_vm_type = "vz"

[images]
refresh = "weekly"

[network]
allowlist = [
  "github.com",
  "raw.githubusercontent.com",
  "release-assets.githubusercontent.com",
  "objects.githubusercontent.com",
  "codeload.githubusercontent.com",
]

[relay]
enabled = false
port = 7653

[remote]
default_host = ""

[cloud]
provider = "hetzner"
server_type = ""
location = "fsn1"
server_name = "bubble-cloud"
default = false

[ai]
preferred = "claude"
autonomy = "plan"
second_opinion = "auto"
second_opinion_provider = "codex"

[claude]
credentials = true

[codex]
credentials = true

[security]
# All settings default to "auto"

[tools]
# Tool overrides: tool_name = "yes"|"no"|"auto"
```

Config is deep-merged with defaults — user settings override defaults, missing
keys inherit defaults.

Configuration is managed through dedicated subcommands rather than a generic
get/set interface:

- `bubble tools set TOOL yes|no|auto` — configure tool installation
- `bubble ai credentials on|off [--provider claude|codex]` — toggle AI credential mounting
- `bubble security set NAME on|off|auto` — configure security settings
- `bubble config set KEY VALUE` — set security settings (alias)
- `bubble config symlink-ai-projects` — symlink AI projects directory

---

## Security

### Security settings

Most settings are individually configurable with three values: `auto`, `on`,
`off`. The `github` setting uses graduated named levels (see auth proxy
section) and `shared-cache` accepts an additional `overlay` value.

| Setting | Auto default | Description |
|---------|-------------|-------------|
| `shared-cache` | on | Writable shared mounts (mathlib cache) — `on`, `off`, or `overlay`. See [Lean 4 hook](#22-lean-4-hook) security note |
| `user-mounts` | on | `--mount` flag support |
| `git-manifest-trust` | on | Auto-clone Lake manifest dependencies |
| `claude-credentials` | on | Mount Claude credentials into containers |
| `codex-credentials` | on | Mount Codex credentials into containers |
| `github` | allowlist-write-graphql | Unified GitHub access level — graduated from `off` through `basic`, `rest`, `allowlist-read-graphql`, `allowlist-write-graphql`, `write-graphql`, to `direct` (see [auth proxy](#104-github-auth-proxy)) |
| `relay` | on | Bubble-in-bubble relay |
| `host-key-trust` | on | Disable SSH StrictHostKeyChecking |

**When set to `auto`:** A reminder is printed on each invocation directing the
user to `bubble security`. Suppressed by `BUBBLE_QUIET_SECURITY=1`.

**Commands:**
- `bubble security` — show full security posture
- `bubble security set NAME VALUE` — set individual setting (most accept `on|off|auto`; `github` accepts named levels; `shared-cache` also accepts `overlay`)
- `bubble security permissive` — set all to `on`
- `bubble security lockdown` — set all to `off`
- `bubble security default` — reset all to `auto`

**GitHub network access:** Direct GitHub network access (via iptables) is only
allowed when `github` is set to `direct`. At all other levels, iptables blocks
direct GitHub traffic and forces it through the auth proxy on loopback, which
enforces rate limits and (for levels below `write-graphql`) repo-scoping.

---

## Additional commands

These commands support infrastructure management and are not core to the
container lifecycle, but a complete implementation should include them:

- `bubble doctor` — check system health (Incus, Colima, SSH config, etc.)
- `bubble network apply NAME` — apply network allowlist to a container
- `bubble network remove NAME` — remove network restrictions
- `bubble automation install` — install periodic automation jobs
- `bubble automation remove` — remove automation jobs
- `bubble automation status` — show automation status
- `bubble remote set-default HOST` — set default remote SSH host
- `bubble remote clear-default` — clear default remote host
- `bubble remote status` — show remote configuration and list remote bubbles
- `bubble gh status` — show GitHub authentication status
- `bubble completion <shell>` — output shell completion script (`bash`, `zsh`, `fish`); `--install` writes to a persistent location
- `bubble ai set autonomy read|plan|implement|pr|merge` — set AI autonomy level
- `bubble ai set second-opinion auto|on|off` — toggle second-opinion provider
- `bubble ai status` — show AI provider settings and credential status

---

## Data locations summary

| Path | Contents |
|------|----------|
| `~/.bubble/config.toml` | User settings |
| `~/.bubble/git/github.com/<owner>/<repo>.git` | Host-global bare repo mirrors |
| `~/.bubble/locks/git/<repository-hash>.lock` | Per-repo file locks |
| `~/.bubble/repos.json` | Learned repo short name mappings |
| `~/.bubble/registry.json` | Bubble state tracking |
| `~/.bubble/relay.sock` | Relay daemon Unix socket (Linux) |
| `~/.bubble/relay.port` | Relay daemon TCP port (macOS) |
| `~/.bubble/relay-tokens.json` | Relay auth tokens (mode 0600) |
| `~/.bubble/relay.log` | Relay request log |
| `~/.bubble/auth-tokens.json` | Auth proxy tokens (mode 0600) |
| `~/.bubble/auth-proxy.port` | Auth proxy TCP port |
| `~/.bubble/auth-proxy.log` | Auth proxy request log |
| `~/.bubble/artifact-cache/` | Host-global GET-only upstream response cache |
| `~/.bubble/artifact-cache-tokens.json` | Per-container cache route capabilities (mode 0600) |
| `~/.bubble/artifact-cache.endpoint` | Artifact-cache daemon bridge endpoint |
| `~/.bubble/artifact-cache.log` | Artifact-cache request log |
| `~/.bubble/tunnels/` | SSH tunnel PID files |
| `~/.bubble/mathlib-cache/` | Shared mathlib cache |
| `~/.bubble/vscode-commit` | VS Code commit hash in current base image |
| `~/.bubble/tools-hash` | Hash of installed tools + scripts |
| `~/.bubble/customize.sh` | User customization script |
| `~/.bubble/customize-hash` | Hash of customize.sh |
| `~/.bubble/cloud.json` | Hetzner Cloud server state |
| `~/.bubble/cloud_key` | SSH private key for cloud (ed25519, mode 0600) |
| `~/.bubble/cloud_key.pub` | SSH public key for cloud |
| `~/.bubble/known_hosts` | SSH known_hosts for cloud |
| `~/.bubble/ai-projects/` | AI provider session state for containers |
| `~/.ssh/config.d/bubble` | Auto-managed SSH config entries |

---

## External commands

The implementation shells out to these external tools:

| Command | Used for |
|---------|----------|
| `incus` | Container lifecycle, exec, file push, image management |
| `git` | Bare repo management, clone, checkout, status |
| `ssh` | Remote host commands, tunnels |
| `scp` | Remote deployment |
| `code` | VS Code CLI (version detection, editor launch) |
| `gh` | GitHub API queries (PR metadata, issue/PR detection) |
| `ssh-keygen` | Cloud SSH key generation |
| `launchctl` | macOS automation (launchd) |
| `systemctl` | Linux automation (systemd) |
| `colima` | macOS VM management |
| `iptables` / `ip6tables` | Network allowlisting (inside containers) |

---

## What this spec does NOT prescribe

- Language, runtime, or framework
- Internal module/package structure
- Concurrency model or async strategy
- Data structures or algorithms
- How to test it
- Error message wording (only error conditions and categories)

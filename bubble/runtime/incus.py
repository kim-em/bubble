"""Incus container runtime implementation."""

from __future__ import annotations

import grp
import json
import os
import platform
import pwd
import socket
import subprocess
import tempfile
import time
from collections.abc import Callable
from datetime import datetime, timezone

from .base import ContainerInfo, ContainerRuntime

# Number of attempts and base backoff for transient incusd errors. Under
# heavy host load the incusd REST socket intermittently drops requests
# ("EOF", "connection refused"); these are not real failures, just the
# daemon being momentarily overwhelmed. Retrying with backoff keeps bubble
# working on busy machines (e.g. a shared box running many builds).
_TRANSIENT_RETRIES = 5
_TRANSIENT_BACKOFF_BASE = 0.5  # seconds: 0.5, 1, 2, 4, 8


def _is_transient_incus_error(text: str) -> bool:
    """True if *text* looks like a transient incusd connection hiccup.

    These are socket-level failures talking to incusd, distinct from real
    errors like "Instance not found" or "Device doesn't exist" which must
    surface immediately.
    """
    if not text:
        return False
    low = text.lower()
    # Examples seen under load:
    #   Error: Put "http://unix.socket/1.0/instances/x": EOF
    #   Error: Get "http://unix.socket/1.0/...": EOF
    #   Error: Put "http://unix.socket/...": read ...: connection reset by peer
    if "unix.socket" in low and ("eof" in low or "connection reset" in low):
        return True
    if "connection refused" in low and "unix.socket" in low:
        return True
    return False


class IncusError(subprocess.CalledProcessError, RuntimeError):
    """Error from an incus command.

    Inherits from both CalledProcessError (for returncode/cmd/stderr fields)
    and RuntimeError (so ``except RuntimeError`` catches it, matching the
    ContainerRuntime exception contract).
    """

    def __str__(self):
        detail = (self.stderr or self.stdout or "").strip()
        base = f"incus {' '.join(self.cmd[1:])} failed (exit {self.returncode})"
        if detail:
            return f"{base}: {detail}"
        return base


def _notice(message: str) -> None:
    """Tell the operator something about the launch. On stdout, like bubble's progress lines
    (a caller that streams only stdout still shows it), and on a line of its own, since the
    caller has usually just printed "Launching container..."."""
    print(f"\nbubble: {message}", flush=True)


def _error_detail(e: Exception) -> str:
    """The first line of what incus printed for *e*, or *e* itself."""
    if isinstance(e, IncusError):
        for line in (e.stderr or e.stdout or "").splitlines():
            if line.strip():
                return line.strip()
    return str(e)


class _IdmapConflict(ValueError):
    """An instance's raw.idmap already uses the operator's ids in a way bubble will not override."""


def _parse_id_range(text: str) -> tuple[int, int]:
    """`N` or `N-M` as Incus reads it (unsigned 32-bit decimal ids)."""
    low, sep, high = text.partition("-")
    if not (low.isascii() and low.isdigit()) or (sep and not (high.isascii() and high.isdigit())):
        raise ValueError(text)
    start = int(low)
    end = int(high) if sep else start
    if not start <= end < 2**32:
        raise ValueError(text)
    return start, end


def _parse_idmap(value: str) -> list[tuple[str, tuple[str, ...], int, int, int]]:
    """raw.idmap as (line, kinds, host start, container start, size) entries; `both` has the
    kinds uid and gid. Raises _IdmapConflict for anything Incus would not parse."""
    entries = []
    for line in value.split("\n"):
        if line == "":
            continue
        parts = line.split(" ")  # as Incus does: other whitespace is an invalid line
        try:
            if len(parts) != 3 or parts[0] not in ("uid", "gid", "both"):
                raise ValueError(line)
            (h0, h1), (n0, n1) = _parse_id_range(parts[1]), _parse_id_range(parts[2])
            if h1 - h0 != n1 - n0:
                raise ValueError(line)
        except ValueError:
            raise _IdmapConflict(f"cannot read the raw.idmap line {line.strip()!r}") from None
        kinds = ("uid", "gid") if parts[0] == "both" else (parts[0],)
        entries.append((line, kinds, h0, n0, h1 - h0 + 1))
    return entries


def _merge_idmap(existing: str, wanted: list[tuple[str, int, int]]) -> str | None:
    """The raw.idmap that maps each (kind, host id, container id) in *wanted* onto *existing*
    (the instance's effective map, often a profile's), or None when *existing* already maps
    all of *wanted*. Raises _IdmapConflict whenever the outcome is not obvious, and bubble then
    leaves the map alone.

    An empty map gets our lines. A map whose every line is a single-id identity line for one
    of our host ids (`uid N N`, `gid M M`) is replaced: that is exactly what incus-user writes
    into a restricted project's default profile for its owner, whose `user` is not N inside.
    Otherwise *existing* is kept verbatim and in order and our lines are appended, but only if
    no entry overlaps another (Incus resolves overlaps by order and splits entries, so the
    text would not say what is mapped) and none touches our host ids or `user`'s ids, unless
    it maps them exactly as wanted."""
    entries = _parse_idmap(existing)
    hosts = {(kind, host) for kind, host, _ in wanted}
    exact = {(kinds[0], h, n) for _, kinds, h, n, size in entries if size == 1}
    if (
        not set(wanted) <= exact
        and entries
        and all(
            size == 1 and host == ns and len(kinds) == 1 and (kinds[0], host) in hosts
            for _, kinds, host, ns, size in entries
        )
    ):
        entries = []
    for i, (line, kinds, host, ns, size) in enumerate(entries):
        for other_line, other_kinds, o_host, o_ns, o_size in entries[i + 1 :]:
            if set(kinds) & set(other_kinds) and (
                host < o_host + o_size
                and o_host < host + size
                or ns < o_ns + o_size
                and o_ns < ns + size
            ):
                raise _IdmapConflict(f"its raw.idmap lines {line!r} and {other_line!r} overlap")
    covered = set()
    for line, kinds, host, ns, size in entries:
        for want in wanted:
            want_kind, want_host, want_ns = want
            if want_kind not in kinds:
                continue
            has_host = host <= want_host < host + size
            if has_host and ns + (want_host - host) == want_ns:
                covered.add(want)
            elif has_host or ns <= want_ns < ns + size:
                raise _IdmapConflict(
                    f"its raw.idmap line {line!r} already maps {want_kind} {want_host} or "
                    f"{want_kind} {want_ns} differently"
                )
    if covered == set(wanted):
        return None
    lines = [line for line, *_ in entries]
    lines += [f"{kind} {host} {ns}" for kind, host, ns in wanted if (kind, host, ns) not in covered]
    return "\n".join(lines)


_SUBUID = "/etc/subuid"
_SUBGID = "/etc/subgid"


def _subid_number(text: str) -> int | None:
    """An unsigned 32-bit decimal as Go's strconv.ParseUint(text, 10, 32) reads it, else None."""
    if not (text.isascii() and text.isdigit()) or len(text.lstrip("0")) > 10:
        return None
    value = int(text)
    return value if value < 2**32 else None


def _root_subid_ranges(text: str, owner: str | None = None) -> list[tuple[int, int]]:
    """root's (start, count) ranges in an /etc/subuid or /etc/subgid text, read as Incus does
    (shared/idmap getFromShadow): the text before any `#`; owners compared case-insensitively;
    at least three `:` fields; start and count unsigned 32-bit decimals, untrimmed, else the
    line is skipped. The lines for `root` count, or, only when there are none (a zero-length
    one counts as one), the lines for `0`; *owner* forces one spelling. A non-empty line with
    fewer than three fields makes Incus reject the whole file, so it delegates nothing."""
    by_owner: dict[str, list[tuple[int, int]]] = {"root": [], "0": []}
    for line in text.splitlines():
        content = line.split("#", 1)[0]
        if not content:
            continue
        parts = content.split(":")
        if len(parts) < 3:
            return []
        name = parts[0].lower()
        if name not in by_owner:
            continue
        start, count = _subid_number(parts[1]), _subid_number(parts[2])
        if start is None or count is None:
            continue
        by_owner[name].append((start, count))
    if owner is not None:
        ranges = by_owner[owner]
    else:
        ranges = by_owner["root"] or by_owner["0"]
    return [(start, count) for start, count in ranges if count > 0]


def _subid_allows(text: str, wanted: int) -> bool:
    """Whether an /etc/subuid or /etc/subgid text delegates *wanted* to root (the Incus daemon)."""
    return any(start <= wanted < start + count for start, count in _root_subid_ranges(text))


def _subid_has_root_range(path: str) -> bool:
    """Whether a subid file gives root a range of at least 65536 ids (Incus's base map)."""
    try:
        with open(path) as f:
            text = f.read()
    except (OSError, UnicodeDecodeError):
        return False
    # Only `root` lines: a `root:` line added to a file that spells root `0` would hide the
    # `0` lines from Incus, base range included.
    return any(count >= 65536 for _, count in _root_subid_ranges(text, owner="root"))


def _subid_missing(uid: int, gid: int) -> list[tuple[str, int]]:
    """(file, id) for each of the operator's ids that /etc/subuid or /etc/subgid does not
    delegate to root. Only a positive delegation counts: a file that is missing or cannot be
    read delegates nothing, and that host gets master's unmapped launch."""
    missing = []
    for path, wanted in ((_SUBUID, uid), (_SUBGID, gid)):
        try:
            with open(path) as f:
                text = f.read()
        except (OSError, UnicodeDecodeError):
            text = ""
        if not _subid_allows(text, wanted):
            missing.append((path, wanted))
    return missing


# Groups whose id must never be handed to a container: membership in them is host root, or
# close to it (the Incus and LXD admin sockets, sudo, docker, disk, shadow, logs).
_PRIVILEGED_GROUPS = frozenset(
    {
        "root",
        "incus-admin",
        "incus",
        "lxd",
        "sudo",
        "wheel",
        "admin",
        "adm",
        "docker",
        "disk",
        "shadow",
        "kvm",
        "libvirt",
        "systemd-journal",
    }
)
_INCUS_SOCKETS = (
    "/var/lib/incus/unix.socket",
    "/run/incus/unix.socket",
    "/var/snap/incus/common/incus/unix.socket",
)


def _privileged_gids(sockets: tuple[str, ...] = ()) -> set[int]:
    """Group ids that must never be mapped; *sockets* are further Incus sockets in use."""
    gids = {0}
    for name in _PRIVILEGED_GROUPS:
        try:
            gids.add(grp.getgrnam(name).gr_gid)
        except KeyError:
            pass
    extra = [os.environ.get("INCUS_SOCKET") or ""]
    if os.environ.get("INCUS_DIR"):
        extra.append(os.path.join(os.environ["INCUS_DIR"], "unix.socket"))
    for path in (*_INCUS_SOCKETS, *extra, *sockets):
        if not path:
            continue
        try:
            gids.add(os.stat(path).st_gid)
        except OSError:
            pass
    return gids


def _is_incusd(pid: object) -> bool:
    """Whether *pid* is an incusd process on this host: the daemon reports its pid, and a
    socket forwarded from another machine or namespace names a process we cannot see here."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        with open(f"/proc/{pid}/comm") as f:
            # NixOS runs the daemon through a wrapper, which renames the binary.
            return f.read().strip() in ("incusd", ".incusd-wrapped")
    except OSError:
        return False  # including /proc mounted hidepid: not provably local


class IncusRuntime(ContainerRuntime):
    """Container runtime using Incus.

    The optional ``remote`` constructor argument names a non-default
    Incus remote that all resource references will be prefixed with
    (e.g. ``"bubble-colima"`` on macOS).  When empty, container/image
    names are passed through unchanged and the user's current default
    remote applies — bubble does not switch it.
    """

    def __init__(self, remote: str = ""):
        self._remote = remote
        self._daemon_local: bool | None = None
        self._sockets: tuple[str, ...] = ()

    def qualify(self, name: str) -> str:
        """Prefix *name* with our remote if one is configured.

        Names that already contain ``:`` are assumed to be explicitly
        qualified by the caller and pass through unchanged.
        """
        if self._remote and ":" not in name:
            return f"{self._remote}:{name}"
        return name

    def _q(self, name: str) -> str:
        # Internal alias matching the public method, kept short so call sites
        # stay readable.
        return self.qualify(name)

    def _run_subprocess(
        self, cmd: list[str], *, capture: bool = True
    ) -> subprocess.CompletedProcess:
        """Run *cmd*, retrying on transient incusd connection errors.

        Returns the CompletedProcess (does not raise on nonzero exit — the
        caller decides). Retries only when the daemon socket hiccups under
        load; real nonzero exits (bad args, missing instance, etc.) return
        immediately so callers see the actual error.
        """
        last: subprocess.CompletedProcess | None = None
        for attempt in range(_TRANSIENT_RETRIES):
            try:
                result = subprocess.run(
                    cmd,
                    capture_output=capture,
                    text=True,
                    check=False,
                    stdin=subprocess.DEVNULL,
                )
            except FileNotFoundError:
                from ..setup import _ensure_dependencies

                _ensure_dependencies()
                # _ensure_dependencies exits if incus is missing; if we get
                # here it was installed, so retry this attempt once.
                result = subprocess.run(
                    cmd,
                    capture_output=capture,
                    text=True,
                    check=False,
                    stdin=subprocess.DEVNULL,
                )
            last = result
            if result.returncode == 0:
                return result
            stderr = result.stderr or ""
            if attempt < _TRANSIENT_RETRIES - 1 and _is_transient_incus_error(stderr):
                time.sleep(_TRANSIENT_BACKOFF_BASE * (2**attempt))
                continue
            return result
        assert last is not None  # loop runs at least once
        return last

    def _run(self, args: list[str], check: bool = True, capture: bool = True) -> str:
        """Run an incus command (with transient-error retry)."""
        cmd = ["incus"] + args
        result = self._run_subprocess(cmd, capture=capture)
        if check and result.returncode != 0:
            raise IncusError(result.returncode, cmd, result.stdout, result.stderr)
        return (result.stdout or "").strip() if capture else ""

    def _run_json(self, args: list[str]) -> dict | list:
        """Run an incus command and parse JSON output."""
        output = self._run(args + ["--format=json"])
        if not output:
            return {}
        try:
            return json.loads(output)
        except json.JSONDecodeError as e:
            raise RuntimeError(f"Invalid JSON from incus {' '.join(args)}: {e}") from None

    def is_available(self) -> bool:
        try:
            self._run(["version"])
            return True
        except (subprocess.CalledProcessError, FileNotFoundError):
            return False

    def launch(self, name: str, image: str, *, map_user: bool = False, **kwargs) -> ContainerInfo:
        """Launch a container from *image*.

        With *map_user* (bubble's own containers; image builds leave it off), the operator's uid
        and primary gid are mapped onto the container's `user` with raw.idmap, so that files the
        operator mounts in belong to `user`, as they do under Colima. This happens only on the
        host's own daemon, never for root or a privileged group, and only when /etc/subuid and
        /etc/subgid delegate those ids to root; otherwise, and whenever Incus will not apply
        the map, the container is launched exactly as without it.

        Disks stay plain mounts either way (see add_disk): the map is what makes the operator's
        files `user`'s, and without it they show as nobody, as they always have. Container root
        remains an unprivileged id on the host: the map adds the operator's ids, never root's."""
        plain = ":" in name or ":" in image  # explicitly qualified: another remote, maybe
        ids = self._mappable_ids() if map_user and not plain and self._is_local_daemon() else None
        if ids is None:
            self._run(["launch", self._q(image), self._q(name)])
            return self._get_info(name)
        self._run(["init", self._q(image), self._q(name)])
        mapped = self._set_user_idmap(name, *ids)
        try:
            self._run(["start", self._q(name)])
        except IncusError as e:
            if not mapped:
                raise
            # A map the host will not apply fails here, at start (newuidmap checks the subid
            # files then), as a bare "Failed to run: ... forklxc ...: exit status 1". So any
            # failed start with our map is retried once without it, which is a plain launch.
            if not self._unmap_after_failed_start(name):
                return self._get_info(name)
            _notice(
                f"{name} did not start with your ids mapped ({_error_detail(e)}); starting it "
                "without the mapping, so files you mount in belong to nobody."
            )
            self._run(["start", self._q(name)])
        return self._get_info(name)

    def _unmap_after_failed_start(self, name: str) -> bool:
        """Remove our raw.idmap from a container whose start just failed. Incus cleans up a
        failed start with a "stop" operation, during which it reports the container as Running
        (or Ready) and refuses config changes, so first wait (bounded) until it is either
        Stopped, or running with a live init process (a start whose success was not reported:
        the map is then in force, and False means there is nothing to undo)."""
        deadline = time.monotonic() + 60
        while True:
            try:
                state = self._instance_state(name)
                if state == "live":
                    return False
                if state == "stopped":
                    # Checked each time: an unset whose response was lost has still happened.
                    if self._run(["config", "get", self._q(name), "raw.idmap"]):
                        self._run(["config", "unset", self._q(name), "raw.idmap"])
                    return True
            except IncusError:
                if time.monotonic() > deadline:
                    raise
            if time.monotonic() > deadline:
                raise RuntimeError(f"{name} did not settle after a failed start")
            time.sleep(1)

    def _instance_state(self, name: str) -> str:
        """ "stopped", "live" (running with an init process), or "" while Incus is busy.
        Full state (not --fast): only that shows the init pid."""
        data = self._run_json(["list", self._q(name)])
        for c in data if isinstance(data, list) else []:
            if c.get("name") != name.split(":", 1)[-1]:
                continue
            status = c.get("status") or ""
            pid = (c.get("state") or {}).get("pid") or 0
            if status == "Stopped":
                return "stopped"
            if status in ("Running", "Ready") and pid > 0:
                return "live"
        return ""

    def _is_local_daemon(self) -> bool:
        """Whether the containers we create live on this host, under this host's ids. A
        configured remote (Colima on macOS) never does. Otherwise the client's default remote
        must be a unix socket, and the daemon must say it is not clustered (a cluster may place
        the instance on another member) and is named after this host (a standalone daemon
        reports its hostname, so a socket forwarded from a VM, for instance via INCUS_SOCKET,
        does not pass). Anything uncertain counts as not local. Cached."""
        if self._remote or platform.system() != "Linux":
            return False
        if self._daemon_local is None:
            try:
                default = self._run(["remote", "get-default"]).strip()
                remotes = json.loads(self._run(["remote", "list", "--format", "json"]) or "{}")
                entry = remotes.get(default) or {}
                addrs = entry.get("Addrs") or [entry.get("Addr") or ""]
                local = bool(addrs) and all(str(a).startswith("unix:") for a in addrs)
                # As Incus parses them: "unix:" then an optional "//" (an empty path is the
                # default socket, which _INCUS_SOCKETS covers).
                self._sockets = tuple(
                    p
                    for a in addrs
                    if str(a).startswith("unix:")
                    and (p := str(a).removeprefix("unix:").removeprefix("//"))
                )
                if local:
                    env = (json.loads(self._run(["query", "/1.0"]) or "{}") or {}).get(
                        "environment"
                    ) or {}
                    local = (
                        env.get("server_clustered") is False
                        and env.get("server_name") == socket.gethostname()
                        and _is_incusd(env.get("server_pid"))
                    )
                self._daemon_local = local
            except (IncusError, ValueError, AttributeError, TypeError):
                self._daemon_local = False
        return self._daemon_local

    @staticmethod
    def _operator_ids(sockets: tuple[str, ...] = ()) -> tuple[int, int] | None:
        """The operator's uid and primary gid, or None when they must not be mapped.

        The gid is the account's primary group from the passwd database, not the process's
        current gid, which under `newgrp incus-admin` or `sg` is that group. Root is never
        mapped, nor a privileged group (incus-admin, sudo, docker, the Incus socket's group,
        ...): a container whose `user` is host uid or gid 0 owns, and can make setuid or
        setgid, host-root files on every writable mount, and a privileged group's id is that
        group's access."""
        uid = os.getuid()
        if uid == 0 or os.geteuid() == 0:
            _notice(
                "running as root, so files you mount into the container are not mapped onto "
                "its user (bubble never maps host root into a container)."
            )
            return None
        try:
            gid = pwd.getpwuid(uid).pw_gid
        except KeyError:
            return None
        if gid in _privileged_gids(sockets):
            _notice(
                f"your primary group (gid {gid}) is a privileged group, so files you mount "
                "into the container are not mapped onto its user."
            )
            return None
        return uid, gid

    def _mappable_ids(self) -> tuple[int, int] | None:
        """_operator_ids, when the subid files let the Incus daemon map them; else a hint."""
        ids = self._operator_ids(self._sockets)
        if ids is None:
            return None
        missing = _subid_missing(*ids)
        if missing:
            message = (
                "files you mount into the container will belong to nobody inside it, because "
                f"{' and '.join(path for path, _ in missing)} do not let Incus map your ids "
                "onto the container's user."
            )
            if all(_subid_has_root_range(path) for path, _ in missing):
                # Named only for a file that already gives root its base range: a file holding
                # nothing but this line would leave Incus with no range at all.
                adds = " and ".join(f"the line root:{i}:1 to {path}" for path, i in missing)
                message += f" To allow it, an administrator can add {adds}."
            _notice(message)
            return None
        return ids

    def _container_user_ids(self, name: str) -> tuple[int, int] | None:
        """The uid and gid of the image's `user` account, read from the stopped container's
        /etc/passwd; None when it has none. Not a constant: on an Ubuntu image the stock
        `ubuntu` account holds 1000 and `useradd user` lands on 1001."""
        # Pulled into a private directory, not to `-`: the client treats an existing `-`
        # in the working directory as the destination.
        with tempfile.TemporaryDirectory(prefix="bubble-passwd-") as tmp:
            dest = os.path.join(tmp, "passwd")
            self._run(["file", "pull", f"{self._q(name)}/etc/passwd", dest])
            with open(dest, "rb") as f:
                passwd = f.read(1 << 20).decode("utf-8", errors="replace")
        for line in passwd.splitlines():
            parts = line.split(":")
            if len(parts) >= 4 and parts[0] == "user":
                ids = parts[2], parts[3]
                if all(
                    i.isascii() and i.isdigit() and len(i) <= 10 and 0 < int(i) < 2**32 - 1
                    for i in ids
                ):
                    return int(ids[0]), int(ids[1])
                return None
        return None

    def _set_user_idmap(self, name: str, uid: int, gid: int) -> bool:
        """Map host *uid*/*gid* onto the stopped container's `user`, keeping the rest of its
        effective raw.idmap. True when the instance now carries our raw.idmap; False when it
        was left as created (already mapped by a profile, or not mappable, with a notice)."""
        try:
            ids = self._container_user_ids(name)
        except (IncusError, OSError) as e:
            _notice(
                f"could not read /etc/passwd from {name} ({_error_detail(e)}), so files you "
                "mount into it are not mapped onto its user."
            )
            return False
        if ids is None or 0 in ids:
            return False
        wanted = [("uid", uid, ids[0]), ("gid", gid, ids[1])]
        try:
            privileged = self._run(
                ["config", "get", "--expanded", self._q(name), "security.privileged"]
            )
        except IncusError as e:
            _notice(f"files you mount into {name} are not mapped onto its user: {_error_detail(e)}")
            return False
        if privileged.strip().lower() in ("true", "1", "yes", "on"):
            # Incus builds no idmap for a privileged container, so raw.idmap would do nothing.
            _notice(
                f"{name} is a privileged container (security.privileged, from a profile), so "
                "bubble does not map your ids onto its user; its profile decides file ownership."
            )
            return False
        try:
            existing = self._run(["config", "get", "--expanded", self._q(name), "raw.idmap"])
            merged = _merge_idmap(existing, wanted)
        except (IncusError, _IdmapConflict) as e:
            _notice(f"files you mount into {name} are not mapped onto its user: {_error_detail(e)}")
            return False
        if merged is None:
            return False
        try:
            self._run(["config", "set", self._q(name), f"raw.idmap={merged}"])
        except IncusError as e:
            # The update may have been applied even though the command failed (a lost
            # response): what the instance now carries decides.
            try:
                applied = self._run(["config", "get", self._q(name), "raw.idmap"]) == merged
            except IncusError:
                applied = True  # unknown: treat as set, so a failed start is undone
            if not applied:
                _notice(
                    f"files you mount into {name} are not mapped onto its user: {_error_detail(e)}"
                )
            return applied
        return True

    @staticmethod
    def _parse_container(c: dict) -> ContainerInfo:
        """Parse Incus container JSON into ContainerInfo."""
        ipv4 = None
        state = c.get("state") or {}
        network = state.get("network") or {}
        eth0 = network.get("eth0") or {}
        for addr in eth0.get("addresses", []):
            if addr["family"] == "inet":
                ipv4 = addr["address"]
                break
        disk_usage = None
        disk = state.get("disk") or {}
        root = disk.get("root") or {}
        if root.get("usage"):
            disk_usage = root["usage"]

        def _parse_ts(key: str) -> datetime | None:
            raw = c.get(key)
            if not raw or raw.startswith("0001-"):
                return None
            # Incus uses RFC 3339 with nanoseconds; truncate to microseconds
            raw = raw.rstrip("Z")
            if "." in raw:
                base, frac = raw.split(".", 1)
                raw = f"{base}.{frac[:6]}"
            return datetime.fromisoformat(raw).replace(tzinfo=timezone.utc)

        state_map = {"Running": "running", "Stopped": "stopped", "Frozen": "frozen"}
        return ContainerInfo(
            name=c["name"],
            state=state_map.get(c["status"], c["status"].lower()),
            ipv4=ipv4,
            image=(c.get("config") or {}).get("volatile.base_image"),
            disk_usage=disk_usage,
            created_at=_parse_ts("created_at"),
            last_used_at=_parse_ts("last_used_at"),
        )

    def _get_info(self, name: str) -> ContainerInfo:
        """Get info for a single container.

        Passes the remote scope and the name filter as *separate*
        arguments (``incus list <remote>: name=<name>``). Concatenating
        them into one token (``incus list <remote>:<name>``) breaks on
        recent incus versions: a ``list`` argument that doesn't end in
        ``:`` is treated as a name filter on the *default* remote, so it
        matches nothing on a non-default remote (e.g. ``bubble-colima``
        on macOS). The bare ``<remote>:`` token reliably scopes the list
        to the remote, the same way the no-name path in
        ``list_containers`` already relies on.

        ``name=<name>`` is matched as a substring on some incus versions,
        so we still confirm an exact name match before returning.
        """
        scope = [self._q("")] if self._remote else []
        data = self._run_json(["list", *scope, f"name={name}"])
        if isinstance(data, list):
            for c in data:
                if c.get("name") == name:
                    return self._parse_container(c)
        raise RuntimeError(f"Container '{name}' not found")

    def list_containers(self, fast: bool = True) -> list[ContainerInfo]:
        # When a remote is set, pass "remote:" with no name so list scopes
        # to that remote rather than the user's default.
        args = ["list", self._q("")] if self._remote else ["list"]
        if fast:
            args.append("--fast")
        data = self._run_json(args)
        if not isinstance(data, list):
            return []
        return [self._parse_container(c) for c in data]

    def start(self, name: str):
        self._run(["start", self._q(name)])

    def stop(self, name: str):
        self._run(["stop", self._q(name)])

    def freeze(self, name: str):
        self._run(["pause", self._q(name)])

    def unfreeze(self, name: str):
        self._run(["start", self._q(name)])  # unpauses a frozen container

    def delete(self, name: str, force: bool = False):
        args = ["delete", self._q(name)]
        if force:
            args.append("--force")
        self._run(args)

    def exec(self, name: str, command: list[str], *, input: str | None = None, **kwargs) -> str:
        args = ["exec", self._q(name), "--"]
        args.extend(command)
        cmd = ["incus"] + args
        # When *input* is provided we pipe it through stdin so secrets stay
        # out of the container's argv (process list).  Otherwise we close
        # stdin so subprocesses don't inherit our terminal.
        run_kwargs: dict = {"capture_output": True, "text": True}
        if input is None:
            run_kwargs["stdin"] = subprocess.DEVNULL
        else:
            run_kwargs["input"] = input
        result = subprocess.run(cmd, **run_kwargs)
        if result.returncode != 0:
            raise IncusError(result.returncode, cmd, result.stdout, result.stderr)
        return result.stdout.strip()

    def exec_streaming(
        self,
        name: str,
        command: list[str],
        *,
        on_line: Callable[[str], None] | None = None,
    ) -> str:
        """Execute a command with true line-by-line streaming.

        When *on_line* is provided, stdout is streamed line by line and
        each line is passed to the callback as it arrives.  When *on_line*
        is ``None``, falls back to the normal captured :meth:`exec`.
        """
        if on_line is None:
            return self.exec(name, command)
        args = ["exec", self._q(name), "--"] + command
        cmd = ["incus"] + args
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            stdin=subprocess.DEVNULL,
        )
        lines: list[str] = []
        stderr_output = ""
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                line = raw.rstrip("\n")
                lines.append(line)
                on_line(line)
        finally:
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                stderr_output = proc.stderr.read()
                proc.stderr.close()
            proc.wait()
        output = "\n".join(lines)
        if proc.returncode != 0:
            raise IncusError(proc.returncode, cmd, output, stderr_output)
        return output

    def add_device(self, name: str, device_name: str, device_type: str, **props):
        args = ["config", "device", "add", self._q(name), device_name, device_type]
        for k, v in props.items():
            args.append(f"{k}={v}")
        self._run(args)

    def add_disk(self, name: str, device_name: str, source: str, path: str, readonly: bool = False):
        # Always a plain mount, never `shift=true`. A shifted mount presents host ids unchanged,
        # so container root is host root on it, and it undoes a raw.idmap (see launch).
        props = {"source": source, "path": path}
        if readonly:
            props["readonly"] = "true"
        self.add_device(name, device_name, "disk", **props)

    def publish(self, name: str, alias: str, *, properties: dict[str, str] | None = None):
        # Stop first if running
        try:
            info = self._get_info(name)
            if info.state == "running":
                self.stop(name)
        except RuntimeError:
            pass
        # Delete existing image with same alias
        if self.image_exists(alias):
            self.image_delete(alias)
        # Publish to the *same* remote as the source instance. Without an
        # explicit target remote, incus publishes the alias to the current
        # default remote — which on Colima is a different remote name than
        # ours (even though it's the same socket), and incus then rejects
        # the cross-remote publish ("source and target servers must be
        # different"). It also leaves the image where image_exists/delete
        # (which qualify with our remote) can't see it.
        args = ["publish", self._q(name)]
        if self._remote:
            args.append(self._q(""))  # e.g. "bubble-colima:" — target remote
        args += ["--alias", alias]
        self._run(args)
        if properties:
            assignments = [f"{key}={value}" for key, value in properties.items()]
            self._run(["image", "set-property", self._q(alias), *assignments])

    def image_exists(self, alias: str) -> bool:
        try:
            self._run(["image", "show", self._q(alias)])
            return True
        except subprocess.CalledProcessError:
            return False

    def image_delete(self, alias_or_fingerprint: str):
        self._run(["image", "delete", self._q(alias_or_fingerprint)])

    def image_delete_all(self):
        images = self.list_images()
        for img in images:
            fingerprint = img.get("fingerprint", "")
            if fingerprint:
                self._run(["image", "delete", self._q(fingerprint)])

    def list_images(self) -> list[dict]:
        args = ["image", "list", self._q("")] if self._remote else ["image", "list"]
        data = self._run_json(args)
        if not isinstance(data, list):
            return []
        return data

    def push_file(self, name: str, local_path: str, remote_path: str):
        self._run(["file", "push", local_path, f"{self._q(name)}{remote_path}"])

    # --- Operation introspection (used by `bubble doctor`) -------------

    def list_operations(self) -> list[dict]:
        """List currently running incus operations on our remote."""
        args = ["operation", "list", self._q("")] if self._remote else ["operation", "list"]
        data = self._run_json(args)
        if not isinstance(data, list):
            return []
        return data

    def delete_operation(self, op_id: str):
        """Cancel a running operation by id."""
        self._run(["operation", "delete", self._q(op_id)])

    # --- Network introspection (used by image build IPv4/DNS fixups) --

    def network_get(self, network: str, key: str) -> str:
        """Get a single config value from an incus-managed network."""
        return self._run(["network", "get", self._q(network), key])

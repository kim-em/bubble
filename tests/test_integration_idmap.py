"""Integration: raw.idmap on a real native Incus host (the CI integration job).

BUBBLE_IT_IDMAP says what the host allows:
- unset: the default host, where /etc/subuid and /etc/subgid do not delegate the operator's ids
  to root. A bubble launch must be master's: no raw.idmap, plain mounts (no shift), the
  operator's files belong to nobody inside, and container root cannot write them.
- "allowed": the job has delegated the runner's uid and gid to root. The operator's files must
  belong to the container's `user`, who can read and write them, and what container root
  creates on a mount must not be host root's.
"""

import json
import os
import pwd
import subprocess
import uuid

import pytest

from bubble.images.builder import desired_image_alias
from bubble.runtime import incus as I

pytestmark = pytest.mark.integration

MODE = os.environ.get("BUBBLE_IT_IDMAP", "")
OVERFLOW_ID = "65534"


@pytest.fixture(scope="module")
def runtime():
    rt = I.IncusRuntime()
    if not rt.is_available():
        if os.environ.get("CI"):
            pytest.fail("Incus not available")
        pytest.skip("Incus not available")
    return rt


@pytest.fixture(scope="module")
def base_alias(runtime):
    alias = desired_image_alias(runtime, "base")
    if not runtime.image_exists(alias):
        if os.environ.get("CI"):
            pytest.fail(f"base image not built (no image {alias!r})")
        pytest.skip(f"base image not built (no image {alias!r})")
    return alias


@pytest.fixture
def operator_dir(tmp_path):
    """A 0755 directory owned by the operator, holding a 0600 file only the operator can read."""
    d = tmp_path / "mount"
    d.mkdir()
    d.chmod(0o755)
    secret = d / "secret"
    secret.write_text("operator only\n")
    secret.chmod(0o600)
    tmp_path.chmod(0o755)
    return d


@pytest.fixture(autouse=True)
def _mappable_operator():
    """The tests need an operator bubble would map: not root, no privileged primary group."""
    uid, gid = _operator_ids()
    assert uid != 0 and gid not in I._privileged_gids(), (
        f"the CI runner (uid {uid}, primary gid {gid}) is not an operator bubble maps"
    )


@pytest.fixture
def launched(runtime, base_alias, operator_dir, capsys):
    name = f"ci-idmap-{uuid.uuid4().hex[:8]}"
    try:
        runtime.launch(name, base_alias, map_user=True)
        launch_output = capsys.readouterr().out
        print(launch_output)  # shown with -rP: the real notices and Incus messages
        runtime.add_disk(name, "opdir", str(operator_dir), "/mnt/op")
        yield name, launch_output
    finally:
        try:
            runtime.delete(name, force=True)
        except Exception:
            pass


def _sh(runtime, name, script, user=None):
    cmd = ["su", "-s", "/bin/sh", user, "-c", script] if user else ["sh", "-c", script]
    return runtime.exec(name, cmd).strip()


def _sh_fails(runtime, name, script, user=None):
    """Whether *script* is refused with a permission error (and only that: a transport or
    other failure is an error, not a pass)."""
    _sh(runtime, name, "true", user)  # the container itself answers
    try:
        _sh(runtime, name, script, user)
    except RuntimeError as e:
        assert "Permission denied" in str(e), e
        return True
    return False


def _incus(*args):
    return subprocess.run(["incus", *args], capture_output=True, text=True, check=True).stdout


def _operator_ids():
    uid = os.getuid()
    return uid, pwd.getpwuid(uid).pw_gid


def _no_shift(name):
    assert _incus("config", "device", "get", name, "opdir", "shift").strip() == ""


def _undelegated(uid, gid):
    """Neither id is delegated (each checked on its own)."""
    return not _delegated(uid, uid, only="uid") and not _delegated(gid, gid, only="gid")


def _delegated(uid, gid, only=None):
    """Whether root's lines in /etc/subuid and /etc/subgid cover the ids, parsed here
    independently of bubble's own helper."""

    def covers(path, wanted):
        with open(path) as f:
            for line in f:
                who, _, rest = line.strip().partition(":")
                start, _, count = rest.partition(":")
                if who in ("root", "0") and start.isdigit() and count.isdigit():
                    if int(start) <= wanted < int(start) + int(count):
                        return True
        return False

    if only == "uid":
        return covers("/etc/subuid", uid)
    if only == "gid":
        return covers("/etc/subgid", gid)
    return covers("/etc/subuid", uid) and covers("/etc/subgid", gid)


def _live_map(name):
    """The idmap the running container really has: (is_uid, is_gid, host, ns, range)."""
    raw = _incus("config", "get", name, "volatile.idmap.current").strip()
    print(f"volatile.idmap.current={raw}")
    entries = [
        (e["Isuid"], e["Isgid"], e["Hostid"], e["Nsid"], e["Maprange"]) for e in json.loads(raw)
    ]
    assert entries, f"{name} has no idmap"
    return entries


def _kernel_maps(runtime, name):
    """The container's uid_map and gid_map as the kernel has them: (ns, host, range) lines."""
    maps = {}
    for kind in ("uid", "gid"):
        text = _sh(runtime, name, f"cat /proc/self/{kind}_map")
        print(f"{kind}_map: {text}")
        maps[kind] = [tuple(int(x) for x in line.split()) for line in text.splitlines()]
        assert maps[kind], f"{name} has an empty {kind}_map"
    return maps


def _assert_no_host_root(runtime, name):
    for _, _, host, _, size in _live_map(name):
        assert host > 0, f"host id 0 is mapped into {name}: {_live_map(name)}"
        assert host + size <= 2**32
    for kind, lines in _kernel_maps(runtime, name).items():
        assert all(host > 0 for _, host, _ in lines), f"host {kind} 0 is mapped into {name}"


@pytest.mark.skipif(MODE != "", reason="default-host checks")
def test_default_host_launches_as_master(runtime, launched, operator_dir):
    name, output = launched
    assert _undelegated(*_operator_ids()), "the default-host job must not delegate the ids"
    assert _incus("config", "get", name, "raw.idmap").strip() == ""
    _assert_no_host_root(runtime, name)
    _no_shift(name)
    assert "sudo tee -a /etc/subuid" in output and "root:0:" not in output
    # The operator's files are nobody's inside, as on master.
    assert _sh(runtime, name, "stat -c %u /mnt/op/secret") == OVERFLOW_ID
    # Container root is not host root on the mount: it cannot read or write the operator's files.
    assert _sh_fails(runtime, name, "cat /mnt/op/secret")
    assert _sh_fails(runtime, name, "touch /mnt/op/by-root")
    assert not (operator_dir / "by-root").exists()


@pytest.mark.skipif(MODE != "", reason="default-host checks")
def test_refused_map_falls_back_to_a_plain_launch(runtime, base_alias, monkeypatch, capsys):
    """Pretend the subid files allow the map although they do not. Incus then fails the start
    (newuidmap refuses), and bubble must undo the map and start the container plainly."""
    assert _undelegated(*_operator_ids()), "the default-host job must not delegate the ids"
    monkeypatch.setattr(I, "_subid_missing", lambda uid, gid: [])
    name = f"ci-idmap-{uuid.uuid4().hex[:8]}"
    try:
        runtime.launch(name, base_alias, map_user=True)
        out = capsys.readouterr().out
        print(out)
        state = _incus("list", name, "-c", "s", "--format", "csv").strip()
        idmap = _incus("config", "get", name, "raw.idmap").strip()
        print(f"state={state!r} raw.idmap={idmap!r}")
        assert state == "RUNNING"
        assert idmap == ""
        assert "did not start with your ids mapped" in out
        _assert_no_host_root(runtime, name)
    finally:
        try:
            runtime.delete(name, force=True)
        except Exception:
            pass


@pytest.mark.skipif(MODE != "allowed", reason="needs the runner's ids delegated to root")
def test_operator_files_belong_to_the_container_user(runtime, launched, operator_dir):
    name, output = launched
    uid, gid = _operator_ids()
    assert _delegated(uid, gid), "the job must have delegated the runner's ids"
    cuid, cgid = runtime._container_user_ids(name)
    assert _incus("config", "get", name, "raw.idmap").strip() == (
        f"uid {uid} {cuid}\ngid {gid} {cgid}"
    )
    _no_shift(name)
    _assert_no_host_root(runtime, name)
    live = _live_map(name)

    def maps(is_uid, host_id, ns_id):
        return any(
            (u if is_uid else g) and h <= host_id < h + n and ns + (host_id - h) == ns_id
            for u, g, h, ns, n in live
        )

    assert maps(True, uid, cuid) and maps(False, gid, cgid), live
    kernel = _kernel_maps(runtime, name)
    assert (cuid, uid, 1) in kernel["uid"] and (cgid, gid, 1) in kernel["gid"], kernel
    assert "sudo tee" not in output
    assert _sh(runtime, name, "stat -c %u:%g /mnt/op/secret") == f"{cuid}:{cgid}"
    assert _sh(runtime, name, "cat /mnt/op/secret", user="user") == "operator only"
    _sh(runtime, name, "touch /mnt/op/by-user", user="user")
    st = os.stat(operator_dir / "by-user")
    assert (st.st_uid, st.st_gid) == (uid, gid)
    # Container root is still an unprivileged host id: what it creates is not host root's.
    _sh(runtime, name, "touch /mnt/op/by-root")
    st = os.stat(operator_dir / "by-root")
    assert st.st_uid != 0 and st.st_gid != 0
    assert (st.st_uid, st.st_gid) != (uid, gid)

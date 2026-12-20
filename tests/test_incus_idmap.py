"""Native Incus: map the operator onto the container's `user` with raw.idmap, safely.

The real IncusRuntime drives a scripted incus. The rules under test:
- disks are always plain mounts, never `shift=true` (a shifted mount makes container root host
  root on it), whatever the mapping state;
- without root's subid lines for the operator (the default) the launch is master's one-step
  `incus launch`, plus a hint;
- host root (uid or gid 0) is never mapped, and no hint ever suggests `root:0:1`;
- the gid is the account's primary group, not the process gid (`newgrp`);
- any refusal (config set, or the start itself) leaves a plainly launched container.
"""

import json
import types

import pytest

from bubble.runtime import incus as I

PASSWD = (
    "root:x:0:0:root:/root:/bin/bash\n"
    "ubuntu:x:1000:1000::/home/ubuntu:/bin/bash\n"
    "user:x:1001:1001::/home/user:/bin/bash\n"
)
LOCAL = {"local": {"Addrs": ["unix://"], "Protocol": "incus"}}

# Real Incus messages (lxc/incus internal/server/project/permissions.go and the generic LXC
# start failure that a newuidmap refusal produces).
FORBIDDEN = (
    'Error: Use of low-level "raw.idmap" element 0 on instance "c" of project '
    '"user-1005" is forbidden'
)
START_FAILED = (
    "Error: Failed to run: /opt/incus/bin/incusd forkstart c /var/lib/incus/containers "
    "/run/incus/c/lxc.conf: exit status 1\nTry `incus info --show-log c` for more info"
)


def _err(args, text):
    return I.IncusError(1, ["incus", *args], "", text)


class FakeRuntime(I.IncusRuntime):
    def __init__(
        self,
        remote="",
        *,
        remotes=None,
        passwd=PASSWD,
        effective="",
        set_error=None,
        start_errors=0,
        pull_error=None,
    ):
        super().__init__(remote=remote)
        self.calls = []
        self.remotes = LOCAL if remotes is None else remotes
        self.passwd = passwd
        self.effective = effective
        self.set_error = set_error
        self.start_errors = start_errors
        self.pull_error = pull_error

    def _run(self, args, check=True, capture=True):
        self.calls.append(list(args))
        if args[:2] == ["remote", "get-default"]:
            return "local"
        if args[:2] == ["remote", "list"]:
            return json.dumps(self.remotes)
        if args[:2] == ["file", "pull"]:
            if self.pull_error:
                raise _err(args, self.pull_error)
            return self.passwd
        if args[:3] == ["config", "get", "--expanded"]:
            return self.effective
        if args[:2] == ["config", "set"] and self.set_error:
            raise _err(args, self.set_error)
        if args[:1] == ["start"] and self.start_errors:
            self.start_errors -= 1
            raise _err(args, START_FAILED)
        return ""

    def _get_info(self, name):
        return name

    def verbs(self):
        return [
            c[0] if c[0] not in ("config", "file", "remote") else " ".join(c[:2])
            for c in self.calls
        ]

    def idmap_set(self):
        return [c[3].split("=", 1)[1] for c in self.calls if c[:2] == ["config", "set"]]


@pytest.fixture
def operator(monkeypatch, tmp_path):
    """Operator uid 1005, primary gid 1005; subid files under tmp_path, allowing both."""

    def setup(uid=1005, gid=1005, process_gid=None, subuid=None, subgid=None):
        monkeypatch.setattr(I.os, "getuid", lambda: uid)
        monkeypatch.setattr(I.os, "geteuid", lambda: uid)
        monkeypatch.setattr(I.os, "getgid", lambda: gid if process_gid is None else process_gid)
        monkeypatch.setattr(I.pwd, "getpwuid", lambda u: types.SimpleNamespace(pw_gid=gid))
        su, sg = tmp_path / "subuid", tmp_path / "subgid"
        su.write_text(f"root:1000000:1000000000\nroot:{uid}:1\n" if subuid is None else subuid)
        sg.write_text(f"root:1000000:1000000000\nroot:{gid}:1\n" if subgid is None else subgid)
        monkeypatch.setattr(I, "_SUBUID", str(su))
        monkeypatch.setattr(I, "_SUBGID", str(sg))

    setup()
    return setup


DEFAULT_SUBID = "kim:100000:65536\nroot:1000000:1000000000\n"


# --- Blocker 1: no shift, and the default host launches as master did ---------------------


@pytest.mark.parametrize("readonly", [False, True])
@pytest.mark.parametrize("remote", ["", "bubble-colima"])
def test_add_disk_is_always_a_plain_mount(operator, readonly, remote):
    rt = FakeRuntime(remote=remote)
    rt.add_disk("c", "d", "/src", "/dst", readonly=readonly)
    expected = ["config", "device", "add", rt.qualify("c"), "d", "disk", "source=/src", "path=/dst"]
    if readonly:
        expected.append("readonly=true")
    assert rt.calls == [expected]


def test_default_host_launches_like_master_and_prints_a_hint(operator, capsys):
    operator(subuid=DEFAULT_SUBID, subgid=DEFAULT_SUBID)
    rt = FakeRuntime()
    rt.launch("c", "img", map_user=True)
    assert [c for c in rt.calls if c[0] not in ("remote",)] == [["launch", "img", "c"]]
    out = capsys.readouterr().out
    assert "echo 'root:1005:1' | sudo tee -a " in out
    assert "root:0:" not in out


def test_hint_names_only_the_missing_file(operator, capsys):
    operator(subgid=DEFAULT_SUBID)
    FakeRuntime().launch("c", "img", map_user=True)
    out = capsys.readouterr().out
    assert "subgid" in out and "subuid" not in out.split("To allow it")[1]


def test_image_builds_never_map(operator, capsys):
    rt = FakeRuntime()
    rt.launch("c", "img")
    assert rt.calls == [["launch", "img", "c"]]
    assert capsys.readouterr().out == ""


# --- Blocker 3: never map host root; never suggest root:0:1 --------------------------------


@pytest.mark.parametrize("uid,gid", [(0, 0), (0, 1005), (1005, 0)])
def test_root_is_never_mapped(operator, capsys, uid, gid):
    operator(uid=uid, gid=gid, subuid="root:0:4294967295\n", subgid="root:0:4294967295\n")
    rt = FakeRuntime()
    rt.launch("c", "img", map_user=True)
    assert [c for c in rt.calls if c[0] != "remote"] == [["launch", "img", "c"]]
    out = capsys.readouterr().out
    assert "root:0:" not in out
    assert "never maps host root" in out


def test_sudo_with_euid_root_is_not_mapped(operator, monkeypatch):
    monkeypatch.setattr(I.os, "geteuid", lambda: 0)
    rt = FakeRuntime()
    rt.launch("c", "img", map_user=True)
    assert rt.idmap_set() == []
    assert ["launch", "img", "c"] in rt.calls


def test_merge_refuses_nothing_but_never_emits_root():
    # Even when asked (it is not, see above), container ids of 0 are skipped by launch.
    rt = FakeRuntime(passwd="user:x:0:0::/root:/bin/sh\n")
    assert rt._set_user_idmap("c", 1005, 1005) is False
    assert rt.idmap_set() == []


# --- Blocker 2: refusals, whatever Incus prints, end as a plain launch ---------------------


def test_maps_onto_the_real_container_user(operator):
    rt = FakeRuntime()
    rt.launch("c", "img", map_user=True)
    assert rt.idmap_set() == ["uid 1005 1001\ngid 1005 1001"]
    assert rt.verbs() == [
        "remote get-default",
        "remote list",
        "init",
        "file pull",
        "config get",
        "config set",
        "start",
    ]


def test_identity_ids_are_still_mapped(operator):
    # Operator 1001:1001 = container user: without a map, host 1001 is nobody inside.
    operator(uid=1001, gid=1001)
    rt = FakeRuntime()
    rt.launch("c", "img", map_user=True)
    assert rt.idmap_set() == ["uid 1001 1001\ngid 1001 1001"]


def test_restricted_project_refusal_starts_unmapped(operator, capsys):
    rt = FakeRuntime(set_error=FORBIDDEN)
    rt.launch("c", "img", map_user=True)
    assert rt.calls[-1] == ["start", "c"]
    assert "is forbidden" in capsys.readouterr().out


def test_failed_start_with_the_map_retries_without_it(operator, capsys):
    rt = FakeRuntime(start_errors=1)
    rt.launch("c", "img", map_user=True)
    assert rt.calls[-3:] == [["start", "c"], ["config", "unset", "c", "raw.idmap"], ["start", "c"]]
    assert "without the mapping" in capsys.readouterr().out


def test_second_failed_start_propagates(operator):
    rt = FakeRuntime(start_errors=2)
    with pytest.raises(I.IncusError):
        rt.launch("c", "img", map_user=True)


def test_failed_start_without_our_map_is_not_retried(operator):
    # Already mapped by a profile: we set nothing, so a failed start is the caller's error.
    rt = FakeRuntime(effective="uid 1005 1001\ngid 1005 1001", start_errors=1)
    with pytest.raises(I.IncusError):
        rt.launch("c", "img", map_user=True)
    assert rt.idmap_set() == []
    assert ["config", "unset", "c", "raw.idmap"] not in rt.calls


def test_unreadable_passwd_starts_unmapped_with_a_notice(operator, capsys):
    rt = FakeRuntime(pull_error="Error: not found")
    rt.launch("c", "img", map_user=True)
    assert rt.idmap_set() == [] and rt.calls[-1] == ["start", "c"]
    assert "could not read /etc/passwd" in capsys.readouterr().out


def test_image_without_user_starts_unmapped(operator):
    rt = FakeRuntime(passwd="root:x:0:0::/root:/bin/sh\n")
    rt.launch("c", "img", map_user=True)
    assert rt.idmap_set() == [] and rt.calls[-1] == ["start", "c"]


# --- newgrp: the primary group, not the process gid -----------------------------------------


def test_gid_is_the_primary_group_not_newgrp(operator):
    operator(gid=1005, process_gid=995)
    rt = FakeRuntime()
    rt.launch("c", "img", map_user=True)
    assert rt.idmap_set() == ["uid 1005 1001\ngid 1005 1001"]


# --- Where mapping applies --------------------------------------------------------------------


def test_configured_remote_launches_in_one_step(operator):
    rt = FakeRuntime(remote="bubble-colima")
    rt.launch("c", "img", map_user=True)
    assert rt.calls == [["launch", "bubble-colima:img", "bubble-colima:c"]]


def test_non_local_default_remote_launches_in_one_step(operator):
    rt = FakeRuntime(remotes={"local": {"Addrs": ["https://10.0.0.5:8443"]}})
    rt.launch("c", "img", map_user=True)
    assert rt.calls[-1] == ["launch", "img", "c"] and rt.idmap_set() == []


def test_older_incus_addr_field(operator):
    rt = FakeRuntime(remotes={"local": {"Addr": "unix://"}})
    rt.launch("c", "img", map_user=True)
    assert rt.idmap_set() == ["uid 1005 1001\ngid 1005 1001"]


# --- Existing maps -------------------------------------------------------------------------


def test_incus_user_profile_lines_are_replaced(operator):
    rt = FakeRuntime(effective="uid 1005 1005\ngid 1005 1005")
    rt.launch("c", "img", map_user=True)
    assert rt.idmap_set() == ["uid 1005 1001\ngid 1005 1001"]


def test_unrelated_profile_lines_are_kept(operator):
    rt = FakeRuntime(effective="both 2000-2009 3000-3009")
    rt.launch("c", "img", map_user=True)
    assert rt.idmap_set() == [
        "uid 2000-2009 3000-3009\ngid 2000-2009 3000-3009\nuid 1005 1001\ngid 1005 1001"
    ]


def test_profile_that_already_maps_us_is_left_alone(operator):
    rt = FakeRuntime(effective="both 1005 1001")
    rt.launch("c", "img", map_user=True)
    assert rt.idmap_set() == [] and rt.calls[-1] == ["start", "c"]


@pytest.mark.parametrize(
    "existing",
    ["uid 1000-1010 1000-1010", "uid 1002 1001", "gid 900-1100 900-1100", "uid nonsense"],
)
def test_conflicting_map_is_left_alone(operator, capsys, existing):
    rt = FakeRuntime(effective=existing)
    rt.launch("c", "img", map_user=True)
    assert rt.idmap_set() == [] and rt.calls[-1] == ["start", "c"]
    assert "not mapped onto its user" in capsys.readouterr().out


def test_merge_partial_cover():
    assert I._merge_idmap("uid 1005 1001", [("uid", 1005, 1001), ("gid", 1005, 1001)]) == (
        "uid 1005 1001\ngid 1005 1001"
    )


def test_subid_parser():
    text = "kim:100000:65536\n0:1005:1\nroot:2000:10\nroot:x:1\n"
    assert I._subid_allows(text, 1005)
    assert I._subid_allows(text, 2009)
    assert not I._subid_allows(text, 2010)
    assert not I._subid_allows(text, 100000)

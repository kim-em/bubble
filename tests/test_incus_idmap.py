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

# A restricted project's refusal (lxc/incus internal/server/project/permissions.go).
FORBIDDEN = (
    'Error: Use of low-level "raw.idmap" element 0 on instance "c" of project '
    '"user-1005" is forbidden'
)
# What CI's real Incus 7 printed (run 50607251999) for a map the subid files do not allow, and
# for a config change straight after.
BUSY = (
    'Error: Failed to create instance update operation: Instance is busy running a "stop" operation'
)
START_FAILED = (
    "Error: Failed to run: /opt/incus/bin/incusd forklxc c /var/lib/incus/containers "
    "/run/incus/c/lxc.conf /var/log/incus/c: exit status 1\n"
    "Try `incus info --show-log c` for more info"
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
        server=None,
        set_applies=False,
        busy_unsets=0,
        stopping_polls=0,
        running_after_failed_start=False,
    ):
        super().__init__(remote=remote)
        self.server = (
            {"server_clustered": False, "server_name": "thishost", "server_pid": 4242}
            if server is None
            else server
        )
        self.set_applies = set_applies  # a failed `config set` that took effect anyway
        self.busy_unsets = busy_unsets
        self.stopping_polls = stopping_polls  # polls during Incus's post-failure "stop"
        self.running_after_failed_start = running_after_failed_start
        self.instance_idmap = ""
        self.privileged = ""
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
            assert args[3].startswith("/"), "pulled to an absolute path, never to -"
            with open(args[3], "w") as f:
                f.write(self.passwd)
            return ""
        if args[:2] == ["query", "/1.0"]:
            return json.dumps({"environment": self.server})
        if args[:3] == ["config", "get", "--expanded"]:
            if args[-1] == "security.privileged":
                return self.privileged
            return self.effective
        if args[:2] == ["config", "get"]:
            return self.instance_idmap
        if args[:2] == ["config", "set"]:
            if self.set_error:
                if self.set_applies:
                    self.instance_idmap = args[3].split("=", 1)[1]
                raise _err(args, self.set_error)
            self.instance_idmap = args[3].split("=", 1)[1]
            return ""
        if args[:2] == ["config", "unset"]:
            if self.busy_unsets:
                self.busy_unsets -= 1
                raise _err(args, BUSY)
            if not self.instance_idmap:
                raise _err(args, "Error: Can't unset key 'raw.idmap', it's not currently set")
            self.instance_idmap = ""
            return ""
        if args[:1] == ["list"]:
            if self.stopping_polls:
                # What Incus renders while its "stop" cleanup holds the operation lock.
                self.stopping_polls -= 1
                entry = {"name": args[1], "status": "Running", "state": {"pid": -1}}
            elif self.running_after_failed_start:
                entry = {"name": args[1], "status": "Running", "state": {"pid": 4242}}
            else:
                entry = {"name": args[1], "status": "Stopped", "state": {"pid": 0}}
            return json.dumps([entry])
        if args[:1] == ["start"] and self.start_errors:
            self.start_errors -= 1
            raise _err(args, START_FAILED)
        return ""

    def _get_info(self, name):
        return name

    def verbs(self):
        return [
            c[0] if c[0] not in ("config", "file", "remote", "query") else " ".join(c[:2])
            for c in self.calls
            if c[0] != "list"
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
        monkeypatch.setattr(I.socket, "gethostname", lambda: "thishost")
        monkeypatch.setattr(I.platform, "system", lambda: "Linux")
        monkeypatch.setattr(I, "_privileged_gids", lambda sockets=(): {0, 995})
        monkeypatch.setattr(I, "_is_incusd", lambda pid: pid == 4242)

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
    assert [c for c in rt.calls if c[0] not in ("remote", "query")] == [["launch", "img", "c"]]
    out = capsys.readouterr().out
    assert "the line root:1005:1 to " in out and "tee" not in out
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
    assert [c for c in rt.calls if c[0] not in ("remote", "query")] == [["launch", "img", "c"]]
    out = capsys.readouterr().out
    assert "root:0:" not in out
    assert "never maps host root" in out or "privileged group" in out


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
        "query /1.0",
        "init",
        "file pull",
        "config get",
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
    calls = [c for c in rt.calls if c[0] != "list" and c[:2] != ["config", "get"]]
    assert calls[-3:] == [["start", "c"], ["config", "unset", "c", "raw.idmap"], ["start", "c"]]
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
    assert rt.idmap_set() == ["both 2000-2009 3000-3009\nuid 1005 1001\ngid 1005 1001"]


def test_profile_that_already_maps_us_is_left_alone(operator):
    rt = FakeRuntime(effective="both 1005 1001")
    rt.launch("c", "img", map_user=True)
    assert rt.idmap_set() == [] and rt.calls[-1] == ["start", "c"]


@pytest.mark.parametrize(
    "existing",
    [
        "uid 1000-1010 1000-1010",
        "uid 1002 1001",
        "gid 900-1100 900-1100",
        "uid nonsense",
        "uid 1005 2000",  # a deliberate single-id map elsewhere: not incus-user's identity line
        "both 1005 1005",  # one Incus entry for both kinds: not split
    ],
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
    assert not I._subid_allows(text, 1005)  # root lines exist, so Incus ignores the 0 lines
    assert I._subid_allows("0:1005:1\n", 1005)
    assert I._subid_allows(text, 2009)
    assert not I._subid_allows(text, 2010)
    assert not I._subid_allows(text, 100000)


def test_lines_are_kept_verbatim_and_in_order():
    existing = "uid 5000-5009 6000-6009\nboth 7000 7000"
    assert I._merge_idmap(existing, [("uid", 1005, 1001), ("gid", 1005, 1001)]) == (
        "uid 5000-5009 6000-6009\nboth 7000 7000\nuid 1005 1001\ngid 1005 1001"
    )


@pytest.mark.parametrize(
    "existing",
    [
        "uid 5000 5000\ngid 1005 1005",  # identity lines, but not only ours: not incus-user's
        "both 2000-2002 1000-1002\nuid 4000 1001",  # overlapping lines: Incus splits them
        "uid 10 20\nuid 30 20",
    ],
)
def test_ambiguous_maps_are_left_alone(existing):
    with pytest.raises(I._IdmapConflict):
        I._merge_idmap(existing, [("uid", 1005, 1001), ("gid", 1005, 1001)])


# --- Locality, subid authorization, privileged groups (second-opinion findings) --------------


@pytest.mark.parametrize(
    "server",
    [
        {"server_clustered": True, "server_name": "thishost", "server_pid": 4242},
        {"server_clustered": False, "server_name": "some-vm", "server_pid": 4242},
        {"server_clustered": False, "server_name": "thishost", "server_pid": 4343},
        {},
    ],
)
def test_cluster_or_forwarded_daemon_launches_in_one_step(operator, server):
    rt = FakeRuntime(server=server)
    rt.launch("c", "img", map_user=True)
    assert rt.calls[-1] == ["launch", "img", "c"] and rt.idmap_set() == []


def test_missing_subid_files_do_not_authorize(operator, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(I, "_SUBUID", str(tmp_path / "absent-subuid"))
    monkeypatch.setattr(I, "_SUBGID", str(tmp_path / "absent-subgid"))
    rt = FakeRuntime()
    rt.launch("c", "img", map_user=True)
    assert rt.calls[-1] == ["launch", "img", "c"] and rt.idmap_set() == []
    out = capsys.readouterr().out
    # No append command: a subid file holding only that line would leave Incus no base range.
    assert "do not let Incus map" in out and "tee" not in out


def test_privileged_primary_group_is_never_mapped(operator, capsys):
    operator(gid=995)  # e.g. incus-admin as the account's primary group
    rt = FakeRuntime()
    rt.launch("c", "img", map_user=True)
    assert rt.calls[-1] == ["launch", "img", "c"] and rt.idmap_set() == []
    out = capsys.readouterr().out
    assert "privileged group" in out and "root:995" not in out


def test_privileged_gids_include_the_incus_socket_group(monkeypatch):
    monkeypatch.setattr(I, "_INCUS_SOCKETS", ("/fake/unix.socket",))
    monkeypatch.setattr(I, "_PRIVILEGED_GROUPS", frozenset())
    monkeypatch.setenv("INCUS_SOCKET", "/fake/other.socket")
    gids = {"/fake/unix.socket": 4242, "/fake/other.socket": 4343}
    monkeypatch.setattr(I.os, "stat", lambda p: types.SimpleNamespace(st_gid=gids[p]))
    assert I._privileged_gids() == {0, 4242, 4343}


# --- Ambiguous failures ---------------------------------------------------------------------


def test_failed_set_that_took_effect_counts_as_mapped(operator):
    rt = FakeRuntime(set_error="Error: EOF", set_applies=True, start_errors=1)
    rt.launch("c", "img", map_user=True)
    # mapped, so the failed start is undone
    assert ["config", "unset", "c", "raw.idmap"] in rt.calls


def test_unset_waits_for_incus_to_finish_the_failed_start(operator, monkeypatch, capsys):
    monkeypatch.setattr(I.time, "sleep", lambda s: None)
    rt = FakeRuntime(start_errors=1, busy_unsets=3)
    rt.launch("c", "img", map_user=True)
    assert rt.calls.count(["config", "unset", "c", "raw.idmap"]) == 4
    assert rt.calls[-1] == ["start", "c"] and rt.instance_idmap == ""


def test_container_running_after_a_failed_start_is_kept(operator):
    rt = FakeRuntime(start_errors=1, running_after_failed_start=True)
    rt.launch("c", "img", map_user=True)
    assert ["config", "unset", "c", "raw.idmap"] not in rt.calls


def test_running_status_during_the_stop_cleanup_is_not_success(operator, monkeypatch):
    # Incus reports Running while it cleans up a failed start: no live init pid, so wait.
    monkeypatch.setattr(I.time, "sleep", lambda s: None)
    rt = FakeRuntime(start_errors=1, stopping_polls=3)
    rt.launch("c", "img", map_user=True)
    assert ["config", "unset", "c", "raw.idmap"] in rt.calls
    assert rt.calls[-1] == ["start", "c"] and rt.instance_idmap == ""


def test_profile_already_mapping_identity_ids_is_left_inherited(operator):
    operator(uid=1001, gid=1001)
    rt = FakeRuntime(effective="uid 1001 1001\ngid 1001 1001")
    rt.launch("c", "img", map_user=True)
    assert rt.idmap_set() == []


def test_subid_parser_is_strict():
    assert not I._subid_allows("root:-5:2000\n", 1005)
    assert not I._subid_allows("root:1005:\u00b2\n", 1005)
    assert I._root_subid_ranges("root:bad:65536\nroot:1000000:1000000000\n") == [
        (1000000, 1000000000)
    ]


@pytest.mark.parametrize(
    "existing",
    ["uid 1000- 1000-", "uid +1005 1001", "uid 1_000 1_000", "uid 4294967296 1", "uid\t5 5"],
)
def test_parser_is_as_strict_as_incus(existing):
    with pytest.raises(I._IdmapConflict):
        I._parse_idmap(existing)


def test_identity_line_overriding_a_range_is_not_dropped():
    existing = "uid 2000-2020 1002-1022\nuid 1005 1005"
    with pytest.raises(I._IdmapConflict):
        I._merge_idmap(existing, [("uid", 1005, 1001), ("gid", 1005, 1001)])


@pytest.mark.parametrize(
    "passwd", ["user:x:-1:1001::/h:/bin/sh\n", "user:x:4294967295:1001::/h:/bin/sh\n"]
)
def test_out_of_range_container_ids_are_not_mapped(operator, passwd):
    rt = FakeRuntime(passwd=passwd)
    rt.launch("c", "img", map_user=True)
    assert rt.idmap_set() == [] and rt.calls[-1] == ["start", "c"]


def test_subid_comments_are_ignored():
    assert I._subid_allows("root:1005:1# bubble\n# root:2000:1\n", 1005)
    assert not I._subid_allows("# root:2000:1\n", 2000)


@pytest.mark.parametrize(
    "text, wanted, allowed",
    [
        ("root:1005:1 # bubble\n", 1005, False),  # Incus does not trim: " " fails ParseUint
        ("root:1005: 1\n", 1005, False),
        ("ROOT:1005:1\n", 1005, True),  # owners compare case-insensitively
        ("root:1005:1:extra\n", 1005, True),  # extra fields are ignored
        ("root:0001005:1\n", 1005, True),  # leading zeros parse
        ("root:1005:0\n0:1005:1\n", 1005, False),  # a zero-length root line still selects root
        ("root:1005:1\nbogus\n", 1005, False),  # a short line: Incus rejects the whole file
        ("root:1005:1\n   \n", 1005, False),  # so is a line of spaces
        ("root:1005:1\n\n", 1005, True),  # but not an empty line
        ("root:1005:4294967296\n", 1005, False),
        ("root:1005:" + "0" * 30 + "1\n", 1005, True),
    ],
)
def test_subid_parsing_matches_incus(text, wanted, allowed):
    assert I._subid_allows(text, wanted) is allowed


def test_privileged_container_is_not_mapped(operator, capsys):
    rt = FakeRuntime()
    rt.privileged = "true"
    rt.launch("c", "img", map_user=True)
    assert rt.idmap_set() == [] and rt.calls[-1] == ["start", "c"]
    assert "privileged container" in capsys.readouterr().out


def test_unset_whose_response_was_lost(operator, monkeypatch):
    monkeypatch.setattr(I.time, "sleep", lambda s: None)

    class LostUnset(FakeRuntime):
        def _run(self, args, check=True, capture=True):
            if args[:2] == ["config", "unset"] and not getattr(self, "lost", False):
                self.lost = True
                self.calls.append(list(args))
                self.instance_idmap = ""  # applied by the daemon...
                raise _err(args, "Error: EOF")  # ...but the client never heard
            return super()._run(args, check, capture)

    rt = LostUnset(start_errors=1)
    rt.launch("c", "img", map_user=True)
    assert rt.calls.count(["config", "unset", "c", "raw.idmap"]) == 1
    assert rt.calls[-1] == ["start", "c"]


def test_unknown_set_outcome_is_undone_if_start_fails(operator):
    class Unknown(FakeRuntime):
        def _run(self, args, check=True, capture=True):
            if args[:2] == ["config", "get"] and args[2] != "--expanded":
                if any(c[:2] == ["config", "set"] for c in self.calls) and not any(
                    c[:1] == ["start"] for c in self.calls
                ):
                    self.calls.append(list(args))
                    raise _err(args, "Error: EOF")
            return super()._run(args, check, capture)

    rt = Unknown(set_error="Error: EOF", set_applies=True, start_errors=1)
    rt.launch("c", "img", map_user=True)
    assert ["config", "unset", "c", "raw.idmap"] in rt.calls


def test_non_linux_never_maps(operator, monkeypatch):
    monkeypatch.setattr(I.platform, "system", lambda: "Darwin")
    rt = FakeRuntime()
    rt.launch("c", "img", map_user=True)
    assert rt.calls == [["launch", "img", "c"]]


def test_forwarded_socket_without_a_local_incusd_launches_in_one_step(operator, monkeypatch):
    monkeypatch.setattr(I, "_is_incusd", lambda pid: False)
    rt = FakeRuntime()
    rt.launch("c", "img", map_user=True)
    assert rt.calls[-1] == ["launch", "img", "c"] and rt.idmap_set() == []


def test_is_incusd_reads_proc(tmp_path):
    import os

    assert not I._is_incusd(None) and not I._is_incusd(-1)
    assert not I._is_incusd(os.getpid())  # pytest, not incusd


def test_numeric_root_owner_gets_no_edit_hint(operator, capsys):
    # Incus reads `0:` lines only when there is no `root:` line: adding one would hide them.
    operator(subuid="0:1000000:1000000000\n", subgid="0:1000000:1000000000\n")
    FakeRuntime().launch("c", "img", map_user=True)
    out = capsys.readouterr().out
    assert "do not let Incus map" in out and "root:1005:1" not in out


def test_root_lines_hide_numeric_lines_like_incus():
    assert I._root_subid_ranges("0:1005:1\nroot:1000000:65536\n") == [(1000000, 65536)]
    assert I._root_subid_ranges("0:1005:1\n") == [(1005, 1)]


def test_custom_socket_group_from_the_remote_is_privileged(monkeypatch):
    monkeypatch.setattr(I, "_INCUS_SOCKETS", ())
    monkeypatch.setattr(I, "_PRIVILEGED_GROUPS", frozenset())
    monkeypatch.delenv("INCUS_SOCKET", raising=False)
    monkeypatch.delenv("INCUS_DIR", raising=False)
    monkeypatch.setattr(I.os, "stat", lambda p: types.SimpleNamespace(st_gid=4545))
    assert I._privileged_gids(("/srv/incus/admin.socket",)) == {0, 4545}


def test_remote_socket_paths_are_recorded(operator):
    rt = FakeRuntime(remotes={"local": {"Addrs": ["unix:///srv/incus/admin.socket"]}})
    assert rt._is_local_daemon() and rt._sockets == ("/srv/incus/admin.socket",)


def test_single_slash_unix_remote_socket_is_recorded(operator):
    rt = FakeRuntime(remotes={"local": {"Addrs": ["unix:/srv/incus/admin.socket"]}})
    assert rt._is_local_daemon() and rt._sockets == ("/srv/incus/admin.socket",)


def test_explicitly_qualified_names_are_not_mapped(operator):
    rt = FakeRuntime()
    rt.launch("other:c", "img", map_user=True)
    assert rt.calls == [["launch", "img", "other:c"]]


def test_is_incusd_accepts_the_nixos_wrapper(monkeypatch, tmp_path):
    import builtins

    real_open = builtins.open

    def fake_open(path, *a, **k):
        if path == "/proc/77/comm":
            return real_open(tmp_path / "comm", *a, **k)
        return real_open(path, *a, **k)

    (tmp_path / "comm").write_text(".incusd-wrapped\n")
    monkeypatch.setattr(builtins, "open", fake_open)
    assert I._is_incusd(77) and not I._is_incusd(True)


def test_privileged_gids_resolve_group_names_and_incus_dir(monkeypatch):
    monkeypatch.setattr(I, "_INCUS_SOCKETS", ())
    monkeypatch.delenv("INCUS_SOCKET", raising=False)
    monkeypatch.setenv("INCUS_DIR", "/srv/incus")

    def getgrnam(name):
        if name == "incus-admin":
            return types.SimpleNamespace(gr_gid=990)
        raise KeyError(name)

    monkeypatch.setattr(I.grp, "getgrnam", getgrnam)
    stats = {"/srv/incus/unix.socket": 991}
    monkeypatch.setattr(I.os, "stat", lambda p: types.SimpleNamespace(st_gid=stats[p]))
    assert I._privileged_gids() == {0, 990, 991}


def test_unwritable_tmp_for_passwd_means_no_mapping(operator, monkeypatch, capsys):
    def boom(*a, **k):
        raise OSError("No space left on device")

    monkeypatch.setattr(I.tempfile, "TemporaryDirectory", boom)
    rt = FakeRuntime()
    rt.launch("c", "img", map_user=True)
    assert rt.idmap_set() == [] and rt.calls[-1] == ["start", "c"]
    assert "could not read /etc/passwd" in capsys.readouterr().out

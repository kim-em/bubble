"""Tests for the Linux Incus initialization check."""

import subprocess
from unittest.mock import patch

import pytest

from bubble import setup


def _result(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


def _run(profile_root, pools):
    """Run the check against canned `incus` answers; return the argv lists it ran."""
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        if argv[1:3] == ["profile", "device"]:
            return profile_root
        if argv[1:3] == ["storage", "list"]:
            return pools
        if argv[1:3] == ["admin", "init"]:
            return _result()
        raise AssertionError(f"unexpected command {argv}")

    with patch.object(setup.subprocess, "run", side_effect=fake_run):
        setup._ensure_incus_initialized()
    return calls


def _ran_admin_init(calls):
    return ["incus", "admin", "init", "--auto"] in calls


def test_profile_root_disk_is_enough():
    calls = _run(_result(stdout="default\n"), None)
    assert calls == [["incus", "profile", "device", "get", "default", "root", "pool"]]


@pytest.mark.parametrize(
    "pools",
    [
        _result(1, stderr="Error: Certificate is restricted\n"),
        _result(stdout='[{"name": "default"}]'),
        _result(stdout="not json"),
    ],
    ids=["pool-list-refused", "pool-exists", "unparseable"],
)
def test_no_admin_init_unless_pool_list_is_empty(pools):
    calls = _run(_result(1, stderr="Error: Device doesn't exist\n"), pools)
    assert not _ran_admin_init(calls)


@pytest.mark.parametrize("stdout", ["[]", ""])
def test_fresh_server_is_initialized(stdout):
    calls = _run(_result(1, stderr="Error: Device doesn't exist\n"), _result(stdout=stdout))
    assert _ran_admin_init(calls)


def test_missing_incus_is_left_to_the_caller():
    with patch.object(setup.subprocess, "run", side_effect=FileNotFoundError):
        setup._ensure_incus_initialized()

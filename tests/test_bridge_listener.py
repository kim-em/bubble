"""Tests for the bridge-listener auth-proxy flow.

These cover the new path where bubbles reach the auth proxy directly
via the incus bridge IP (no per-container forkproxy device), plus the
helpers that support it: bridge discovery, token IP-binding, and the
network allowlist's bridge ACCEPT rule.
"""

import json
import subprocess
from unittest.mock import patch

import pytest

from bubble.incus_bridge import BridgeDiscoveryError, bridge_gateway_ipv4, bridge_interface
from bubble.network import _build_allowlist_script

# ---------------------------------------------------------------------------
# Bridge discovery
# ---------------------------------------------------------------------------


def _ip_addr_show_result(*, ipv4: str | None = None, returncode: int = 0):
    """Build a mock subprocess.run result for `ip -j addr show`."""

    class Result:
        pass

    result = Result()
    result.returncode = returncode
    if ipv4:
        result.stdout = (
            '[{"ifname":"incusbr0","addr_info":[{"family":"inet","local":"' + ipv4 + '"}]}]'
        )
    else:
        result.stdout = "[]"
    result.stderr = ""
    return result


def _incus_network_show_result(*, ipv4: str | None = None, returncode: int = 0):
    """Build a mock subprocess.run result for `incus network show`."""

    class Result:
        pass

    result = Result()
    result.returncode = returncode
    result.stdout = f"ipv4.address: {ipv4}/24\n" if ipv4 else ""
    result.stderr = ""
    return result


def test_bridge_gateway_agrees():
    """Kernel and incus agree → returns the IP."""
    with patch("bubble.incus_bridge.subprocess.run") as mock_run:
        mock_run.side_effect = [
            _ip_addr_show_result(ipv4="10.156.104.1"),
            _incus_network_show_result(ipv4="10.156.104.1"),
        ]
        assert bridge_gateway_ipv4("incusbr0") == "10.156.104.1"


def test_bridge_gateway_kernel_only():
    """Kernel reports an IP, `incus network show` is unavailable → use kernel."""
    with patch("bubble.incus_bridge.subprocess.run") as mock_run:
        mock_run.side_effect = [
            _ip_addr_show_result(ipv4="10.156.104.1"),
            _incus_network_show_result(returncode=1),
        ]
        assert bridge_gateway_ipv4("incusbr0") == "10.156.104.1"


def test_bridge_gateway_disagree_fails_closed():
    """Kernel and incus disagree → refuse to start (BridgeDiscoveryError)."""
    with patch("bubble.incus_bridge.subprocess.run") as mock_run:
        mock_run.side_effect = [
            _ip_addr_show_result(ipv4="10.156.104.1"),
            _incus_network_show_result(ipv4="192.168.100.1"),
        ]
        with pytest.raises(BridgeDiscoveryError):
            bridge_gateway_ipv4("incusbr0")


def test_bridge_gateway_no_interface_fails():
    """No IPv4 on incusbr0 → fail closed."""
    with patch("bubble.incus_bridge.subprocess.run") as mock_run:
        mock_run.return_value = _ip_addr_show_result(ipv4=None, returncode=0)
        with pytest.raises(BridgeDiscoveryError):
            bridge_gateway_ipv4("incusbr0")


def _profile_network_result(stdout: str, returncode: int = 0):
    """Build a mock subprocess.run result for `incus profile device get default eth0 network`."""

    class Result:
        pass

    result = Result()
    result.returncode = returncode
    result.stdout = stdout
    result.stderr = ""
    return result


def test_bridge_interface_follows_the_project_profile(monkeypatch):
    """A user confined by incus-user gets a project whose only network is its own bridge; the
    proxies must listen there, not on incusbr0."""
    monkeypatch.delenv("BUBBLE_INCUS_BRIDGE", raising=False)
    with patch("bubble.incus_bridge.subprocess.run") as mock_run:
        mock_run.return_value = _profile_network_result("incusbr-1007\n")
        assert bridge_interface() == "incusbr-1007"
        assert mock_run.call_args[0][0] == [
            "incus",
            "profile",
            "device",
            "get",
            "default",
            "eth0",
            "network",
        ]


def test_bridge_interface_default_project(monkeypatch):
    monkeypatch.delenv("BUBBLE_INCUS_BRIDGE", raising=False)
    with patch("bubble.incus_bridge.subprocess.run") as mock_run:
        mock_run.return_value = _profile_network_result("incusbr0\n")
        assert bridge_interface() == "incusbr0"


@pytest.mark.parametrize(
    "result",
    [
        _profile_network_result("", returncode=1),  # no eth0 device, or no access
        _profile_network_result("\n"),  # a NIC with `parent:` rather than `network:`
        _profile_network_result("not a/valid name\n"),
        _profile_network_result("a-name-longer-than-fifteen\n"),
    ],
)
def test_bridge_interface_falls_back_to_incusbr0(monkeypatch, result):
    monkeypatch.delenv("BUBBLE_INCUS_BRIDGE", raising=False)
    with patch("bubble.incus_bridge.subprocess.run") as mock_run:
        mock_run.return_value = result
        assert bridge_interface() == "incusbr0"


def test_bridge_interface_without_incus(monkeypatch):
    monkeypatch.delenv("BUBBLE_INCUS_BRIDGE", raising=False)
    with patch("bubble.incus_bridge.subprocess.run", side_effect=FileNotFoundError):
        assert bridge_interface() == "incusbr0"


def test_bridge_interface_override(monkeypatch):
    monkeypatch.setenv("BUBBLE_INCUS_BRIDGE", "br-custom")
    with patch("bubble.incus_bridge.subprocess.run") as mock_run:
        assert bridge_interface() == "br-custom"
        mock_run.assert_not_called()


def test_bridge_gateway_uses_the_detected_bridge(monkeypatch):
    """With no interface named, discovery looks at the project's bridge."""
    monkeypatch.delenv("BUBBLE_INCUS_BRIDGE", raising=False)
    with patch("bubble.incus_bridge.subprocess.run") as mock_run:
        mock_run.side_effect = [
            _profile_network_result("incusbr-1007\n"),
            _ip_addr_show_result(ipv4="10.212.132.1"),
            _incus_network_show_result(ipv4="10.212.132.1"),
        ]
        assert bridge_gateway_ipv4() == "10.212.132.1"
        assert mock_run.call_args_list[1][0][0][-1] == "incusbr-1007"


def test_builder_reads_the_profile_on_the_runtimes_remote(monkeypatch):
    """On macOS the runtime talks to `bubble-colima:`, while the CLI's default remote may be
    another server whose default profile names another bridge. The builder must read the profile
    on the runtime's remote, or it asks Colima for a network Colima does not have."""
    from bubble.images.builder import _get_bridge_cidr
    from bubble.runtime.incus import IncusRuntime

    monkeypatch.delenv("BUBBLE_INCUS_BRIDGE", raising=False)
    answers = {
        ("profile", "device", "get", "default", "eth0", "network"): "br-work\n",
        ("profile", "device", "get", "bubble-colima:default", "eth0", "network"): "incusbr0\n",
        ("network", "get", "br-work", "ipv4.address"): "10.20.30.1/24\n",
        ("network", "get", "bubble-colima:incusbr0", "ipv4.address"): "192.168.5.1/24\n",
    }

    def fake_incus(cmd, **kwargs):
        stdout = answers.get(tuple(cmd[1:]))
        if stdout is None:
            return subprocess.CompletedProcess(cmd, 1, "", "Error: Network not found")
        return subprocess.CompletedProcess(cmd, 0, stdout, "")

    with patch("bubble.incus_bridge.subprocess.run", side_effect=fake_incus):
        assert _get_bridge_cidr(IncusRuntime(remote="bubble-colima")) == "192.168.5.1/24"
        assert _get_bridge_cidr(IncusRuntime()) == "10.20.30.1/24"


def _host_incus(profile_network, kinds, kernel_ips, networks):
    """A fake subprocess.run for the listener path, answering by argv: the default profile's
    network, `ip -d link` kinds, kernel IPv4s, and what `incus network show` reports per name as
    (type, managed, ipv4 or None); a name missing from `networks` is one incus cannot show."""

    def run(cmd, **kwargs):
        if cmd[:4] == ["incus", "profile", "device", "get"]:
            return subprocess.CompletedProcess(cmd, 0, profile_network + "\n", "")
        if cmd[:4] == ["ip", "-j", "-d", "link"]:
            info = {"linkinfo": {"info_kind": kinds[cmd[-1]]}} if kinds.get(cmd[-1]) else {}
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps([{"ifname": cmd[-1], **info}]), ""
            )
        if cmd[:4] == ["ip", "-j", "addr", "show"]:
            return _ip_addr_show_result(ipv4=kernel_ips.get(cmd[-1]))
        if cmd[:3] == ["incus", "network", "show"]:
            if cmd[-1] not in networks:
                return subprocess.CompletedProcess(cmd, 1, "", "Error: Network not found")
            kind, managed, ipv4 = networks[cmd[-1]]
            config = f"config:\n  ipv4.address: {ipv4}/24\n" if ipv4 else "config: {}\n"
            stdout = f"{config}name: {cmd[-1]}\ntype: {kind}\nmanaged: {managed}\n"
            return subprocess.CompletedProcess(cmd, 0, stdout, "")
        raise AssertionError(f"unexpected command {cmd}")

    return run


def _listener_binds():
    """What both Linux listeners (auth proxy, artifact cache) would bind to."""
    from bubble.artifact_cache import _resolve_bind
    from bubble.auth_proxy import _resolve_tcp_bind

    return [_resolve_tcp_bind(), _resolve_bind()]


@pytest.mark.parametrize(
    ("kinds", "networks"),
    [
        ({}, {}),  # a physical NIC, and the incus network unavailable
        ({"eth0": "bridge"}, {}),  # a host bridge incus does not know
        ({}, {"eth0": ("physical", "false", None)}),  # incus sees the NIC, unmanaged
        ({}, {"eth0": ("bridge", "true", "192.168.1.10")}),  # incus agrees, the kernel does not
    ],
)
def test_listeners_refuse_an_unverified_profile_interface(monkeypatch, kinds, networks):
    """The default profile is read on the CLI's default remote and may name a host NIC. With the
    LAN address on that NIC and no incus network to compare against, the kernel check alone
    would bind both daemons to the LAN."""
    from bubble.artifact_cache import _resolve_bind
    from bubble.auth_proxy import _resolve_tcp_bind

    monkeypatch.delenv("BUBBLE_INCUS_BRIDGE", raising=False)
    monkeypatch.setattr("platform.system", lambda: "Linux")
    fake = _host_incus("eth0", kinds, {"eth0": "192.168.1.10"}, networks)
    with patch("bubble.incus_bridge.subprocess.run", side_effect=fake):
        for resolve in (_resolve_tcp_bind, _resolve_bind):
            with pytest.raises(BridgeDiscoveryError, match="eth0"):
                resolve()


@pytest.mark.parametrize("ipv4", ["10.212.132.1", None])
def test_listeners_bind_a_verified_project_bridge(monkeypatch, ipv4):
    """incus-user's restricted project sees its bridge as a managed bridge whose config is hidden
    (`config: {}`), so the gateway cannot be compared there; the bridge is still accepted."""
    monkeypatch.delenv("BUBBLE_INCUS_BRIDGE", raising=False)
    monkeypatch.setattr("platform.system", lambda: "Linux")
    fake = _host_incus(
        "incusbr-1007",
        {"incusbr-1007": "bridge"},
        {"incusbr-1007": "10.212.132.1"},
        {"incusbr-1007": ("bridge", "true", ipv4)},
    )
    with patch("bubble.incus_bridge.subprocess.run", side_effect=fake):
        assert _listener_binds() == [("10.212.132.1", "incusbr-1007")] * 2


def test_listeners_keep_incusbr0_and_the_override_as_before(monkeypatch):
    """incusbr0 (the historical default) and an operator's BUBBLE_INCUS_BRIDGE are not second-
    guessed: the kernel address is trusted when incus cannot show the network, as before."""
    monkeypatch.setattr("platform.system", lambda: "Linux")
    kernel = {"incusbr0": "10.156.104.1", "br-custom": "10.9.9.1"}
    monkeypatch.delenv("BUBBLE_INCUS_BRIDGE", raising=False)
    fake = _host_incus("incusbr0", {}, kernel, {})
    with patch("bubble.incus_bridge.subprocess.run", side_effect=fake):
        assert _listener_binds() == [("10.156.104.1", "incusbr0")] * 2
    monkeypatch.setenv("BUBBLE_INCUS_BRIDGE", "br-custom")
    with patch("bubble.incus_bridge.subprocess.run", side_effect=_host_incus("x", {}, kernel, {})):
        assert _listener_binds() == [("10.9.9.1", "br-custom")] * 2


# ---------------------------------------------------------------------------
# Network allowlist bridge ACCEPT
# ---------------------------------------------------------------------------


def test_allowlist_without_endpoint_omits_bridge_rule():
    script = _build_allowlist_script(["github.com"])
    assert "auth proxy" not in script
    assert "10.156.104.1" not in script


def test_allowlist_with_endpoint_emits_bridge_rule():
    script = _build_allowlist_script(["github.com"], auth_proxy_endpoint=("10.156.104.1", 7654))
    assert "# Allow direct access to the host's auth proxy (bridge flow)" in script
    assert "iptables -A OUTPUT -d 10.156.104.1 -p tcp --dport 7654 -j ACCEPT" in script


def test_allowlist_rejects_malformed_endpoint(mock_runtime):
    from bubble.network import apply_allowlist

    with pytest.raises(ValueError, match="Invalid auth proxy IP"):
        apply_allowlist(
            mock_runtime,
            "c",
            ["github.com"],
            auth_proxy_endpoint=("not-an-ip", 7654),
        )
    with pytest.raises(ValueError, match="Invalid auth proxy port"):
        apply_allowlist(
            mock_runtime,
            "c",
            ["github.com"],
            auth_proxy_endpoint=("10.156.104.1", -1),
        )


# ---------------------------------------------------------------------------
# setup_auth_proxy bridge flow
# ---------------------------------------------------------------------------


@pytest.fixture
def bridge_endpoint():
    return {"tcp": {"host": "10.156.104.1", "port": 7654}, "version": 3}


def _launch(mock_runtime, *, container="c", ip="10.156.104.42"):
    mock_runtime.launch(container, "base")
    mock_runtime._containers[container].ipv4 = ip


def test_setup_auth_proxy_skips_proxy_devices(mock_runtime, bridge_endpoint):
    """Local setup must not add any incus proxy-type device (the leak source)."""
    from bubble.github_token import setup_auth_proxy

    _launch(mock_runtime)
    with (
        patch("bubble.github_token._ensure_auth_proxy_endpoint", return_value=bridge_endpoint),
        patch("bubble.auth_proxy.generate_auth_token", return_value="tok-bridge"),
    ):
        result = setup_auth_proxy(mock_runtime, "c", "kim-em", "bubble", gh_enabled=True, config={})

    assert result is True
    added_proxy_devices = [
        call for call in mock_runtime.calls if call[0] == "add_device" and call[3] == "proxy"
    ]
    assert added_proxy_devices == [], "local flow must not add a proxy device"


def test_setup_auth_proxy_gh_records_bridge_endpoint_no_disk(mock_runtime, bridge_endpoint):
    """gh setup records the bridge endpoint for the in-container forwarder
    and adds NO disk/proxy device."""
    from bubble.github_token import setup_auth_proxy

    _launch(mock_runtime)
    with (
        patch("bubble.github_token._ensure_auth_proxy_endpoint", return_value=bridge_endpoint),
        patch("bubble.auth_proxy.generate_auth_token", return_value="tok-bridge"),
        patch("bubble.github_token._resolve_rest_api", return_value=True),
    ):
        setup_auth_proxy(mock_runtime, "c", "kim-em", "bubble", gh_enabled=True, config={})

    # No devices of any kind for auth/gh (no disk mount, no proxy device).
    assert [c for c in mock_runtime.calls if c[0] == "add_disk"] == []
    assert [c for c in mock_runtime.calls if c[0] == "add_device"] == []
    # gh config writes the bridge endpoint + the forwarder socket path.
    payload = " ".join(str(c[2]) for c in mock_runtime.calls if c[0] == "exec")
    assert "/etc/bubble/gh/bridge" in payload
    assert "10.156.104.1:7654" in payload
    assert "/home/user/.bubble/gh.sock" in payload


def test_setup_auth_proxy_git_config_uses_bridge_url(mock_runtime, bridge_endpoint):
    """The .gitconfig payload routes through the bridge URL, not 127.0.0.1."""
    from bubble.github_token import setup_auth_proxy

    _launch(mock_runtime)
    with (
        patch("bubble.github_token._ensure_auth_proxy_endpoint", return_value=bridge_endpoint),
        patch("bubble.auth_proxy.generate_auth_token", return_value="tok-bridge"),
    ):
        setup_auth_proxy(mock_runtime, "c", "kim-em", "bubble", gh_enabled=False, config={})

    payload = " ".join(str(c[2]) for c in mock_runtime.calls if c[0] == "exec")
    assert "http://10.156.104.1:7654/git/" in payload
    assert "http://127.0.0.1:7654/git/" not in payload


def test_setup_auth_proxy_returns_false_without_endpoint(mock_runtime):
    """No daemon endpoint => fail (no legacy proxy-device fallback for local)."""
    from bubble.github_token import setup_auth_proxy

    _launch(mock_runtime)
    with patch("bubble.github_token._ensure_auth_proxy_endpoint", return_value=None):
        result = setup_auth_proxy(
            mock_runtime, "c", "kim-em", "bubble", gh_enabled=False, config={}
        )

    assert result is False
    proxy_devices = [c for c in mock_runtime.calls if c[0] == "add_device" and c[3] == "proxy"]
    assert proxy_devices == [], "local flow must never add a proxy device"


def test_setup_auth_proxy_fails_closed_on_loopback_endpoint(mock_runtime):
    """A loopback endpoint (daemon couldn't find the bridge) is unreachable
    from the container => fail closed, no devices, no token-config exec."""
    from bubble.github_token import setup_auth_proxy

    _launch(mock_runtime)
    loopback = {"tcp": {"host": "127.0.0.1", "port": 7654}, "version": 3}
    with (
        patch("bubble.github_token._ensure_auth_proxy_endpoint", return_value=loopback),
        patch("bubble.auth_proxy.generate_auth_token", return_value="tok") as mock_gen,
    ):
        result = setup_auth_proxy(mock_runtime, "c", "kim-em", "bubble", gh_enabled=True, config={})

    assert result is False
    mock_gen.assert_not_called()
    assert [c for c in mock_runtime.calls if c[0] in ("add_device", "add_disk")] == []


def test_setup_auth_proxy_fails_closed_when_egress_cannot_open(mock_runtime, bridge_endpoint):
    """If the egress ACCEPT can't be installed on a restricted bubble,
    setup fails closed instead of reporting a config the bubble can't use."""
    from bubble.github_token import setup_auth_proxy

    _launch(mock_runtime)
    with (
        patch("bubble.github_token._ensure_auth_proxy_endpoint", return_value=bridge_endpoint),
        patch("bubble.github_token._allow_bridge_egress", return_value=False),
        patch("bubble.auth_proxy.generate_auth_token", return_value="tok") as mock_gen,
    ):
        result = setup_auth_proxy(mock_runtime, "c", "kim-em", "bubble", gh_enabled=True, config={})

    assert result is False
    mock_gen.assert_not_called()


def test_endpoint_alive_health_check(monkeypatch):
    """_ensure_auth_proxy_endpoint ignores a stale endpoint whose TCP
    listener is dead, and trusts one that's live."""
    import bubble.github_token as gt

    endpoint = {"tcp": {"host": "10.156.104.1", "port": 7654}, "version": 3}
    monkeypatch.setattr(gt, "_read_endpoint_file", lambda _p: endpoint)
    monkeypatch.setattr("bubble.automation.is_auth_proxy_installed", lambda: True)
    installs = []
    monkeypatch.setattr(
        "bubble.automation.install_auth_proxy_daemon", lambda **_kwargs: installs.append(True)
    )
    monkeypatch.setattr("time.sleep", lambda _seconds: None)

    # Dead listener => refresh once, then None (fail closed).
    monkeypatch.setattr(gt, "_endpoint_alive", lambda _e: False)
    assert gt._ensure_auth_proxy_endpoint() is None
    assert len(installs) == 1

    # Live listener => returns the endpoint without another refresh.
    monkeypatch.setattr(gt, "_endpoint_alive", lambda _e: True)
    assert gt._ensure_auth_proxy_endpoint() == endpoint
    assert len(installs) == 1


def test_endpoint_alive_needs_a_live_pid_and_a_listener(monkeypatch):
    """A live pid is not enough: after incus rebuilds its bridge the daemon
    keeps running while its socket stays bound to the old interface, so the
    endpoint must also answer a TCP connect."""
    import bubble.github_token as gt

    checked, probed = [], []
    endpoint = {
        "tcp": {"host": "10.156.104.1", "port": 7654},
        "version": 3,
        "pid": 4242,
    }

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    def answering(addr, timeout=None):
        probed.append(addr)
        return _Conn()

    def refused(addr, timeout=None):
        probed.append(addr)
        raise ConnectionRefusedError(111, "Connection refused")

    monkeypatch.setattr("os.kill", lambda pid, sig: checked.append((pid, sig)))
    monkeypatch.setattr("socket.create_connection", answering)
    assert gt._endpoint_alive(endpoint) is True
    assert checked == [(4242, 0)]
    assert probed == [("10.156.104.1", 7654)]

    # The bridge was rebuilt: the pid is alive, nothing answers.
    monkeypatch.setattr("socket.create_connection", refused)
    assert gt._endpoint_alive(endpoint) is False

    # A dead pid is enough to say no; there is nothing to probe.
    probed.clear()
    monkeypatch.setattr("os.kill", lambda _pid, _sig: (_ for _ in ()).throw(ProcessLookupError()))
    assert gt._endpoint_alive(endpoint) is False
    assert probed == []

    for malformed in (
        {"tcp": None, "pid": 4242},
        {"tcp": {"host": "", "port": 7654}, "pid": 4242},
        {"tcp": {"host": "127.0.0.1", "port": True}, "pid": 4242},
        {"tcp": {"host": "127.0.0.1", "port": 0}, "pid": 4242},
    ):
        assert gt._endpoint_alive(malformed) is False


def _bound_server(bound_ifindex=4, device="incusbr0"):
    """A BridgeBoundHTTPServer as it stands after binding, without a real socket."""
    from bubble.auth_proxy import BridgeBoundHTTPServer

    server = BridgeBoundHTTPServer.__new__(BridgeBoundHTTPServer)
    server._bind_device = device
    server._bound_ifindex = bound_ifindex
    server._next_device_check = 0.0
    return server


def test_bridge_listener_keeps_serving_while_its_interface_is_unchanged(monkeypatch):
    server = _bound_server()
    monkeypatch.setattr("socket.if_nametoindex", lambda name: 4)
    assert server.device_changed() is None
    server.service_actions()  # does not raise


def test_bridge_listener_exits_when_its_interface_is_recreated(monkeypatch):
    """incusd restarts, the bridge comes back under a new index, and the
    socket bound to the old one hears nothing: exit, so Restart=always
    brings up a listener on the bridge as it is now."""
    server = _bound_server(bound_ifindex=4)
    monkeypatch.setattr("socket.if_nametoindex", lambda name: 6831)
    assert "recreated" in server.device_changed()
    with pytest.raises(SystemExit, match="incusbr0 was recreated"):
        server.service_actions()


def test_bridge_listener_exits_when_its_interface_is_gone(monkeypatch):
    server = _bound_server()

    def gone(name):
        raise OSError(19, "No such device")

    monkeypatch.setattr("socket.if_nametoindex", gone)
    with pytest.raises(SystemExit, match="no longer exists"):
        server.service_actions()


def test_bridge_listener_checks_its_interface_at_most_every_interval(monkeypatch):
    server = _bound_server()
    calls = []
    monkeypatch.setattr("socket.if_nametoindex", lambda name: calls.append(name) or 4)
    clock = [100.0]
    monkeypatch.setattr("time.monotonic", lambda: clock[0])
    server.service_actions()
    server.service_actions()
    assert calls == ["incusbr0"]
    clock[0] += server.DEVICE_CHECK_INTERVAL
    server.service_actions()
    assert calls == ["incusbr0", "incusbr0"]


def test_allow_bridge_egress_no_iptables_is_ok(mock_runtime):
    """No iptables in the container (unrestricted egress) => returns True."""
    from bubble.github_token import _allow_bridge_egress
    from bubble.runtime.incus import IncusError

    def raise_127(*a, **kw):
        raise IncusError(127, ["bash"], "", "iptables: not found")

    mock_runtime.exec = raise_127
    assert _allow_bridge_egress(mock_runtime, "c", "10.0.0.1", 7654) is True


def test_token_has_no_ip_binding(tmp_path, monkeypatch):
    """Tokens are plain bearer credentials with no source-IP field."""
    from bubble import auth_proxy

    monkeypatch.setattr(auth_proxy, "AUTH_PROXY_TOKENS", tmp_path / "tokens.json")
    token = auth_proxy.generate_auth_token("c", "kim-em", "bubble")
    info = auth_proxy.AuthTokenRegistry().lookup(token)
    assert info is not None
    assert "container_ip" not in info
    assert info["owner"] == "kim-em"
    assert info["repo"] == "bubble"


def test_authenticate_accepts_valid_token_any_source(tmp_path, monkeypatch):
    """_authenticate validates the bearer token and ignores source address."""
    from bubble import auth_proxy

    monkeypatch.setattr(auth_proxy, "AUTH_PROXY_TOKENS", tmp_path / "tokens.json")
    token = auth_proxy.generate_auth_token("c", "kim-em", "bubble")

    class StubHandler:
        token_registry = auth_proxy.AuthTokenRegistry()

        def __init__(self, source_ip, tok):
            self.client_address = (source_ip, 12345)
            self.headers = {"X-Bubble-Token": tok}
            self._errors = []

        def _get_container_token(self):
            return self.headers.get("X-Bubble-Token")

        def _send_error(self, code, msg):
            self._errors.append((code, msg))

    # Any source IP with a valid token authenticates.
    for ip in ("10.156.104.42", "10.156.104.99", ""):
        h = StubHandler(ip, token)
        assert auth_proxy.AuthProxyHandler._authenticate(h) is not None
        assert h._errors == []

    # An unknown token is rejected.
    bad = StubHandler("10.156.104.42", "not-a-real-token")
    assert auth_proxy.AuthProxyHandler._authenticate(bad) is None
    assert bad._errors and bad._errors[0][0] == 403

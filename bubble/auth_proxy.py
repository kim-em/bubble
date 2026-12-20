"""HTTP reverse proxy for repo-scoped GitHub authentication.

Keeps the host's GitHub token on the host side. Containers use
git's `url.insteadOf` to route HTTPS requests through this proxy,
which validates the request targets the allowed repository, then
adds the real Authorization header before forwarding to GitHub.

The host GitHub token never enters the container. Each container
gets a per-container bearer token that only works against this
proxy and is scoped to a single repository.

Access policies (per-container):
  rest_api:       whether repo-scoped REST API access is allowed
  graphql_read:   "whitelisted", "unrestricted", or "none"
  graphql_write:  "whitelisted", "unrestricted", or "none"
  push_repos:     additional owner/repo forks allowed for git fetch+push
                  only (REST/GraphQL stay scoped to the base owner/repo)

Security model:
- Git: strict 4-pattern allowlist (git smart HTTP protocol only)
- REST API: path-validated against /repos/{owner}/{repo}/...
- GraphQL: controlled by graphql_read/graphql_write policies
- Path canonicalization rejects encoded separators, dot-segments,
  duplicate slashes
- Redirect following for API responses (CI logs) with hardened rules:
  GET/HEAD only, HTTPS only, allowlisted hosts, max 2 hops,
  auth headers stripped, response size capped
- Pinned outbound to github.com/api.github.com with TLS verification
- Ignores ambient HTTPS_PROXY/ALL_PROXY to prevent token leakage
- Per-container token isolation via X-Bubble-Token or Authorization header
- Rate limited + logged (reuses relay patterns)

The security boundary is incus container isolation plus the secrecy of
the per-container token. The token is a bearer credential: it is
256-bit random, scoped to a single owner/repo, validated on every
request, and stored only in the issuing container's filesystem (mode
0600). The bridge listener is reachable by any container on the bridge
(required for git), but reachability is not access — only a valid token
grants the scoped GitHub operations. There is intentionally no
source-IP binding: it would only matter after a container-root
compromise had *also* stolen another bubble's token (which requires
breaking incus isolation), and enforcing it forced fragile,
platform-specific kernel/network preconditions for negligible gain.

Listeners:
- On Linux: TCP on the incus bridge gateway IP (typically 10.156.104.1),
  restricted to ``incusbr0`` via ``SO_BINDTODEVICE``. Containers reach
  the daemon directly through the bridge so no per-bubble incus proxy
  device is needed.
- On macOS (Colima): TCP on the Colima bridge IP.

``gh`` reaches this same TCP listener through a tiny unix→TCP forwarder
that runs inside each container (see the gh tool wrapper) — gh wants a
Unix socket, the forwarder gives it one locally and relays to the
bridge. There is no host-side Unix socket and no incus ``proxy`` device.

The listener endpoint is written to ``~/.bubble/auth-proxy.endpoint``
(JSON). ``auth-proxy.port`` is also written for backwards compat.
"""

import base64
import json
import logging
import os
import re
import socket
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import (
    BaseHandler,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
)

from . import __version__
from .config import AUTH_PROXY_DIR
from .token_store import RateLimiter as _RateLimiter
from .token_store import RateWindow, TokenStore, setup_file_logging

# The daemon is a host singleton that always uses ~/.bubble (see
# AUTH_PROXY_DIR in config.py). Both the daemon and callers running under a
# custom BUBBLE_HOME must resolve these files against that fixed location so
# they agree on where the endpoint and per-container tokens live.
AUTH_PROXY_PORT_FILE = AUTH_PROXY_DIR / "auth-proxy.port"
AUTH_PROXY_ENDPOINT_FILE = AUTH_PROXY_DIR / "auth-proxy.endpoint"
AUTH_PROXY_LOG = AUTH_PROXY_DIR / "auth-proxy.log"
AUTH_PROXY_TOKENS = AUTH_PROXY_DIR / "auth-tokens.json"

# Default port (configurable via config.toml)
DEFAULT_PORT = 7654

# Maximum concurrent handler threads (HTTPServer is threaded)
MAX_CONCURRENT_HANDLERS = 8

# Maximum request body size for git pack data (256 MB)
MAX_BODY_SIZE = 256 * 1024 * 1024

# Rate limiting: per-container
RATE_LIMIT_PER_MINUTE = 60
RATE_LIMIT_PER_HOUR = 600

# Maximum tracked containers
MAX_TRACKED_CONTAINERS = 100

# Pre-flight result cache TTLs (seconds). Positive results are cached longer
# to avoid re-querying for legitimate repeated mutations on the same node.
# Negative results are cached briefly to blunt loops on bad/never-resolving IDs
# without keeping stale "missing" answers around.
PREFLIGHT_POSITIVE_CACHE_TTL = 300.0
PREFLIGHT_NEGATIVE_CACHE_TTL = 60.0
MAX_PREFLIGHT_CACHE_ENTRIES = 1024

# ---------------------------------------------------------------------------
# Path patterns
# ---------------------------------------------------------------------------

# Allowed git smart HTTP path patterns (the only 4 patterns git uses)
# Matches: /{owner}/{repo}[.git]/info/refs?service=git-{upload,receive}-pack
#          /{owner}/{repo}[.git]/git-{upload,receive}-pack
_VALID_OWNER_REPO = r"[a-zA-Z0-9._-]+"
_GIT_PATH_RE = re.compile(
    r"^/git/"
    + _VALID_OWNER_REPO
    + r"/"
    + _VALID_OWNER_REPO
    + r"(?:\.git)?"
    + r"/(info/refs|git-upload-pack|git-receive-pack)$"
)

# Allowed query strings for git endpoints
_ALLOWED_QUERIES = {
    "info/refs": {"service=git-upload-pack", "service=git-receive-pack"},
    "git-upload-pack": set(),
    "git-receive-pack": set(),
}

# REST API path pattern: /repos/{owner}/{repo}/...
_API_PATH_RE = re.compile(r"^/repos/" + _VALID_OWNER_REPO + r"/" + _VALID_OWNER_REPO + r"(/.*)?$")

# GitHub's own pagination links name the repository by its numeric database id, not by
# owner/name: the Link header of `/repos/{owner}/{repo}/pulls/N/comments?per_page=100`
# points page 2 at `/repositories/{id}/pulls/N/comments?per_page=100&page=2` (likewise for
# issue comments). A client that follows Link headers (`gh api --paginate`, Octokit's
# paginate) therefore reaches the proxy with a path the owner/name allowlist cannot match,
# and every list longer than one page fails from page 2 on. The proxy resolves the scoped
# repository's id once and rewrites such a path to the `/repos/{owner}/{repo}/...` form
# before the ordinary validation, so the allowlist stays exactly as strict.
_REPOSITORY_ID_PATH_RE = re.compile(r"^/repositories/(\d+)(/.*)?$")


def rewrite_repository_id_path(path: str, repo_id: str | None, owner: str, repo: str) -> str | None:
    """`/repositories/{id}/rest` -> `/repos/{owner}/{repo}/rest` when `id` is the scoped
    repository's database id; None for any other path or id (caller refuses it)."""
    m = _REPOSITORY_ID_PATH_RE.match(path)
    if not m or not repo_id or m.group(1) != str(repo_id):
        return None
    return f"/repos/{owner}/{repo}{m.group(2) or ''}"


# GitHub hosts
GITHUB_HOST = "github.com"
GITHUB_URL = f"https://{GITHUB_HOST}"
GITHUB_API_HOST = "api.github.com"
GITHUB_API_URL = f"https://{GITHUB_API_HOST}"

# Redirect following for API responses (e.g. CI log downloads)
MAX_REDIRECT_HOPS = 2
MAX_REDIRECT_RESPONSE_SIZE = 256 * 1024 * 1024  # 256 MB
REDIRECT_TIMEOUT = 60  # seconds

# Hosts allowed as redirect targets (fnmatch patterns)
_REDIRECT_ALLOWED_HOSTS = [
    "*.blob.core.windows.net",
    "*.githubusercontent.com",
]

# Response headers stripped before forwarding to the container. The container
# authenticates to the proxy with its bubble token only — no other state should
# bridge container and GitHub. The hop-by-hop entries are stripped because the
# proxy terminates the upstream connection (RFC 7230 §6.1). The remaining
# entries close auxiliary channels: Authorization / Proxy-Authorization could
# echo upstream credentials; Set-Cookie would let GitHub (or an attacker
# substituting an upstream response) plant client-side state the container
# could replay against an exfil target; WWW-Authenticate / Proxy-Authenticate
# prompt the client into a separate auth scheme outside the bubble token model.
_STRIPPED_RESPONSE_HEADERS = frozenset(
    {
        # Hop-by-hop (RFC 7230 §6.1)
        "transfer-encoding",
        "connection",
        "keep-alive",
        "te",
        "trailer",
        "upgrade",
        "proxy-authenticate",
        "proxy-authorization",
        # Auxiliary auth/state channels
        "authorization",
        "set-cookie",
        "www-authenticate",
    }
)

# On 4xx responses the Location header is purely informational (no redirect
# follow happens) and would disclose upstream redirect targets — including
# blob-storage URLs that already passed our redirect allowlist. Strip it on
# error pass-through but keep it on 3xx so the container can follow redirects
# the proxy explicitly chose not to handle.
_STRIPPED_4XX_RESPONSE_HEADERS = _STRIPPED_RESPONSE_HEADERS | {"location"}

logger = logging.getLogger("bubble.auth_proxy")


# ---------------------------------------------------------------------------
# Token management (backed by shared TokenStore)
# ---------------------------------------------------------------------------


def normalize_push_repos(push_repos) -> list[str]:
    """Normalize a list of ``owner/repo`` fork specs for token storage.

    Lower-cases each entry, drops blanks and anything not shaped like
    ``owner/repo``, and de-duplicates while preserving order. Returns a
    list of lower-cased ``owner/repo`` strings (possibly empty).
    """
    seen: set[str] = set()
    result: list[str] = []
    for raw in push_repos or []:
        spec = (raw or "").strip().lower()
        parts = spec.split("/")
        if len(parts) != 2 or not parts[0] or not parts[1]:
            continue
        if spec not in seen:
            seen.add(spec)
            result.append(spec)
    return result


def generate_auth_token(
    container_name: str,
    owner: str,
    repo: str,
    rest_api: bool = True,
    graphql_read: str = "whitelisted",
    graphql_write: str = "whitelisted",
    push_repos: list[str] | None = None,
) -> str:
    """Generate an auth proxy token for a container.

    The token maps to (container_name, owner, repo, rest_api, graphql_read,
    graphql_write, push_repos) — the proxy uses this to validate requests
    and enforce the access policy.

    ``push_repos`` is a set of additional ``owner/repo`` forks the
    container may git fetch from and push to. REST and GraphQL stay scoped
    to the base ``owner/repo``; the forks get git access only. This
    unblocks the fork-PR workflow (push commits to the contributor's fork
    while reviews/CI live on the base repo).

    The token is a 256-bit bearer credential: possession grants the
    scoped access. It lives only in the issuing container's filesystem
    (mode 0600); cross-container isolation is incus's job. There is no
    source-IP binding — see the security notes in the module docstring.

    Uses file locking to prevent read-modify-write races.
    """
    account = os.environ.get("BUBBLE_GITHUB_ACCOUNT")
    credential = {}
    if account:
        from .github_token import select_github_account

        credential = {"github_account": account, "github_token": select_github_account(account)}
    store = _account_token_store() if account else TokenStore(AUTH_PROXY_TOKENS)
    return store.generate(
        {
            "container": container_name,
            "owner": owner,
            "repo": repo,
            "rest_api": rest_api,
            "graphql_read": graphql_read,
            "graphql_write": graphql_write,
            "push_repos": normalize_push_repos(push_repos),
            **credential,
        }
    )


def _account_token_store() -> TokenStore:
    # Old daemons read only auth-tokens.json. Account-bound tokens must be invisible to them:
    # a daemon downgrade should reject these containers, never authenticate with the default.
    return TokenStore(AUTH_PROXY_TOKENS.with_name("github-account-tokens.json"))


def prune_account_tokens(existing_containers: set[str], candidates: set[str] | None = None) -> None:
    """Remove credentials for deleted local containers after a successful runtime inventory."""
    from .lifecycle import get_bubble_info

    def stale(info):
        container = info.get("container")
        if candidates is not None and container not in candidates:
            return False
        registered = get_bubble_info(container) or {}
        return container not in existing_containers and not registered.get("remote_host")

    _account_token_store().remove(stale)


def _prune_stale_account_tokens() -> None:
    import platform
    import shutil
    import subprocess

    candidates = {
        info["container"]
        for info in _account_token_store().values()
        if isinstance(info, dict) and isinstance(info.get("container"), str)
    }
    if not candidates:
        return
    incus = shutil.which("incus")
    if not incus:
        logger.warning("Cannot inventory containers; retaining account token records")
        return
    command = [incus, "list"]
    if platform.system() == "Darwin":
        from .runtime.colima import BUBBLE_INCUS_REMOTE

        command.append(f"{BUBBLE_INCUS_REMOTE}:")
    command += ["--fast", "--format=json"]
    try:
        # Raw bounded inventory: never trigger dependency installation or runtime initialization.
        result = subprocess.run(command, check=True, capture_output=True, text=True, timeout=10)
        containers = json.loads(result.stdout)
        if not isinstance(containers, list):
            return
        existing = {container["name"] for container in containers}
    except Exception:
        # An unavailable runtime is not evidence that any container was deleted.
        logger.warning("Cannot inventory containers; retaining account token records")
        return
    prune_account_tokens(existing, candidates)


def remove_auth_tokens(container_name: str):
    """Remove all auth proxy tokens for a container (e.g. on pop)."""
    for store in (TokenStore(AUTH_PROXY_TOKENS), _account_token_store()):
        store.remove(lambda v: v.get("container") == container_name)


def _load_tokens() -> dict:
    """Load token registry from disk."""
    return {**TokenStore(AUTH_PROXY_TOKENS)._load(), **_account_token_store()._load()}


class AuthTokenRegistry:
    """Thread-safe token lookup with file-based persistence.

    Caches the tokens file and reloads when the mtime changes.
    """

    def __init__(self):
        self._store = TokenStore(AUTH_PROXY_TOKENS)
        self._account_store = _account_token_store()

    def lookup(self, token: str) -> dict | None:
        """Look up a token. Returns {container, owner, repo} or None."""
        return self._account_store.lookup(token) or self._store.lookup(token)


class ProxyRateLimiter(_RateLimiter):
    """Per-container rate limiter for the auth proxy.

    More generous than the relay (git does many requests per operation).
    """

    def __init__(self):
        super().__init__(
            windows=[RateWindow(60, RATE_LIMIT_PER_MINUTE), RateWindow(3600, RATE_LIMIT_PER_HOUR)],
            max_tracked=MAX_TRACKED_CONTAINERS,
        )


# ---------------------------------------------------------------------------
# Path validation
# ---------------------------------------------------------------------------


def validate_path(
    path: str,
    query: str,
    owner: str,
    repo: str,
    push_repos: list[str] | None = None,
) -> str | None:
    """Validate a request path against the git smart HTTP allowlist.

    Git (both fetch and push) is allowed against the base ``owner/repo``
    and against any repo in ``push_repos`` (the contributor's forks). REST
    and GraphQL remain base-scoped and are validated elsewhere.

    Returns an error message string, or None if the path is valid.
    """
    # Reject encoded separators and dot-segments in raw path
    if "%2f" in path.lower() or "%2F" in path:
        return "Encoded path separators not allowed"
    if "%2e" in path.lower() or "%2E" in path:
        return "Encoded dots not allowed"
    if "//" in path:
        return "Duplicate slashes not allowed"
    if "/.." in path or "../" in path:
        return "Dot-segments not allowed"

    # Match against the allowlist
    m = _GIT_PATH_RE.match(path)
    if not m:
        return "Path does not match git smart HTTP pattern"

    # Extract owner/repo from path
    # Path format: /git/{owner}/{repo}[.git]/{endpoint}
    parts = path.split("/")
    # parts[0] = '', parts[1] = 'git', parts[2] = owner, parts[3] = repo[.git], ...
    path_owner = parts[2]
    path_repo = parts[3]
    # Strip .git suffix if present
    if path_repo.endswith(".git"):
        path_repo = path_repo[:-4]

    # Validate owner/repo matches the base repo or an allowed fork, case-insensitively on all three.
    # push_repos is lower-cased at token creation; lower-case it here too so validate_path is self-
    # contained — a caller passing a mixed-case fork (e.g. "Login/Fork") isn't 403'd as a mismatch.
    allowed = {f"{owner.lower()}/{repo.lower()}"}
    allowed.update(r.lower() for r in (push_repos or []))
    if f"{path_owner.lower()}/{path_repo.lower()}" not in allowed:
        return f"Repository mismatch: {path_owner}/{path_repo} != {owner}/{repo}"

    # Validate query string
    endpoint = m.group(1)
    allowed = _ALLOWED_QUERIES.get(endpoint, set())
    if endpoint == "info/refs":
        if query not in allowed:
            return f"Invalid query string for {endpoint}: {query}"
    else:
        if query:
            return f"Unexpected query string for {endpoint}"

    return None


def _build_github_url(path: str, query: str) -> str:
    """Build the upstream GitHub URL from a validated git request path.

    Strips the /git/ prefix and constructs the full GitHub URL.
    """
    # Remove /git/ prefix
    github_path = path[4:]  # "/git/owner/repo/..." -> "/owner/repo/..."
    url = f"{GITHUB_URL}{github_path}"
    if query:
        url += f"?{query}"
    return url


def _build_api_url(path: str, query: str) -> str:
    """Build the upstream GitHub API URL from a validated API path."""
    url = f"{GITHUB_API_URL}{path}"
    if query:
        url += f"?{query}"
    return url


# ---------------------------------------------------------------------------
# API path validation
# ---------------------------------------------------------------------------


def validate_api_path(path: str, query: str, method: str, owner: str, repo: str) -> str | None:
    """Validate a REST API request path.

    REST is always repo-scoped by path validation, so all HTTP methods
    are allowed when REST access is enabled.

    Returns an error message string, or None if the path is valid.
    """
    # Same encoding/traversal checks as git paths
    if "%2f" in path.lower() or "%2F" in path:
        return "Encoded path separators not allowed"
    if "%2e" in path.lower() or "%2E" in path:
        return "Encoded dots not allowed"
    if "//" in path:
        return "Duplicate slashes not allowed"
    if "/.." in path or "../" in path:
        return "Dot-segments not allowed"

    # Match against repo-scoped API path pattern
    m = _API_PATH_RE.match(path)
    if not m:
        return "Path does not match /repos/{owner}/{repo}/... pattern"

    # Extract owner/repo from path
    parts = path.split("/")
    # parts[0] = '', parts[1] = 'repos', parts[2] = owner, parts[3] = repo, ...
    path_owner = parts[2]
    path_repo = parts[3]

    if path_owner.lower() != owner.lower() or path_repo.lower() != repo.lower():
        return f"Repository mismatch: {path_owner}/{path_repo} != {owner}/{repo}"

    return None


# ---------------------------------------------------------------------------
# GraphQL validation (level 3+)
# ---------------------------------------------------------------------------


def _skip_braced_tokens(tokens: list, start: int) -> int:
    """Skip a balanced { ... } block in a token list starting at *start*.

    tokens[start] must be a '{' punct token.
    Returns the index after the closing '}', or -1 on error.
    """
    if start >= len(tokens) or tokens[start].value != "{":
        return -1
    depth = 1
    i = start + 1
    while i < len(tokens) and depth > 0:
        v = tokens[i].value
        if v == "{":
            depth += 1
        elif v == "}":
            depth -= 1
        i += 1
    return i if depth == 0 else -1


def _collect_graphql_op_types(query: str) -> list[str]:
    """Extract ALL operation types from a GraphQL document.

    Returns a list of operation types found (e.g. ['query', 'mutation']).
    Handles line comments, fragment definitions, and anonymous queries.
    Multiple operations in a single document are all reported.

    Uses the string-aware tokenizer from graphql_validator so that braces
    inside string literals are not miscounted.
    """
    from .graphql_validator import _tokenize

    tokens = _tokenize(query)
    if not tokens:
        return []

    ops: list[str] = []
    i = 0

    while i < len(tokens):
        tok = tokens[i]

        # Anonymous query starts with {
        if tok.kind == "punct" and tok.value == "{":
            ops.append("query")
            end = _skip_braced_tokens(tokens, i)
            if end == -1:
                break
            i = end
            continue

        if tok.kind == "ident":
            # Skip fragment definitions: fragment Name on Type { ... }
            if tok.value == "fragment":
                # Scan forward to the opening brace
                j = i + 1
                while j < len(tokens) and tokens[j].value != "{":
                    j += 1
                if j >= len(tokens):
                    break
                end = _skip_braced_tokens(tokens, j)
                if end == -1:
                    break
                i = end
                continue

            # Check for operation keyword
            if tok.value.lower() in ("query", "mutation", "subscription"):
                ops.append(tok.value.lower())
                # Scan forward to the opening brace
                j = i + 1
                while j < len(tokens) and tokens[j].value != "{":
                    j += 1
                if j >= len(tokens):
                    break
                end = _skip_braced_tokens(tokens, j)
                if end == -1:
                    break
                i = end
                continue

        # Unrecognized token — stop parsing
        break

    return ops


def _parse_graphql_op_type(query: str) -> str | None:
    """Extract the highest-privilege operation type from a GraphQL document.

    Returns 'mutation' if any mutation is present, 'subscription' if any
    subscription is present, 'query' if only queries, or None if empty.

    This is the safe classifier: if a document contains both a query and
    a mutation, it returns 'mutation' regardless of operationName.
    """
    ops = _collect_graphql_op_types(query)
    if not ops:
        return None
    # Return the most dangerous operation type present
    if "subscription" in ops:
        return "subscription"
    if "mutation" in ops:
        return "mutation"
    return "query"


def classify_graphql(body: bytes) -> tuple[str | None, str | None]:
    """Classify a GraphQL request body.

    Returns (operation_type, error_message).
    operation_type is 'query' or 'mutation' if valid, None on error.
    error_message is set on validation failure.

    Security: scans ALL operations in the document and returns the
    most dangerous one. This prevents operationName-based bypasses
    where a query is listed first but a mutation is selected for
    execution.
    """
    try:
        data = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None, "Malformed JSON body"

    if isinstance(data, list):
        return None, "Batched requests not allowed"

    if not isinstance(data, dict):
        return None, "Invalid request format"

    query_str = data.get("query")
    if not query_str or not isinstance(query_str, str):
        return None, "Missing or invalid 'query' field"

    op_type = _parse_graphql_op_type(query_str)
    if op_type is None:
        return None, "Could not determine operation type"

    if op_type == "subscription":
        return None, "Subscriptions not supported"

    return op_type, None


# ---------------------------------------------------------------------------
# Redirect following for API responses
# ---------------------------------------------------------------------------


def _is_redirect_host_allowed(host: str) -> bool:
    """Check if a redirect target host is in the allowlist."""
    import fnmatch

    host = host.lower()
    return any(fnmatch.fnmatch(host, pat) for pat in _REDIRECT_ALLOWED_HOSTS)


def _follow_redirect(
    location: str, hops_remaining: int, method: str = "GET"
) -> tuple[int, list[tuple[str, str]], bytes]:
    """Follow a redirect URL with hardened rules.

    Returns (status_code, headers_list, body). Headers are returned as a
    list of (name, value) tuples to preserve repeated headers (e.g. Link
    pagination headers).

    Raises ValueError on policy violations.
    """
    parsed = urlparse(location)
    if parsed.scheme != "https":
        raise ValueError(f"Redirect to non-HTTPS URL: {location}")

    if not _is_redirect_host_allowed(parsed.hostname or ""):
        raise ValueError(f"Redirect to disallowed host: {parsed.hostname}")

    if hops_remaining <= 0:
        raise ValueError("Too many redirects")

    ctx = ssl.create_default_context()
    opener = build_opener(
        ProxyHandler({}),
        HTTPSHandler(context=ctx),
        _NoRedirectHandler(),
    )

    req = Request(location, method=method)
    # Do NOT send Authorization or other sensitive headers to redirect target
    try:
        resp = opener.open(req, timeout=REDIRECT_TIMEOUT)
    except HTTPError as e:
        if 300 <= e.code < 400:
            next_location = e.headers.get("Location")
            if next_location:
                return _follow_redirect(next_location, hops_remaining - 1, method=method)
        raise

    # Read body with size cap
    body_parts = []
    total = 0
    while True:
        chunk = resp.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_REDIRECT_RESPONSE_SIZE:
            raise ValueError("Redirect response too large")
        body_parts.append(chunk)

    return resp.status, resp.getheaders(), b"".join(body_parts)


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------


class _NoRedirectHandler(BaseHandler):
    """urllib handler that rejects all HTTP redirects.

    Raises HTTPError for any 3xx response so the caller can return it
    to the client as-is without following the redirect (which would
    forward the Authorization header to a non-GitHub host).
    """

    def http_error_301(self, req, fp, code, msg, headers):
        raise HTTPError(req.full_url, code, msg, headers, fp)

    http_error_302 = http_error_301
    http_error_303 = http_error_301
    http_error_307 = http_error_301
    http_error_308 = http_error_301


class GitHubTokenRefresher:
    """Thread-safe GitHub token with automatic refresh on 401.

    The ``gh`` CLI stores OAuth tokens (``gho_*``) that expire after ~8 hours.
    Running ``gh auth token`` triggers an automatic refresh via the stored
    refresh token.  This class re-fetches the token when prompted, with a
    cooldown to avoid hammering ``gh`` on persistent auth failures.
    """

    _MIN_REFRESH_INTERVAL = 30  # seconds between refresh attempts

    def __init__(self, initial_token: str):
        self._token = initial_token
        self._lock = threading.Lock()
        self._last_refresh = 0.0

    @property
    def token(self) -> str:
        return self._token

    def refresh(self) -> str:
        """Re-fetch the token from ``gh auth token``.

        Returns the (possibly new) token.  Skips the subprocess call if
        a refresh was attempted within the last ``_MIN_REFRESH_INTERVAL``
        seconds to avoid contention when GitHub returns persistent 401s
        for reasons other than token expiry.
        """
        import time

        with self._lock:
            now = time.monotonic()
            if now - self._last_refresh < self._MIN_REFRESH_INTERVAL:
                return self._token
            self._last_refresh = now

        # Run outside the lock — subprocess may block
        try:
            new_token = _get_github_token()
        except Exception:
            return self._token

        with self._lock:
            old = self._token
            self._token = new_token
            if new_token != old:
                logger.info("GitHub token refreshed")
        return new_token


class PinnedGitHubTokenRefresher:
    """A container's selected credential, never refreshed through the daemon's active account.

    Re-open a container to obtain a replacement credential after revocation/rotation.
    """

    def __init__(self, token: str):
        self.token = token

    def refresh(self) -> str:
        return self.token


class AuthProxyHandler(BaseHTTPRequestHandler):
    """HTTP request handler for the git auth proxy."""

    # Per-socket read timeout (seconds) — prevents slowloris attacks
    timeout = 60

    # Class-level references set by the server
    token_registry: AuthTokenRegistry
    rate_limiter: ProxyRateLimiter
    token_refresher: GitHubTokenRefresher

    # Thread-safe caches for pre-flight queries (shared across handler instances)
    _repo_node_id_cache: dict[tuple[str, str], str] = {}
    _repo_node_id_lock = threading.Lock()
    _repo_database_id_cache: dict[tuple[str, str], str] = {}

    # Pre-flight node-id resolution cache. Stores both positive and negative
    # results with TTLs to avoid re-querying GitHub for repeated probes.
    # Maps node_id -> (resolved_repo_or_None, expiry_unix_ts).
    _preflight_cache: dict[str, tuple[str | None, float]] = {}
    _preflight_cache_lock = threading.Lock()

    # In-flight singleflight tracking. Prevents the threaded HTTP server from
    # firing N concurrent host-side preflights for the same node id when N
    # handlers all miss the cache simultaneously.
    _preflight_inflight: dict[str, threading.Event] = {}
    _preflight_inflight_lock = threading.Lock()

    def log_message(self, format, *args):
        """Route HTTP server logs to our logger."""
        logger.info(format, *args)

    def _get_container_token(self) -> str | None:
        """Extract the container auth token.

        Checks X-Bubble-Token first (git traffic via url.insteadOf),
        then Authorization header (gh traffic via http_unix_socket).
        """
        token = self.headers.get("X-Bubble-Token")
        if token:
            return token
        # gh sends Authorization: token <bubble-proxy-token>
        auth = self.headers.get("Authorization") or ""
        if auth.startswith("token "):
            return auth[6:].strip()
        if auth.startswith("Bearer "):
            return auth[7:].strip()
        return None

    def _copy_response_headers(self, headers_iter, stripped=_STRIPPED_RESPONSE_HEADERS):
        """Forward upstream response headers, dropping anything in `stripped`."""
        for header, value in headers_iter:
            if header.lower() in stripped:
                continue
            self.send_header(header, value)

    def _authenticate(self) -> dict | None:
        """Authenticate the request via its bearer token.

        Returns the token info dict or None (sends error response). The
        token is the capability; possession grants the scoped access.
        """
        token = self._get_container_token()
        if not token:
            self._send_error(401, "Missing X-Bubble-Token header")
            return None

        info = self.token_registry.lookup(token)
        if not info:
            self._send_error(403, "Invalid auth proxy token")
            return None

        # Assign to this handler instance only. Mutating the class-level refresher would switch
        # concurrent containers to whichever account authenticated most recently.
        account = info.get("github_account")
        self._credential_scope = ""
        if account:
            credential = info.get("github_token")
            if not isinstance(credential, str) or not credential:
                self._send_error(403, "Selected GitHub account has no credential")
                return None
            self.token_refresher = PinnedGitHubTokenRefresher(credential)
            import hashlib

            self._credential_scope = hashlib.sha256(credential.encode()).hexdigest()
        elif hasattr(type(self), "token_refresher"):
            self.token_refresher = type(self).token_refresher
            if not self.token_refresher.token and not self.token_refresher.refresh():
                self._send_error(403, "No default GitHub credential; select a GitHub account")
                return None
        return info

    def _send_error(self, code: int, message: str):
        """Send a plain-text error response."""
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        body = (message + "\n").encode("utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _proxy_request(self, method: str):
        """Core proxy logic shared by all HTTP methods."""
        # Authenticate
        info = self._authenticate()
        if not info:
            return

        container = info["container"]
        owner = info["owner"]
        repo = info["repo"]
        rest_api = info.get("rest_api", False)
        graphql_read = info.get("graphql_read", "none")
        graphql_write = info.get("graphql_write", "none")
        push_repos = info.get("push_repos") or []

        # Rate limit
        if not self.rate_limiter.check(container):
            self._send_error(429, "Rate limited")
            logger.info("RATE_LIMITED container=%s", container)
            return

        # Parse path
        parsed = urlparse(self.path)
        path = parsed.path
        query = parsed.query

        # Read request body for methods that have one
        body = None
        if method in ("POST", "PUT", "PATCH"):
            body = self._read_body()
            if body is None:
                return  # Error already sent by _read_body()

        # Route: git smart HTTP (/git/...)
        if path.startswith("/git/"):
            self._handle_git_request(method, path, query, body, container, owner, repo, push_repos)
            return

        # Route: GraphQL (/graphql)
        if path == "/graphql" and method == "POST":
            self._handle_graphql_request(body, container, owner, repo, graphql_read, graphql_write)
            return

        # Route: REST API (/repos/{owner}/{repo}/...)
        if path.startswith("/repos/"):
            self._handle_api_request(method, path, query, body, container, owner, repo, rest_api)
            return

        # Route: REST API by repository id (/repositories/{id}/...): what GitHub's Link
        # headers hand a paginating client. Only the scoped repository's id is accepted;
        # the path is rewritten to the owner/name form and validated like any other.
        if _REPOSITORY_ID_PATH_RE.match(path):
            if not rest_api:
                # Refuse before the id lookup, which spends the host token on GitHub.
                self._send_error(403, "REST API access not enabled")
                logger.info(
                    "BLOCKED %s %s container=%s reason=rest_disabled", method, path, container
                )
                return
            repo_id, lookup_error = self._get_repo_database_id(owner, repo, container)
            if lookup_error:
                # No verdict on the requested id: answer with the retryable status (429/502),
                # never the 403 a foreign id gets.
                status, message = lookup_error
                self._send_error(status, message)
                logger.info(
                    "BLOCKED %s %s container=%s reason=repository_id_lookup status=%d",
                    method,
                    path,
                    container,
                    status,
                )
                return
            rewritten = rewrite_repository_id_path(path, repo_id, owner, repo)
            if rewritten is None:
                self._send_error(403, "Path not recognized")
                logger.info(
                    "BLOCKED %s %s container=%s reason=foreign_repository_id",
                    method,
                    path,
                    container,
                )
                return
            logger.info("REWRITE %s -> %s container=%s", path, rewritten, container)
            self._handle_api_request(
                method, rewritten, query, body, container, owner, repo, rest_api
            )
            return

        self._send_error(403, "Path not recognized")
        logger.info("BLOCKED %s %s container=%s reason=unknown_route", method, path, container)

    def _read_body(self) -> bytes | None:
        """Read request body (Content-Length or chunked). Returns None on error."""
        try:
            content_length = int(self.headers.get("Content-Length", 0))
        except (ValueError, TypeError):
            self._send_error(400, "Invalid Content-Length")
            return None
        if content_length > MAX_BODY_SIZE:
            self._send_error(413, "Request body too large")
            return None
        if content_length > 0:
            return self.rfile.read(content_length)
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            return self._read_chunked()
        return b""

    def _handle_git_request(
        self, method, path, query, body, container, owner, repo, push_repos=None
    ):
        """Handle git smart HTTP requests (always allowed for valid tokens).

        Git is allowed against the base repo and any fork in ``push_repos``.
        """
        error = validate_path(path, query, owner, repo, push_repos)
        if error:
            self._send_error(403, error)
            logger.info("BLOCKED %s %s container=%s reason=%s", method, path, container, error)
            return

        upstream_url = _build_github_url(path, query)
        self._forward_to_github(
            method, upstream_url, body, container, path, host=GITHUB_HOST, follow_redirects=False
        )

    def _handle_api_request(self, method, path, query, body, container, owner, repo, rest_api):
        """Handle REST API requests (requires rest_api=True)."""
        if not rest_api:
            self._send_error(403, "REST API access not enabled")
            logger.info("BLOCKED %s %s container=%s reason=rest_disabled", method, path, container)
            return

        error = validate_api_path(path, query, method, owner, repo)
        if error:
            self._send_error(403, error)
            logger.info("BLOCKED %s %s container=%s reason=%s", method, path, container, error)
            return

        upstream_url = _build_api_url(path, query)
        # Follow redirects for GET (e.g. CI log downloads return 302)
        self._forward_to_github(
            method,
            upstream_url,
            body,
            container,
            path,
            host=GITHUB_API_HOST,
            follow_redirects=(method in ("GET", "HEAD")),
        )

    def _handle_graphql_request(self, body, container, owner, repo, graphql_read, graphql_write):
        """Handle GraphQL requests with policy-based access control.

        graphql_read/graphql_write: "whitelisted", "unrestricted", or "none".
        """
        if graphql_read == "none" and graphql_write == "none":
            self._send_error(403, "GraphQL access not enabled")
            logger.info("BLOCKED POST /graphql container=%s reason=graphql_disabled", container)
            return

        if not body:
            self._send_error(400, "Missing request body for GraphQL")
            return

        # For unrestricted mode, use the simpler classify_graphql path
        if graphql_read == "unrestricted" and graphql_write == "unrestricted":
            op_type, error = classify_graphql(body)
            if error:
                self._send_error(400, f"GraphQL validation failed: {error}")
                logger.info("BLOCKED POST /graphql container=%s reason=%s", container, error)
                return
            # Both unrestricted: allow any query or mutation
            upstream_url = f"{GITHUB_API_URL}/graphql"
            self._forward_to_github(
                "POST", upstream_url, body, container, "/graphql", host=GITHUB_API_HOST
            )
            return

        if graphql_read == "unrestricted" and graphql_write == "none":
            # Legacy level 3 behavior: unrestricted reads, no writes
            op_type, error = classify_graphql(body)
            if error:
                self._send_error(400, f"GraphQL validation failed: {error}")
                logger.info("BLOCKED POST /graphql container=%s reason=%s", container, error)
                return
            if op_type == "mutation":
                self._send_error(403, "Mutations not allowed at this access level")
                logger.info(
                    "BLOCKED POST /graphql container=%s reason=mutation_rejected", container
                )
                return
            upstream_url = f"{GITHUB_API_URL}/graphql"
            self._forward_to_github(
                "POST", upstream_url, body, container, "/graphql", host=GITHUB_API_HOST
            )
            return

        # Whitelisted mode: full structural + semantic validation
        from .graphql_validator import (
            _count_operations,
            _tokenize,
            parse_graphql,
            validate_read,
            validate_structure,
            validate_write,
        )

        parsed, error = parse_graphql(body)
        if error:
            self._send_error(400, f"GraphQL validation failed: {error}")
            logger.info("BLOCKED POST /graphql container=%s reason=%s", container, error)
            return

        # Count operations for structural validation
        tokens = _tokenize(parsed.query_str)
        op_count = _count_operations(tokens)

        # Structural validation
        error = validate_structure(parsed, op_count=op_count)
        if error:
            self._send_error(403, f"GraphQL structural validation failed: {error}")
            logger.info("BLOCKED POST /graphql container=%s reason=structural_%s", container, error)
            return

        if parsed.op_type == "mutation":
            if graphql_write == "none":
                self._send_error(403, "Mutations not allowed")
                logger.info(
                    "BLOCKED POST /graphql container=%s reason=mutation_rejected", container
                )
                return

            if graphql_write == "whitelisted":
                error = validate_write(
                    parsed,
                    owner,
                    repo,
                    preflight_fn=lambda nid: self._preflight_check(nid, container),
                    repo_node_id_fn=lambda o, r: self._get_repo_node_id(o, r, container),
                )
                if error:
                    self._send_error(403, f"GraphQL mutation validation failed: {error}")
                    logger.info(
                        "BLOCKED POST /graphql container=%s mutation=%s reason=%s",
                        container,
                        parsed.top_level_fields[0].name if parsed.top_level_fields else "?",
                        error,
                    )
                    return
            # "unrestricted" write: structural validation already passed
        else:
            # Query
            if graphql_read == "none":
                self._send_error(403, "Queries not allowed")
                logger.info("BLOCKED POST /graphql container=%s reason=query_rejected", container)
                return

            if graphql_read == "whitelisted":
                error = validate_read(
                    parsed,
                    owner,
                    repo,
                    preflight_fn=lambda nid: self._preflight_check(nid, container),
                )
                if error:
                    self._send_error(403, f"GraphQL read validation failed: {error}")
                    logger.info("BLOCKED POST /graphql container=%s reason=%s", container, error)
                    return
            # "unrestricted" read: structural validation already passed

        upstream_url = f"{GITHUB_API_URL}/graphql"
        self._forward_to_github(
            "POST", upstream_url, body, container, "/graphql", host=GITHUB_API_HOST
        )

    def _github_graphql_query(self, query: str, variables: dict) -> dict:
        """Make a GraphQL query to GitHub API. Returns parsed JSON response.

        Used for pre-flight ownership checks and repo node ID resolution.
        """
        github_token = self.token_refresher.token
        body = json.dumps({"query": query, "variables": variables}).encode()

        req = Request(f"{GITHUB_API_URL}/graphql", data=body, method="POST")
        req.add_header("Authorization", f"token {github_token}")
        req.add_header("Content-Type", "application/json")
        req.add_header("Host", GITHUB_API_HOST)

        ctx = ssl.create_default_context()
        opener = build_opener(ProxyHandler({}), HTTPSHandler(context=ctx))
        resp = opener.open(req, timeout=30)
        return json.loads(resp.read())

    def _get_repo_node_id(self, owner: str, repo: str, container: str) -> str | None:
        """Get the GitHub node ID for a repository. Cached.

        Counts uncached upstream queries against the originating container's
        rate window so misbehaving containers can't burn the host's GitHub
        quota through preflight traffic.
        """
        key = (owner.lower(), repo.lower())
        if scope := getattr(self, "_credential_scope", ""):
            key = (scope, *key)
        with self._repo_node_id_lock:
            cached = self._repo_node_id_cache.get(key)
            if cached is not None:
                return cached

        if not self.rate_limiter.check(container):
            logger.info(
                "PREFLIGHT rate-limited container=%s repo_id_lookup=%s/%s",
                container,
                owner,
                repo,
            )
            return None

        from .graphql_validator import REPO_ID_QUERY

        try:
            data = self._github_graphql_query(REPO_ID_QUERY, {"owner": owner, "name": repo})
            node_id = data.get("data", {}).get("repository", {}).get("id")
            if node_id:
                with self._repo_node_id_lock:
                    self._repo_node_id_cache[key] = node_id
            return node_id
        except Exception:
            logger.info("PREFLIGHT repo_node_id failed for %s/%s", owner, repo)
            return None

    def _get_repo_database_id(
        self, owner: str, repo: str, container: str
    ) -> tuple[str | None, tuple[int, str] | None]:
        """The scoped repository's numeric REST id (the `/repositories/{id}/` form in GitHub's
        Link headers), as `(id, None)`. Cached for the daemon's lifetime; the one uncached lookup
        is charged to the originating container's rate window, like the node-id preflight.

        When no id was obtained, `(None, (status, message))` with a retryable status: 429 when
        the lookup would exceed the container's rate window, 502 when the GitHub query failed or
        returned no id. Neither outcome is cached."""
        key = (owner.lower(), repo.lower())
        if scope := getattr(self, "_credential_scope", ""):
            key = (scope, *key)
        with self._repo_node_id_lock:
            cached = self._repo_database_id_cache.get(key)
            if cached is not None:
                return cached, None
        if not self.rate_limiter.check(container):
            logger.info(
                "PREFLIGHT rate-limited container=%s repo_database_id_lookup=%s/%s",
                container,
                owner,
                repo,
            )
            return None, (429, "Rate limited")
        from .graphql_validator import REPO_DATABASE_ID_QUERY

        try:
            data = self._github_graphql_query(
                REPO_DATABASE_ID_QUERY, {"owner": owner, "name": repo}
            )
            database_id = (data.get("data", {}).get("repository") or {}).get("databaseId")
        except Exception:
            database_id = None
        if database_id is None:
            logger.info("PREFLIGHT repo_database_id failed for %s/%s", owner, repo)
            return None, (502, "Upstream error: repository id lookup failed")
        with self._repo_node_id_lock:
            self._repo_database_id_cache[key] = str(database_id)
        return str(database_id), None

    def _preflight_key(self, node_id: str):
        scope = getattr(self, "_credential_scope", "")
        return (scope, node_id) if scope else node_id

    def _preflight_cache_get(self, node_id: str) -> tuple[bool, str | None]:
        """Look up a preflight result in the cache. Returns (hit, value)."""
        node_id = self._preflight_key(node_id)
        now = time.time()
        with self._preflight_cache_lock:
            cached = self._preflight_cache.get(node_id)
            if cached is None:
                return False, None
            value, expiry = cached
            if expiry <= now:
                # Expired: drop and miss.
                self._preflight_cache.pop(node_id, None)
                return False, None
            return True, value

    def _preflight_cache_put(self, node_id: str, value: str | None) -> None:
        """Cache a preflight result with TTL based on positive/negative."""
        node_id = self._preflight_key(node_id)
        ttl = PREFLIGHT_POSITIVE_CACHE_TTL if value else PREFLIGHT_NEGATIVE_CACHE_TTL
        expiry = time.time() + ttl
        with self._preflight_cache_lock:
            # Bound the cache: drop the entry with the soonest expiry if full.
            if (
                len(self._preflight_cache) >= MAX_PREFLIGHT_CACHE_ENTRIES
                and node_id not in self._preflight_cache
            ):
                oldest = min(self._preflight_cache, key=lambda k: self._preflight_cache[k][1])
                self._preflight_cache.pop(oldest, None)
            self._preflight_cache[node_id] = (value, expiry)

    def _preflight_check(self, node_id: str, container: str) -> str | None:
        """Check which repo a node belongs to.

        Returns "owner/repo" string or None on failure / unverifiable.

        Counts uncached upstream queries against the originating container's
        rate window so misbehaving containers can't burn the host's GitHub
        quota through preflight traffic. Caches both positive results and
        definitive negative answers from GitHub with short TTLs so repeated
        probes for the same ID don't re-query at all. Transient failures
        (network errors, timeouts, GraphQL-level errors) are NOT cached, to
        avoid one upstream blip locking out a legitimate node ID for 60s.

        Concurrent misses for the same node id are serialized via a per-id
        singleflight so a flood of parallel handlers can't fan out into N
        host-side calls before the first one populates the cache.
        """
        hit, value = self._preflight_cache_get(node_id)
        if hit:
            return value

        # Singleflight: at most one upstream query per node id at a time.
        # If another handler is already querying, wait for its result then
        # re-check the cache. If the cache still misses (transient failure
        # — those aren't cached), fall through and try again ourselves,
        # subject to the rate limiter.
        inflight_key = self._preflight_key(node_id)
        while True:
            with self._preflight_inflight_lock:
                event = self._preflight_inflight.get(inflight_key)
                if event is None:
                    event = threading.Event()
                    self._preflight_inflight[inflight_key] = event
                    is_leader = True
                else:
                    is_leader = False
            if is_leader:
                break
            # Wait modestly longer than the upstream timeout (30s) so a
            # stuck leader can't pin us forever.
            event.wait(timeout=35)
            hit, value = self._preflight_cache_get(node_id)
            if hit:
                return value
            # Cache miss after the leader finished — leader saw a transient
            # failure and didn't cache. Loop to take the leader role.

        try:
            if not self.rate_limiter.check(container):
                logger.info(
                    "PREFLIGHT rate-limited container=%s node_id=%s",
                    container,
                    node_id,
                )
                # Don't cache: the rate-limit decision is per-container/
                # per-window, not a property of the node ID.
                return None

            from .graphql_validator import PREFLIGHT_QUERY, extract_repo_from_preflight

            try:
                data = self._github_graphql_query(PREFLIGHT_QUERY, {"id": node_id})
            except Exception:
                logger.info("PREFLIGHT check failed for node %s", node_id)
                # Transient (HTTP error / timeout / network): don't cache.
                return None

            # Treat GraphQL-level errors as transient too: a 200 with an
            # `errors` array can be a server hiccup ("Something went wrong",
            # secondary rate limit, etc.) and shouldn't poison the cache.
            if isinstance(data, dict) and data.get("errors"):
                logger.info("PREFLIGHT graphql errors for node %s", node_id)
                return None

            result = extract_repo_from_preflight(data)
            self._preflight_cache_put(node_id, result)
            return result
        finally:
            with self._preflight_inflight_lock:
                self._preflight_inflight.pop(inflight_key, None)
            event.set()

    def _forward_to_github(
        self,
        method,
        upstream_url,
        body,
        container,
        log_path,
        host,
        follow_redirects=False,
        _retried=False,
    ):
        """Forward a validated request to GitHub and return the response."""
        github_token = self.token_refresher.token
        b64_cred = base64.b64encode(f"x-access-token:{github_token}".encode()).decode()

        def _redact(msg: str) -> str:
            """Strip both raw token and base64 credential from a message."""
            msg = msg.replace(github_token, "[REDACTED]")
            msg = msg.replace(b64_cred, "[REDACTED]")
            return msg

        req = Request(upstream_url, data=body, method=method)

        # Copy relevant headers, strip auth/proxy headers
        for header, value in self.headers.items():
            lower = header.lower()
            if lower in ("host", "x-bubble-token", "authorization", "connection"):
                continue
            req.add_header(header, value)

        # Add real authorization.
        # Git smart HTTP on github.com requires Basic auth for OAuth tokens;
        # the API (api.github.com) accepts "token <token>" directly.
        if host == GITHUB_HOST:
            req.add_header("Authorization", f"Basic {b64_cred}")
        else:
            req.add_header("Authorization", f"token {github_token}")
        req.add_header("Host", host)

        # Forward to GitHub — pinned TLS, no proxy, no redirects
        ctx = ssl.create_default_context()
        opener = build_opener(
            ProxyHandler({}),
            HTTPSHandler(context=ctx),
            _NoRedirectHandler(),
        )
        try:
            resp = opener.open(req, timeout=300)
        except HTTPError as e:
            if 300 <= e.code < 400:
                # For API GET requests, follow redirects through the proxy
                # (e.g. CI log downloads return 302 to blob storage)
                location = e.headers.get("Location")
                if follow_redirects and location and method in ("GET", "HEAD"):
                    self._handle_redirect(location, container, log_path, method)
                    return
                # For git or non-followable redirects, return as-is
                self.send_response(e.code)
                self._copy_response_headers(e.headers.items())
                self.end_headers()
                body_data = e.read()
                if body_data:
                    self.wfile.write(body_data)
                logger.info(
                    "REDIRECT %s %s container=%s -> %d",
                    method,
                    log_path,
                    container,
                    e.code,
                )
                return
            # On 401 from GitHub, the OAuth token may have expired.
            # Refresh via `gh auth token` (which triggers OAuth refresh)
            # and retry the request once.
            if e.code == 401 and not _retried:
                e.read()  # drain response body before retry
                new_token = self.token_refresher.refresh()
                if new_token != github_token:
                    logger.info(
                        "RETRY %s %s container=%s after token refresh",
                        method,
                        log_path,
                        container,
                    )
                    self._forward_to_github(
                        method,
                        upstream_url,
                        body,
                        container,
                        log_path,
                        host,
                        follow_redirects,
                        _retried=True,
                    )
                    return
            # Pass through 4xx errors from GitHub (auth failures, not found, etc.)
            if 400 <= e.code < 500:
                self.send_response(e.code)
                self._copy_response_headers(
                    e.headers.items(), stripped=_STRIPPED_4XX_RESPONSE_HEADERS
                )
                self.end_headers()
                body_data = e.read()
                if body_data:
                    self.wfile.write(body_data)
                logger.info(
                    "UPSTREAM_ERROR %s %s container=%s -> %d",
                    method,
                    log_path,
                    container,
                    e.code,
                )
                return
            error_msg = _redact(str(e))
            self._send_error(502, f"Upstream error: {error_msg}")
            logger.info(
                "UPSTREAM_ERROR %s %s container=%s error=%s",
                method,
                log_path,
                container,
                error_msg,
            )
            return
        except Exception as e:
            error_msg = _redact(str(e))
            self._send_error(502, f"Upstream error: {error_msg}")
            logger.info(
                "UPSTREAM_ERROR %s %s container=%s error=%s",
                method,
                log_path,
                container,
                e,
            )
            return

        # Send response back to client
        self.send_response(resp.status)
        self._copy_response_headers(resp.getheaders())
        self.end_headers()

        # Stream response body
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            self.wfile.write(chunk)

        logger.info("PROXY %s %s container=%s -> %d", method, log_path, container, resp.status)

    def _handle_redirect(self, location, container, log_path, method="GET"):
        """Follow a redirect from a GitHub API response with hardened rules."""
        current_token = self.token_refresher.token
        b64_cred = base64.b64encode(f"x-access-token:{current_token}".encode()).decode()

        def _redact_redirect(msg: str) -> str:
            msg = msg.replace(current_token, "[REDACTED]")
            msg = msg.replace(b64_cred, "[REDACTED]")
            return msg

        try:
            status, headers, body = _follow_redirect(location, MAX_REDIRECT_HOPS, method=method)
        except (ValueError, HTTPError) as e:
            error_msg = _redact_redirect(str(e))
            self._send_error(502, f"Redirect error: {error_msg}")
            logger.info("REDIRECT_ERROR %s container=%s error=%s", log_path, container, error_msg)
            return
        except Exception as e:
            error_msg = _redact_redirect(str(e))
            self._send_error(502, f"Redirect error: {error_msg}")
            logger.info("REDIRECT_ERROR %s container=%s error=%s", log_path, container, error_msg)
            return

        self.send_response(status)
        # Defensive: today _follow_redirect only returns on 2xx (HTTPError is
        # raised above and converted to 502), but if that ever changes, keep
        # the same Location-strip rule that direct 4xx pass-through uses.
        stripped = (
            _STRIPPED_4XX_RESPONSE_HEADERS if 400 <= status < 500 else _STRIPPED_RESPONSE_HEADERS
        )
        self._copy_response_headers(headers, stripped=stripped)
        self.end_headers()
        if body:
            self.wfile.write(body)

        logger.info(
            "REDIRECT_FOLLOWED %s container=%s -> %d (%d bytes)",
            log_path,
            container,
            status,
            len(body),
        )

    def _read_chunked(self) -> bytes | None:
        """Read a chunked transfer-encoded body."""
        parts = []
        total = 0
        while True:
            line = self.rfile.readline(128)
            if not line:
                break
            try:
                size = int(line.strip().split(b";")[0], 16)
            except (ValueError, IndexError):
                self._send_error(400, "Invalid chunk size")
                return None
            if size == 0:
                self.rfile.readline()  # trailing CRLF
                break
            if total + size > MAX_BODY_SIZE:
                self._send_error(413, "Request body too large")
                return None
            parts.append(self.rfile.read(size))
            total += size
            self.rfile.readline()  # trailing CRLF
        return b"".join(parts)

    def do_GET(self):
        self._proxy_request("GET")

    def do_HEAD(self):
        self._proxy_request("HEAD")

    def do_POST(self):
        self._proxy_request("POST")

    def do_PUT(self):
        self._proxy_request("PUT")

    def do_PATCH(self):
        self._proxy_request("PATCH")

    def do_DELETE(self):
        self._proxy_request("DELETE")


class ThreadedHTTPServer(HTTPServer):
    """HTTPServer that handles each request in a bounded thread pool.

    Enforces MAX_CONCURRENT_HANDLERS to prevent thread exhaustion from
    concurrent or slow connections. Excess connections are rejected
    immediately.
    """

    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = MAX_CONCURRENT_HANDLERS

    def __init__(self, *args, **kwargs):
        self._handler_semaphore = threading.Semaphore(MAX_CONCURRENT_HANDLERS)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self._handler_semaphore.acquire(blocking=False):
            # All handler slots busy — reject immediately
            try:
                request.close()
            except Exception:
                pass
            return
        t = threading.Thread(target=self._handle_request_thread, args=(request, client_address))
        t.daemon = True
        t.start()

    def _handle_request_thread(self, request, client_address):
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)
            self._handler_semaphore.release()


class BridgeBoundHTTPServer(ThreadedHTTPServer):
    """ThreadedHTTPServer that restricts the listening socket to one
    network interface via ``SO_BINDTODEVICE``.

    The kernel rejects packets arriving on any other interface, even if
    they're addressed to the bind IP — so a misrouted packet from the
    LAN side, docker0, etc. cannot reach this listener. We also verify
    the option round-trips via ``getsockopt`` and fail closed if it
    didn't take effect (older kernels, namespaces, etc.).

    The kernel holds the binding by interface *index*, not by name. When
    incus rebuilds its bridge (a restart of ``incusd``, which an unattended
    security upgrade of a library it links can trigger), ``incusbr0`` comes
    back under a new index and this socket stays attached to the old one: it
    keeps listening, its pid stays alive, and no container can reach it. So
    the server checks, every ``DEVICE_CHECK_INTERVAL`` seconds, that the
    interface is still the one it bound, and exits when it is not; the
    service manager (``Restart=always``) starts a listener on the bridge as
    it is now.
    """

    DEVICE_CHECK_INTERVAL = 5.0

    def __init__(self, server_address, RequestHandlerClass, *, bind_device: str):
        self._bind_device = bind_device
        self._bound_ifindex: int | None = None
        self._next_device_check = 0.0
        super().__init__(server_address, RequestHandlerClass)

    def server_bind(self):
        if not hasattr(socket, "SO_BINDTODEVICE"):
            raise RuntimeError(
                "SO_BINDTODEVICE is unavailable on this platform; refusing to "
                "bind a bridge-restricted listener."
            )
        device_bytes = self._bind_device.encode("ascii") + b"\x00"
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, device_bytes)
        # Verify the option actually took effect — fail closed if not.
        bound = self.socket.getsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, 16)
        if not bound.startswith(self._bind_device.encode("ascii")):
            raise RuntimeError(
                f"SO_BINDTODEVICE did not bind to {self._bind_device!r}; "
                f"getsockopt returned {bound!r}. Refusing to start."
            )
        self._bound_ifindex = socket.if_nametoindex(self._bind_device)
        # Now do the actual bind.
        super().server_bind()

    def device_changed(self) -> str | None:
        """Why the bound interface no longer carries this listener, or None."""
        try:
            index = socket.if_nametoindex(self._bind_device)
        except OSError:
            return f"{self._bind_device} no longer exists"
        if self._bound_ifindex is not None and index != self._bound_ifindex:
            return (
                f"{self._bind_device} was recreated (interface index "
                f"{self._bound_ifindex} -> {index})"
            )
        return None

    def service_actions(self):
        """Called by ``serve_forever`` on every pass; checks the interface at most every
        ``DEVICE_CHECK_INTERVAL`` seconds and exits the daemon when it has changed."""
        super().service_actions()
        now = time.monotonic()
        if now < self._next_device_check:
            return
        self._next_device_check = now + self.DEVICE_CHECK_INTERVAL
        reason = self.device_changed()
        if reason:
            logger.warning(
                "%s; exiting so the service manager restarts the listener on the current interface",
                reason,
            )
            raise SystemExit(f"bubble: {reason}; exiting to rebind")


# ---------------------------------------------------------------------------
# Daemon
# ---------------------------------------------------------------------------


def _setup_logging():
    """Configure auth proxy logging to ~/.bubble/auth-proxy.log."""
    setup_file_logging(logger, AUTH_PROXY_LOG)


def _get_github_token() -> str:
    """Get the host's GitHub token for proxy use.

    Runs ``gh auth status`` first to trigger an OAuth token refresh if
    the stored access token has expired, then reads the (now-current)
    token via ``gh auth token``.
    """
    import shutil
    import subprocess

    gh_path = shutil.which("gh")
    if not gh_path:
        raise RuntimeError(
            "Cannot find 'gh' CLI on PATH. Install gh (https://cli.github.com) "
            "and ensure it is on your PATH.\n"
            f"Current PATH: {os.environ.get('PATH', '(not set)')}"
        )

    # Trigger OAuth refresh (gh auth token alone returns the stale token)
    try:
        subprocess.run(
            [gh_path, "auth", "status"],
            capture_output=True,
            timeout=15,
        )
    except subprocess.TimeoutExpired:
        pass  # Best-effort; get_host_gh_token may still succeed

    from .github_token import get_host_gh_token

    token = get_host_gh_token()
    if not token:
        # Try to get more diagnostic info
        try:
            result = subprocess.run(
                [gh_path, "auth", "token"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            detail_msg = f"gh auth token exited {result.returncode}"
            if result.stderr.strip():
                detail_msg += f": {result.stderr.strip()}"
        except Exception as e:
            detail_msg = f"gh auth token failed: {e}"
        raise RuntimeError(f"No GitHub token available. {detail_msg}\nRun 'gh auth login' first.")
    return token


def _resolve_tcp_bind() -> tuple[str, str | None]:
    """Pick the TCP bind address for this platform.

    Returns ``(bind_addr, bind_device)``. ``bind_device`` is the network
    interface name to restrict via SO_BINDTODEVICE, or None if no
    restriction applies (macOS).

    Raises if no usable bridge address can be found. We deliberately do
    NOT fall back to ``127.0.0.1``: containers can't reach the host's
    loopback, so a loopback bind would produce a listener that bubbles
    configure against but can never connect to. Failing here means the
    daemon doesn't start, no endpoint file is written, and local auth
    setup fails closed.
    """
    import platform

    if platform.system() == "Darwin":
        # On macOS, incus runs inside a Colima VM; bind to the VMNet
        # bridge IP so the VM can reach us. No SO_BINDTODEVICE — macOS
        # doesn't support it, and the VMNet IP is already only on the
        # bridge interface.
        from .runtime.colima import colima_bind_ip

        addr = colima_bind_ip()
        if addr.startswith("127."):
            raise RuntimeError(
                "Could not determine the Colima bridge IP (got loopback). "
                "Is the bubble-colima VM running? Refusing to bind a "
                "container-unreachable loopback address."
            )
        return addr, None

    # Linux: bind to the incus bridge gateway IP and restrict the
    # listener to incusbr0 so it's unreachable from any other interface.
    from .incus_bridge import BRIDGE_INTERFACE, bridge_gateway_ipv4

    return bridge_gateway_ipv4(), BRIDGE_INTERFACE


def _write_endpoint_file(tcp_host: str, tcp_port: int):
    """Persist the TCP listener endpoint for bubble's auth-setup code."""
    payload = {
        "tcp": {"host": tcp_host, "port": tcp_port},
        "version": 3,
        "bubble_version": __version__,
        "capabilities": ["allow-push", "github-account"],
        "pid": os.getpid(),
    }
    endpoint_tmp = AUTH_PROXY_ENDPOINT_FILE.with_name(
        f".{AUTH_PROXY_ENDPOINT_FILE.name}.{os.getpid()}.tmp"
    )
    endpoint_tmp.write_text(json.dumps(payload))
    os.chmod(str(endpoint_tmp), 0o600)
    os.replace(endpoint_tmp, AUTH_PROXY_ENDPOINT_FILE)
    # Backwards-compat: keep auth-proxy.port readable as an int.
    AUTH_PROXY_PORT_FILE.write_text(str(tcp_port))
    os.chmod(str(AUTH_PROXY_PORT_FILE), 0o600)


def run_daemon(port: int = 0):
    """Run the auth proxy daemon: a single TCP listener.

    Containers reach it directly over the incus bridge. git talks to it
    via ``url.insteadOf``; gh talks to it via a small unix→TCP forwarder
    that runs inside each container (see the gh tool wrapper) — so there
    is no host-side Unix socket and no incus ``proxy`` device anywhere.

    On Linux the listener is bound to the incus bridge gateway IP and
    restricted to ``incusbr0`` via ``SO_BINDTODEVICE`` (verified
    failure-closed via a ``getsockopt`` round-trip). On macOS it binds
    the Colima bridge IP.

    Args:
        port: Port to listen on. 0 means use config or default.
    """
    _setup_logging()
    AUTH_PROXY_DIR.mkdir(parents=True, exist_ok=True)

    if not port:
        from .config import load_config

        config = load_config()
        port = config.get("auth_proxy", {}).get("port", DEFAULT_PORT)

    # Get GitHub token (refreshed automatically on 401)
    try:
        github_token = _get_github_token()
    except RuntimeError:
        logger.info("No default GitHub credential; serving account-bound containers only")
        github_token = ""
    token_refresher = GitHubTokenRefresher(github_token)
    token_registry = AuthTokenRegistry()
    rate_limiter = ProxyRateLimiter()

    # Configure the handler class
    AuthProxyHandler.token_registry = token_registry
    AuthProxyHandler.rate_limiter = rate_limiter
    AuthProxyHandler.token_refresher = token_refresher

    bind_addr, bind_device = _resolve_tcp_bind()
    if bind_device:
        tcp_server = BridgeBoundHTTPServer(
            (bind_addr, port), AuthProxyHandler, bind_device=bind_device
        )
    else:
        tcp_server = ThreadedHTTPServer((bind_addr, port), AuthProxyHandler)

    _write_endpoint_file(bind_addr, port)
    threading.Thread(
        target=_prune_stale_account_tokens, name="account-token-cleanup", daemon=True
    ).start()

    logger.info(
        "Auth proxy daemon started: tcp=%s:%d (device=%s)",
        bind_addr,
        port,
        bind_device or "(unrestricted)",
    )
    print(f"Auth proxy listening on {bind_addr}:{port}")

    try:
        tcp_server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Auth proxy daemon stopped")
    finally:
        tcp_server.shutdown()

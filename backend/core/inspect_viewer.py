"""Thin adapter layer for Inspect AI viewer integration.

This is the ONLY file that imports from inspect_ai._view internals.
When upgrading Inspect AI, check this file first for compatibility.
"""

import posixpath
import re
import urllib.parse
from typing import Any

from fastapi import FastAPI, Request
from starlette.staticfiles import StaticFiles

from inspect_ai._util.file import filesystem
from inspect_ai._view.fastapi_server import (
    AccessPolicy,
    FileMappingPolicy,
    _InspectStaticFiles,
    view_server_app,
)
from inspect_ai._view._dist import resolve_dist_directory


# A leading RFC 3986 scheme followed by "://", e.g. "s3://", "file://".
_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://")
# Schemes that address the local filesystem; a plain path has scheme "".
_LOCAL_SCHEMES = frozenset({"", "file"})


def _split_path(path: str) -> tuple[str, str] | None:
    """Split a log path into (scheme, normalized key), or None to refuse it.

    The key has the scheme stripped and `.`/`..` collapsed by posixpath.normpath
    ("file:///data/users/u/x" -> ("file", "/data/users/u/x"); "s3://b/users/u/x"
    -> ("s3", "b/users/u/x")).

    Paths are opened with fsspec, which reads more than the text of the first
    segment, so anything whose real target can differ from its text is refused
    outright (also after one more URL-decode, in case of double encoding):

    - `::` is fsspec's URL-chaining separator (`a://x::b://y`). The filesystem
      that is actually read is decided by the later segments, so a check on the
      first segment says nothing about the file being opened.
    - `://` anywhere but a single leading scheme, which fsspec would parse
      differently from this function.
    - `..` segments. They are collapsed for comparison here, but object stores
      such as S3 open keys literally, so the key read could differ from the key
      checked.
    """
    if not path:
        return None
    for candidate in (path, urllib.parse.unquote(path)):
        if "::" in candidate:
            return None
        if ".." in re.split(r"[/\\]", candidate):
            return None
        if candidate.count("://") > 1:
            return None
    match = _SCHEME_RE.match(path)
    if match:
        scheme, rest = match.group(1).lower(), path[match.end():]
    elif "://" in path:
        return None
    else:
        scheme, rest = "", path
    if not rest:
        return None
    return scheme, posixpath.normpath(rest)


def _same_store(path_scheme: str, scope_scheme: str) -> bool:
    """True iff a path with `path_scheme` addresses the store `scope_scheme` names.

    A local scope accepts plain paths and `file://`; any other scope accepts only
    its own scheme. This keeps wrapper filesystems (`simplecache://`,
    `reference://`, ...) and other stores (`http://`, `memory://`, ...) out even
    when their path text happens to match the scope.
    """
    if scope_scheme in _LOCAL_SCHEMES:
        return path_scheme in _LOCAL_SCHEMES
    return path_scheme == scope_scheme


def _normalize_key(path: str) -> str:
    """Reduce any log path to a comparable, traversal-collapsed key.

    Returns "" for a path that _split_path refuses, so every comparison built
    on it fails closed.
    """
    split = _split_path(path)
    return split[1] if split else ""


def _is_within_dir(path: str, scope_dir: str) -> bool:
    """True iff `path` is `scope_dir` itself or strictly under it.

    The boundary primitive: both sides are normalized (scheme stripped, `.`
    collapsed), the path must address the same store as the scope, and the match
    is on a path-SEPARATOR boundary, so neither a bare substring (`/users/x/`
    appearing mid-path) nor a sibling prefix (`{scope}-evil`) can pass. Refused
    paths (see _split_path) and empty inputs are denied.
    """
    split_path = _split_path(path)
    split_scope = _split_path(scope_dir)
    if not split_path or not split_scope:
        return False
    if not _same_store(split_path[0], split_scope[0]):
        return False
    norm = split_path[1]
    scope = split_scope[1].rstrip("/")
    if not norm or not scope:
        return False
    return norm == scope or (norm + "/").startswith(scope + "/")


def _is_within_user_scope(path: str, user_id: str, log_root: str) -> bool:
    """True iff `path` is inside the caller's per-user subtree under log_root.

    The single chokepoint for the Inspect viewer, where `log_root` is the
    shared base (e.g. `/data/users`) and each tenant owns `{log_root}/{user_id}`.
    The root's scheme is kept so the store check in _is_within_dir applies.
    Missing/empty user_id is always denied.
    """
    if not user_id:
        return False
    split_root = _split_path(log_root)
    if not split_root:
        return False
    scheme, root = split_root
    scope = f"{root.rstrip('/')}/{user_id}"
    if scheme:
        scope = f"{scheme}://{scope}"
    return _is_within_dir(path, scope)


def _owner_of(path: str, log_root: str) -> str | None:
    """Extract the owning user id from a `{log_root}/{owner}/...` path.

    Returns None for the bare root, a path outside the root, a path on a
    different store than the root, or a path _split_path refuses. Used to decide
    WHOSE subtree a shared read is targeting before consulting grants, so it
    applies the same checks as the boundary primitive.
    """
    split_path = _split_path(path)
    split_root = _split_path(log_root)
    if not split_path or not split_root:
        return None
    if not _same_store(split_path[0], split_root[0]):
        return None
    norm = split_path[1]
    root = split_root[1].rstrip("/")
    if not norm or not root:
        return None
    if norm == root:
        return None
    if not (norm + "/").startswith(root + "/"):
        return None
    rest = norm[len(root):].lstrip("/")
    if not rest:
        return None
    return rest.split("/")[0]


async def _run_id_of(file: str) -> str | None:
    """Best-effort read of an eval log's run_id (== its sharing group_id).

    Lets the viewer honor PER-GROUP grants on raw `.eval` paths. On any failure
    we return None, which means only share-all/team/org grants will match — a
    safe UNDER-grant, never an over-grant.
    """
    try:
        from inspect_ai.log import read_eval_log_async
        log = await read_eval_log_async(file, header_only=True)
        return log.eval.run_id
    except Exception:
        return None


async def _has_grant(caller_id: str, owner_id: str, group_id: str | None) -> bool:
    """Consult the sharing resolver for a cross-user read. Lazy imports avoid a
    circular dependency with backend.api.main (which imports this module) and
    keep the eval_mcp package free of any DB dependency. Fails closed."""
    if not caller_id or not owner_id:
        return False
    try:
        from backend.api.main import db
        if db is None:
            return False
        from backend.core import sharing
        return await sharing.can_read(db, caller_id, owner_id, group_id)
    except Exception:
        return False


class UserAccessPolicy:
    """Multi-tenant access policy.

    Reads (can_read/can_list) are scoped to the caller's own subtree OR any
    owner the caller has a sharing grant from. Mutations (can_delete/can_write)
    remain STRICTLY self-only — sharing is read-only, so a grantee can never
    delete or edit the owner's logs via /api/log-delete or /api/log-edit.
    """

    def __init__(self, log_root: str):
        # The root as configured, scheme kept, for the boundary checks: they
        # need it to reject paths that address a different store.
        self._log_root_uri = log_root
        # Normalized (scheme stripped, collapsed) so the bare equality check in
        # can_list compares like-for-like with normalized request dirs.
        self._log_root = _normalize_key(log_root).rstrip("/")

    async def can_read(self, request: Request, file: str) -> bool:
        user_id = _get_user_id(request)
        # Own subtree → allow (fast path, unchanged from the pre-sharing code).
        if _is_within_user_scope(file, user_id, self._log_root_uri):
            return True
        # Otherwise it must be inside some owner's subtree AND the caller must
        # hold a grant on it. Resolve the run_id so per-group grants apply;
        # share-all/team/org grants apply even when the run_id can't be read.
        owner = _owner_of(file, self._log_root_uri)
        if not owner:
            return False
        run_id = await _run_id_of(file)
        return await _has_grant(user_id, owner, run_id)

    async def can_delete(self, request: Request, file: str) -> bool:
        # Self-only — NOT delegated to can_read. Sharing is read-only.
        return _is_within_user_scope(file, _get_user_id(request), self._log_root_uri)

    async def can_write(self, request: Request, file: str) -> bool:
        # Self-only — NOT delegated to can_read. Sharing is read-only.
        return _is_within_user_scope(file, _get_user_id(request), self._log_root_uri)

    async def can_list(self, request: Request, dir: str) -> bool:
        user_id = _get_user_id(request)
        if not user_id:
            return False
        # Own subtree, OR the shared root itself (the default listing target,
        # which map() rewrites down to THIS user's logs dir so it can't
        # enumerate another tenant).
        if _is_within_user_scope(dir, user_id, self._log_root_uri):
            return True
        if (_is_within_dir(dir, self._log_root_uri)
                and _normalize_key(dir) == self._log_root):
            return True
        # A granted owner's subtree may be listed. Directory listing has no
        # run_id, so only owner-level grants (share-all / team / org) authorize
        # it — a per-group-only grant won't open the whole dir.
        owner = _owner_of(dir, self._log_root_uri)
        if not owner:
            return False
        return await _has_grant(user_id, owner, None)


class UserFileMappingPolicy:
    """Maps file paths to per-user directories within the log root."""

    def __init__(self, log_root: str):
        # Scheme kept for the boundary checks (see UserAccessPolicy).
        self._log_root_uri = log_root
        self._log_root = _normalize_key(log_root).rstrip("/")

    async def map(self, request: Request, file: str) -> str:
        user_id = _get_user_id(request)
        if not user_id:
            return file
        user_logs = f"{self._log_root}/{user_id}/logs"
        # Already inside this user's subtree → pass through unchanged.
        if _is_within_user_scope(file, user_id, self._log_root_uri):
            return file
        # A path inside a granted owner's subtree must PASS THROUGH unchanged —
        # otherwise can_read would authorize the shared read but map would
        # silently rewrite it to the caller's own (empty) dir, breaking it.
        # This is gated by the same grant check, so an ungranted foreign path
        # still falls through to the rewrite below.
        owner = _owner_of(file, self._log_root_uri)
        if owner and owner != user_id:
            run_id = await _run_id_of(file)
            if await _has_grant(user_id, owner, run_id):
                return file
        # The shared root (the default listing target) or any other absolute
        # path under the root that is NOT this user's and NOT granted → force
        # into the user's own logs dir. A caller-supplied path can never escape
        # the per-user prefix this way.
        if _is_within_dir(file, self._log_root_uri):
            return user_logs
        # A relative filename → resolve under the user's logs dir.
        return f"{user_logs}/{file}"

    async def unmap(self, request: Request, file: str) -> str:
        user_id = _get_user_id(request)
        if not user_id:
            return file
        prefix = f"{self._log_root}/{user_id}/logs/"
        if file.startswith(prefix):
            return file[len(prefix):]
        return file


def _get_user_id(request: Request) -> str | None:
    """Extract user ID from request headers."""
    return request.headers.get("X-Forwarded-User") or request.headers.get("x-user-id")


def create_viewer_app(
    log_dir: str,
    fs_options: dict[str, Any] | None = None,
    multi_tenant: bool = False,
) -> FastAPI:
    """Create an Inspect viewer FastAPI app.

    Args:
        log_dir: Root directory for eval logs (local path or s3:// URL).
        fs_options: Options for filesystem access (e.g., S3 credentials).
        multi_tenant: If True, enable per-user access policies.
    """
    # Resolve log_dir to full path (same as view_server() does)
    fs = filesystem(log_dir)
    if not fs.exists(log_dir):
        fs.mkdir(log_dir, True)
    resolved_dir = fs.info(log_dir).name

    # Scope policies against the RESOLVED root so boundary checks compare
    # like-for-like with the absolute paths the viewer hands them.
    access_policy = UserAccessPolicy(resolved_dir) if multi_tenant else None
    mapping_policy = UserFileMappingPolicy(resolved_dir) if multi_tenant else None

    api = view_server_app(
        default_dir=resolved_dir,
        access_policy=access_policy,
        mapping_policy=mapping_policy,
        fs_options=fs_options or {},
    )

    dist_dir = resolve_dist_directory()

    @api.get("/dist")
    async def api_dist() -> dict[str, str]:
        return {"path": dist_dir.as_posix()}

    return api


def create_full_viewer(
    log_dir: str,
    fs_options: dict[str, Any] | None = None,
    multi_tenant: bool = False,
) -> FastAPI:
    """Create a complete Inspect viewer app with API + SPA.

    Mirrors Inspect's own view_server() assembly: API at /api, SPA at /.
    """
    api = create_viewer_app(log_dir, fs_options, multi_tenant)
    dist_dir = resolve_dist_directory()

    app = FastAPI()
    app.mount("/api", api)
    app.mount(
        "/",
        _InspectStaticFiles(directory=dist_dir.as_posix(), html=True),
        name="static",
    )
    return app


def get_viewer_dist_directory() -> str:
    """Get the path to Inspect's React SPA dist directory."""
    return resolve_dist_directory().as_posix()

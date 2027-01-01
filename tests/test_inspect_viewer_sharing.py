"""Unit tests for grant-aware Inspect viewer policies (the PR #106 surface).

Stack-free: a fake Request carries X-Forwarded-User, and _has_grant is
monkeypatched so we test the policy LOGIC (own-scope, grant-scope, read-only,
map pass-through) without a DB. The boundary primitives (_normalize_key /
_is_within_dir) run for real, so traversal/sibling-prefix defenses are exercised.
"""
from __future__ import annotations

import pytest

import backend.core.inspect_viewer as iv

ROOT = "/data/users"


class FakeRequest:
    def __init__(self, user):
        self.headers = {"X-Forwarded-User": user} if user else {}


def _patch_grants(monkeypatch, allowed):
    """allowed: set of (caller, owner, group_id) tuples that should pass."""
    async def fake_has_grant(caller, owner, group_id):
        return (caller, owner, group_id) in allowed or (caller, owner, None) in allowed
    monkeypatch.setattr(iv, "_has_grant", fake_has_grant)
    # run_id resolution is I/O; pin it deterministically.
    async def fake_run_id(file):
        return "g1" if "g1" in file else None
    monkeypatch.setattr(iv, "_run_id_of", fake_run_id)


# --------------------------------------------------------------------------
# can_read
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_can_read_own_subtree(monkeypatch):
    _patch_grants(monkeypatch, set())
    pol = iv.UserAccessPolicy(ROOT)
    assert await pol.can_read(FakeRequest("alice"), f"{ROOT}/alice/logs/g1.eval") is True


@pytest.mark.asyncio
async def test_can_read_foreign_denied_without_grant(monkeypatch):
    _patch_grants(monkeypatch, set())
    pol = iv.UserAccessPolicy(ROOT)
    assert await pol.can_read(FakeRequest("bob"), f"{ROOT}/alice/logs/g1.eval") is False


@pytest.mark.asyncio
async def test_can_read_foreign_allowed_with_grant(monkeypatch):
    _patch_grants(monkeypatch, {("bob", "alice", "g1")})
    pol = iv.UserAccessPolicy(ROOT)
    assert await pol.can_read(FakeRequest("bob"), f"{ROOT}/alice/logs/g1.eval") is True


@pytest.mark.asyncio
async def test_can_read_traversal_resolves_to_real_owner(monkeypatch):
    # A path that traverses into alice must be grant-checked against ALICE,
    # not whatever prefix it started with. With no grant on alice → denied.
    _patch_grants(monkeypatch, set())
    pol = iv.UserAccessPolicy(ROOT)
    sneaky = f"{ROOT}/bob/logs/../../alice/logs/g1.eval"
    assert await pol.can_read(FakeRequest("bob"), sneaky) is False


# --------------------------------------------------------------------------
# Read-only: delete/write stay self-only even WITH a read grant
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_can_delete_self_only_despite_grant(monkeypatch):
    _patch_grants(monkeypatch, {("bob", "alice", "g1")})  # bob may READ alice
    pol = iv.UserAccessPolicy(ROOT)
    f = f"{ROOT}/alice/logs/g1.eval"
    assert await pol.can_read(FakeRequest("bob"), f) is True       # read: yes
    assert await pol.can_delete(FakeRequest("bob"), f) is False    # delete: no
    assert await pol.can_write(FakeRequest("bob"), f) is False     # write: no


# --------------------------------------------------------------------------
# can_list
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_can_list_root_allowed(monkeypatch):
    _patch_grants(monkeypatch, set())
    pol = iv.UserAccessPolicy(ROOT)
    assert await pol.can_list(FakeRequest("alice"), ROOT) is True


@pytest.mark.asyncio
async def test_can_list_foreign_needs_owner_level_grant(monkeypatch):
    # A per-group grant does NOT open the whole dir (listing has no run_id);
    # only a share-all/team/org (group_id=None) grant authorizes a dir listing.
    _patch_grants(monkeypatch, {("bob", "alice", "g1")})  # group-specific only
    pol = iv.UserAccessPolicy(ROOT)
    assert await pol.can_list(FakeRequest("bob"), f"{ROOT}/alice/logs") is False

    _patch_grants(monkeypatch, {("bob", "alice", None)})  # share-all
    assert await pol.can_list(FakeRequest("bob"), f"{ROOT}/alice/logs") is True


# --------------------------------------------------------------------------
# Mapping policy: granted paths pass through; ungranted get rewritten
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_map_passes_through_granted_path(monkeypatch):
    _patch_grants(monkeypatch, {("bob", "alice", "g1")})
    pol = iv.UserFileMappingPolicy(ROOT)
    f = f"{ROOT}/alice/logs/g1.eval"
    # Must NOT be rewritten to bob's dir — else the authorized read breaks.
    assert await pol.map(FakeRequest("bob"), f) == f


@pytest.mark.asyncio
async def test_map_rewrites_ungranted_foreign_path(monkeypatch):
    _patch_grants(monkeypatch, set())
    pol = iv.UserFileMappingPolicy(ROOT)
    f = f"{ROOT}/alice/logs/g1.eval"
    # No grant → rewritten into bob's own logs dir (can't read alice's).
    assert await pol.map(FakeRequest("bob"), f) == f"{ROOT}/bob/logs"


@pytest.mark.asyncio
async def test_map_own_path_unchanged(monkeypatch):
    _patch_grants(monkeypatch, set())
    pol = iv.UserFileMappingPolicy(ROOT)
    f = f"{ROOT}/bob/logs/g1.eval"
    assert await pol.map(FakeRequest("bob"), f) == f


# --------------------------------------------------------------------------
# Paths whose opened target can differ from their text (fsspec chaining,
# wrapper/foreign schemes, literal `..` keys) are refused before any check.
# --------------------------------------------------------------------------

S3_ROOT = "s3://bucket/users"

# Refused by the path text itself (_split_path returns None).
REFUSED_PATHS = [
    # fsspec URL chaining: the later segment decides what is opened.
    f"{ROOT}/bob/logs/x::file:///etc/hostname",
    f"simplecache://{ROOT}/bob/logs/x::file:///etc/hostname",
    f"file://{ROOT}/bob/logs/x::memory://y",
    # Same, still URL-encoded once (the viewer already decoded one layer).
    f"{ROOT}/bob/logs/x%3A%3Afile:///etc/hostname",
    f"{ROOT}/bob/logs/x%3a%3afile:///etc/hostname",
    # `..` segments, even ones that collapse back inside the scope.
    f"{ROOT}/bob/logs/../logs/x.eval",
    f"{ROOT}/bob/logs/%2E%2E/logs/x.eval",
    # A second `://` that fsspec would parse differently.
    f"{ROOT}/bob/logs/x://y",
]

# Well-formed, but on a wrapper or foreign filesystem: refused by the store
# check, even with no `::`.
FOREIGN_STORE_PATHS = [
    f"simplecache://{ROOT}/bob/logs/x.eval",
    f"memory://{ROOT}/bob/logs/x.eval",
    f"reference://{ROOT}/bob/logs/x.eval",
]

REFUSED_UNDER_OWN_DIR = REFUSED_PATHS + FOREIGN_STORE_PATHS


@pytest.mark.parametrize("path", REFUSED_UNDER_OWN_DIR)
def test_boundary_refuses_unsafe_paths(path):
    assert iv._is_within_dir(path, f"{ROOT}/bob") is False
    assert iv._is_within_user_scope(path, "bob", ROOT) is False
    assert iv._owner_of(path, ROOT) is None


@pytest.mark.parametrize("path", REFUSED_PATHS)
def test_normalize_key_refuses_unsafe_paths(path):
    assert iv._normalize_key(path) == ""


@pytest.mark.parametrize("path", [
    f"{ROOT}/bob/logs/x.eval",
    f"file://{ROOT}/bob/logs/x.eval",
])
def test_boundary_accepts_local_paths_for_local_root(path):
    for root in (ROOT, f"file://{ROOT}"):
        assert iv._is_within_user_scope(path, "bob", root) is True
        assert iv._owner_of(path, root) == "bob"


def test_boundary_s3_root_accepts_only_s3():
    assert iv._is_within_user_scope(f"{S3_ROOT}/bob/logs/x.eval", "bob", S3_ROOT) is True
    assert iv._owner_of(f"{S3_ROOT}/alice/logs/x.eval", S3_ROOT) == "alice"
    # Same path text on another store normalizes to the same key: refused.
    for other in ("http", "https", "gs", "memory", "simplecache", "file"):
        p = f"{other}://bucket/users/bob/logs/x.eval"
        assert iv._is_within_user_scope(p, "bob", S3_ROOT) is False, other
        assert iv._owner_of(p, S3_ROOT) is None, other
    assert iv._is_within_user_scope("bucket/users/bob/logs/x.eval", "bob", S3_ROOT) is False


def test_boundary_refuses_unsafe_user_id():
    for user in ("..", "../alice", "bob::x"):
        assert iv._is_within_user_scope(f"{ROOT}/alice/logs/x.eval", user, ROOT) is False


@pytest.mark.asyncio
async def test_policy_denies_chained_path_from_own_dir(monkeypatch):
    _patch_grants(monkeypatch, set())
    pol = iv.UserAccessPolicy(ROOT)
    p = f"simplecache://{ROOT}/bob/logs/x::file:///etc/hostname"
    req = FakeRequest("bob")
    assert await pol.can_read(req, p) is False
    assert await pol.can_delete(req, p) is False
    assert await pol.can_write(req, p) is False
    assert await pol.can_list(req, p) is False


@pytest.mark.asyncio
async def test_policy_denies_chained_path_from_granted_owner(monkeypatch):
    # A read grant from alice must not become a read of anything else, and the
    # path must not be opened (run_id lookup) before it is refused.
    _patch_grants(monkeypatch, {("bob", "alice", None)})
    opened = []
    async def recording_run_id(file):
        opened.append(file)
        return None
    monkeypatch.setattr(iv, "_run_id_of", recording_run_id)
    pol = iv.UserAccessPolicy(ROOT)
    p = f"{ROOT}/alice/logs/g1.eval::file:///etc/hostname"
    assert await pol.can_read(FakeRequest("bob"), p) is False
    assert await pol.can_list(FakeRequest("bob"), p) is False
    assert opened == []
    # The plain shared read still works.
    assert await pol.can_read(FakeRequest("bob"), f"{ROOT}/alice/logs/g1.eval") is True


@pytest.mark.asyncio
async def test_policy_s3_root_own_list_and_map(monkeypatch):
    _patch_grants(monkeypatch, set())
    pol = iv.UserAccessPolicy(S3_ROOT)
    mp = iv.UserFileMappingPolicy(S3_ROOT)
    req = FakeRequest("bob")
    assert await pol.can_read(req, f"{S3_ROOT}/bob/logs/x.eval") is True
    assert await pol.can_list(req, S3_ROOT) is True
    assert await pol.can_list(req, "http://bucket/users") is False
    assert await mp.map(req, S3_ROOT) == "bucket/users/bob/logs"


@pytest.mark.parametrize("path", REFUSED_UNDER_OWN_DIR)
def test_assert_path_within_owner_refuses_unsafe(path):
    from backend.core.sharing import assert_path_within_owner
    assert assert_path_within_owner(
        path, "bob", root_fn=lambda owner: f"{ROOT}/{owner}") is False

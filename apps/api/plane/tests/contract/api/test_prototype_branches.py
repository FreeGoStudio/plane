# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from plane.singularity.prototype_branches import branch_key, branch_ref
from plane.singularity.repository_provider import RepositoryProvider
from plane.singularity.repository_transport import RepositoryError


@pytest.mark.parametrize(
    "name", ["main", "SING-001", "feature/SING-001", "feature-SING-001", "设计/首页", "a%2Fb", "a_b"]
)
def test_branch_key_round_trip_and_single_path_segment(name):
    key = branch_key("refs/heads/" + name)
    assert branch_ref(key) == "refs/heads/" + name
    assert "/" not in key and "\\" not in key and "%" not in key
    if name in ("main", "SING-001"):
        assert key == name


def test_similar_names_and_encoding_prefix_do_not_collide():
    names = ["feature/a", "feature-a", "feature_a", "feature%2Fa", "Feature/a", "设计", "main"]
    keys = [branch_key("refs/heads/" + name) for name in names]
    assert len(set(keys)) == len(keys)


@pytest.mark.parametrize(
    "ref",
    [
        "main",
        "refs/tags/main",
        "refs/heads/../main",
        "refs/heads/a//b",
        "refs/heads/a.lock",
        "refs/heads/.x",
        "refs/heads/a\\b",
        "refs/heads/a b",
        "refs/heads/a@{1}",
        "refs/heads/a~b",
        "refs/heads/a\n",
        "refs/heads/a.",
    ],
)
def test_reject_non_branch_and_invalid_git_refs(ref):
    with pytest.raises(RepositoryError):
        branch_key(ref)


@pytest.mark.parametrize("key", ["../main", "a/b", "b~", "b~!!!", "b~bWFpbg", "b~ZmVhdHVyZS9h=", "%2e%2e", ""])
def test_reject_invalid_and_noncanonical_keys(key):
    with pytest.raises(RepositoryError):
        branch_ref(key)


def provider():
    adapter = RepositoryProvider(SimpleNamespace(provider="gitlab"), "read-only")
    adapter.http = Mock()
    repo = SimpleNamespace(external_id="23")
    return adapter, repo


def test_exact_branch_query_uses_branch_endpoint_and_encodes_slashes():
    adapter, repo = provider()
    adapter.http.get.return_value = {"name": "feature/a", "commit": {"id": "a" * 40}}
    result = adapter.branch(repo, "refs/heads/feature/a")
    adapter.http.get.assert_called_once_with("/projects/23/repository/branches/feature%2Fa")
    assert result == {
        "name": "feature/a",
        "ref": "refs/heads/feature/a",
        "branch_key": branch_key("refs/heads/feature/a"),
        "commit_sha": "a" * 40,
    }


def test_list_includes_arbitrary_names_without_work_item_filter():
    adapter, repo = provider()
    adapter.http.get.return_value = [
        {"name": name, "commit": {"id": "b" * 40}} for name in ["main", "random/topic", "设计"]
    ]
    result = adapter.branches(repo, page=2)
    adapter.http.get.assert_called_once_with("/projects/23/repository/branches", {"page": 2, "per_page": 100})
    assert [row["name"] for row in result["entries"]] == ["main", "random/topic", "设计"]
    assert result["next_page"] is None


def test_full_page_exposes_next_page_without_claiming_complete_listing():
    adapter, repo = provider()
    adapter.http.get.return_value = [{"name": f"branch-{n}", "commit": {"id": "b" * 40}} for n in range(100)]
    assert adapter.branches(repo, page=1)["next_page"] == 2


@pytest.mark.parametrize(
    "value",
    [
        None,
        {},
        {"name": "other", "commit": {"id": "a" * 40}},
        {"name": "main", "commit": {"id": "short"}},
        {"name": "../main", "commit": {"id": "a" * 40}},
        {"name": "main", "commit": None},
    ],
)
def test_invalid_or_wrong_remote_branch_is_rejected(value):
    adapter, repo = provider()
    adapter.http.get.return_value = value
    with pytest.raises(RepositoryError):
        adapter.branch(repo, "refs/heads/main")


@pytest.mark.parametrize("page", [0, -1, True, "1", 10001])
def test_invalid_page_does_not_call_remote(page):
    adapter, repo = provider()
    with pytest.raises(RepositoryError):
        adapter.branches(repo, page=page)
    adapter.http.get.assert_not_called()


@pytest.mark.parametrize("value", [None, {}, [None], [{"name": "main", "commit": {"id": "short"}}]])
def test_invalid_branch_list_fails_closed(value):
    adapter, repo = provider()
    adapter.http.get.return_value = value
    with pytest.raises(RepositoryError, match="invalid_upstream_response"):
        adapter.branches(repo)


def test_duplicate_branches_in_remote_page_fail_closed():
    adapter, repo = provider()
    adapter.http.get.return_value = [{"name": "main", "commit": {"id": "a" * 40}}] * 2
    with pytest.raises(RepositoryError, match="invalid_upstream_response"):
        adapter.branches(repo)


def test_missing_branch_never_falls_back_to_tag_or_default_branch():
    adapter, repo = provider()
    adapter.http.get.side_effect = RepositoryError("upstream_not_found", 404)
    with pytest.raises(RepositoryError, match="upstream_not_found"):
        adapter.branch(repo, "refs/heads/main")
    assert adapter.http.get.call_count == 1

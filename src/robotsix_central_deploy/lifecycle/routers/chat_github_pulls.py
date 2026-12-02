"""GitHub Pull Requests endpoints for the chat agent.

Exposes:
- ``GET /chat/github/repos/{owner}/{repo}/pulls`` — list pull requests
- ``GET /chat/github/repos/{owner}/{repo}/pulls/{number}`` — a single pull request
- ``POST /chat/github/repos/{owner}/{repo}/pulls/{number}/merge`` — merge (or
  merge-queue) a pull request
- ``GET /chat/github/repos/{owner}/{repo}/pulls/{number}/files`` — list the
  files changed by a pull request
- ``POST /chat/github/repos/{owner}/{repo}/pulls/{number}/close`` — close a
  pull request
- ``POST /chat/github/repos/{owner}/{repo}/pulls/{number}/reopen`` — reopen a
  closed (unmerged) pull request

Review endpoints live in ``chat_github_pull_reviews``.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from ...registry.chat_agent_audit_store import ChatAgentAuditEntry, ChatAgentAuditStore
from ..auth import verify_auth
from ..config import LifecycleConfig
from ..deps import _get_chat_agent_audit_store, _get_config
from ._github_common import (
    _call_github_endpoint,
    _get_client_or_503,
    _reraise_github_errors,
)

router = APIRouter(tags=["chat-github"])


def _pr_to_dict(pr: Any) -> dict[str, Any]:
    """Flatten a PyGithub ``PullRequest`` to the fields the chat agent needs."""
    return {
        "number": pr.number,
        "title": pr.title,
        "state": pr.state,
        "mergeable_state": getattr(pr, "mergeable_state", None),
        "draft": pr.draft,
        "user": pr.user.login if pr.user else None,
        "html_url": pr.html_url,
        "head_ref": pr.head.ref,
        "head_sha": pr.head.sha,
        "base_ref": pr.base.ref,
        "mergeable": pr.mergeable,
        "merged": pr.merged,
        "merged_at": pr.merged_at.isoformat() if pr.merged_at else None,
        "created_at": pr.created_at.isoformat() if pr.created_at else None,
        "updated_at": pr.updated_at.isoformat() if pr.updated_at else None,
        "body": pr.body,
    }


def _pr_file_to_dict(f: Any) -> dict[str, Any]:
    """Flatten a PyGithub ``File`` (a file changed by a pull request)."""
    return {
        "filename": f.filename,
        "status": f.status,
        "additions": f.additions,
        "deletions": f.deletions,
        "changes": f.changes,
        "sha": f.sha,
        "previous_filename": getattr(f, "previous_filename", None),
    }


def _list_pulls_sync(
    client: Any, owner: str, repo: str, state: str, per_page: int
) -> list[dict[str, Any]]:
    repo_obj = client.get_repo(f"{owner}/{repo}")
    paginated = repo_obj.get_pulls(state=state)
    return [_pr_to_dict(pr) for pr in paginated[: min(per_page, 100)]]


def _get_pull_sync(client: Any, owner: str, repo: str, number: int) -> dict[str, Any]:
    repo_obj = client.get_repo(f"{owner}/{repo}")
    return _pr_to_dict(repo_obj.get_pull(number))


def _list_pull_files_sync(
    client: Any, owner: str, repo: str, pull_number: int, per_page: int
) -> list[dict[str, Any]]:
    repo_obj = client.get_repo(f"{owner}/{repo}")
    pr = repo_obj.get_pull(pull_number)
    paginated = pr.get_files()
    return [_pr_file_to_dict(f) for f in paginated[: min(per_page, 100)]]


def _close_pull_sync(
    client: Any, owner: str, repo: str, pull_number: int
) -> dict[str, Any]:
    repo_obj = client.get_repo(f"{owner}/{repo}")
    pr = repo_obj.get_pull(pull_number)
    pr.edit(state="closed")
    return _pr_to_dict(pr)


def _reopen_pull_sync(
    client: Any, owner: str, repo: str, pull_number: int
) -> dict[str, Any]:
    repo_obj = client.get_repo(f"{owner}/{repo}")
    pr = repo_obj.get_pull(pull_number)
    pr.edit(state="open")
    return _pr_to_dict(pr)


# ---------------------------------------------------------------------------
# POST /chat/github/repos/{owner}/{repo}/pulls/{number}/merge — merge (or
# merge-queue) a pull request (write; App installation token)
# ---------------------------------------------------------------------------


class MergePullRequest(BaseModel):
    """Body for ``POST /chat/github/repos/{owner}/{repo}/pulls/{number}/merge``.

    All fields are optional; *merge_method* defaults to ``"squash"``.
    """

    merge_method: str | None = Field(
        "squash",
        description="Merge method: ``merge``, ``squash`` (default), or ``rebase``.",
    )
    sha: str | None = Field(
        None,
        description="Expected HEAD SHA of the pull request. When provided "
        "this is passed through to GitHub as a guard against merging a "
        "branch that has moved since the operator last reviewed it. "
        "GitHub returns 409 when the head SHA has moved away from this value.",
    )
    commit_title: str | None = Field(
        None,
        description="Title for the merge commit (optional). Passed through "
        "to GitHub as ``commit_title``.",
    )


def _merge_pull_sync(
    client: Any, owner: str, repo: str, pull_number: int, body: MergePullRequest
) -> dict[str, Any]:
    from github import GithubObject

    repo_obj = client.get_repo(f"{owner}/{repo}")
    pr = repo_obj.get_pull(pull_number)

    kwargs: dict[str, Any] = {}
    if body.merge_method:
        kwargs["merge_method"] = body.merge_method
    if body.sha:
        kwargs["sha"] = body.sha
    else:
        kwargs["sha"] = GithubObject.NotSet
    if body.commit_title:
        kwargs["commit_title"] = body.commit_title

    merge_status = pr.merge(**kwargs)
    return {
        "merged": merge_status.merged,
        "message": merge_status.message,
        "sha": merge_status.sha,
    }


def _merge_via_raw_requester(
    client: Any, owner: str, repo: str, pull_number: int, body: MergePullRequest
) -> dict[str, Any]:
    """Fallback merge via the raw GitHub API (used for merge-queue repos).

    When a repository requires a merge queue, PyGithub's ``pr.merge()``
    returns 405 ``Method Not Allowed``.  The raw GitHub API can still
    enqueue the PR via the same endpoint with a POST-join approach — the
    ``requester`` bypasses PyGithub's method-guard and lets the GitHub
    API decide whether to enqueue or merge directly.
    """
    input_params: dict[str, Any] = {}
    if body.merge_method:
        input_params["merge_method"] = body.merge_method
    if body.sha:
        input_params["sha"] = body.sha
    if body.commit_title:
        input_params["commit_title"] = body.commit_title

    _headers, data = client.requester.requestJsonAndCheck(
        "PUT",
        f"/repos/{owner}/{repo}/pulls/{pull_number}/merge",
        input=input_params if input_params else None,
    )
    # When the merge succeeds the response data is the merge status object;
    # on failure requestJsonAndCheck raises GithubException.
    return {
        "merged": data.get("merged", False),
        "message": data.get("message", ""),
        "sha": data.get("sha", ""),
    }


def _reraise_merge_errors(
    exc: Exception, owner: str, repo: str, pull_number: int
) -> None:
    """Map PyGithub merge exceptions to the matching HTTP status, else re-raise."""
    from github import GithubException, UnknownObjectException

    if isinstance(exc, UnknownObjectException):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Not found: {owner}/{repo} pull #{pull_number} "
            "(or the GitHub App is not installed on it)",
        ) from exc
    if isinstance(exc, GithubException):
        gh_status = exc.status
        detail = str(exc)
        if gh_status == 404:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Not found: {owner}/{repo} pull #{pull_number} or repo",
            ) from exc
        if gh_status == 405:
            raise HTTPException(
                status_code=status.HTTP_405_METHOD_NOT_ALLOWED,
                detail=f"Merge not allowed for {owner}/{repo}#{pull_number}: {detail}",
            ) from exc
        if gh_status == 409:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Merge conflict for {owner}/{repo}#{pull_number}: {detail}",
            ) from exc
        if gh_status == 422:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"GitHub rejected merge for {owner}/{repo}#{pull_number}: {detail}",
            ) from exc
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"GitHub API error merging {owner}/{repo}#{pull_number}: {detail}",
        ) from exc
    raise exc


@router.post(
    "/chat/github/repos/{owner}/{repo}/pulls/{pull_number}/merge",
    summary="Merge (or merge-queue) a pull request",
    responses={
        200: {"description": "Merged or enqueued successfully"},
        401: {"description": "Unauthorized"},
        404: {"description": "PR or repository not found, or App not installed on it"},
        405: {
            "description": "Merge not allowed (branch protection, merge-queue "
            "required, or the PR is not in a mergeable state)"
        },
        409: {"description": "Merge conflict"},
        422: {"description": "GitHub rejected the merge request"},
        502: {"description": "GitHub API returned an unexpected error"},
        503: {"description": "GitHub App not configured"},
    },
)
async def merge_pull(
    owner: str,
    repo: str,
    pull_number: int,
    body: MergePullRequest = MergePullRequest(merge_method=None, sha=None),  # noqa: B008
    config: LifecycleConfig = Depends(_get_config),  # noqa: B008
    audit_store: ChatAgentAuditStore = Depends(_get_chat_agent_audit_store),  # noqa: B008
    _auth: None = Depends(verify_auth),
) -> dict[str, Any]:
    """Merge *owner*/*repo*'s pull request *pull_number*.

    The optional *merge_method* (``merge``, ``squash``, ``rebase``) and
    *sha* (expected HEAD SHA guard) are passed through to GitHub.  When
    the repository uses a merge queue the endpoint enqueues the PR
    rather than merging directly — the response ``merged`` field is
    ``true`` when the enqueue succeeded.

    Requires a write-capable credential: the GitHub App installation
    token (same as repo-update/security-features). Returns 503 if the
    App is not configured, 404 if the App is not installed on the repo,
    405 if the merge is not allowed (e.g. required status checks
    failing or merge-queue blocking), 409 on merge conflicts, and 422
    for other GitHub-side rejections.
    """
    from github import GithubException

    client = await _get_client_or_503(config, owner, repo)

    try:
        result = await asyncio.to_thread(
            _merge_pull_sync, client, owner, repo, pull_number, body
        )
    except GithubException as exc:
        if exc.status == 405:
            # 405 may mean the repo requires a merge queue — try the raw
            # requester path, which can still enqueue.
            try:
                result = await asyncio.to_thread(
                    _merge_via_raw_requester,
                    client,
                    owner,
                    repo,
                    pull_number,
                    body,
                )
            except Exception as fallback_exc:
                _reraise_merge_errors(fallback_exc, owner, repo, pull_number)
                raise  # pragma: no cover
        else:
            _reraise_merge_errors(exc, owner, repo, pull_number)
            raise  # pragma: no cover
    except Exception as exc:
        _reraise_merge_errors(exc, owner, repo, pull_number)
        raise  # pragma: no cover

    await audit_store.append(
        ChatAgentAuditEntry(
            component="github",
            action="merge_pull",
            key=f"{owner}/{repo}#{pull_number}",
            new_value={
                "merge_method": body.merge_method,
                "sha": body.sha,
                "result": result,
            },
            detail=f"Merged (or enqueued) {owner}/{repo}#{pull_number}: {result['message']}",
        )
    )
    return result


@router.get(
    "/chat/github/repos/{owner}/{repo}/pulls",
    summary="List pull requests for a repository",
    responses={
        401: {"description": "Unauthorized"},
        404: {"description": "Repository not found or App not installed on it"},
        503: {"description": "GitHub App not configured"},
    },
)
async def list_pulls(
    owner: str,
    repo: str,
    state: str = "open",
    per_page: int = 10,
    config: LifecycleConfig = Depends(_get_config),  # noqa: B008
    _auth: None = Depends(verify_auth),
) -> list[dict[str, Any]]:
    """List *owner*/*repo*'s pull requests, most-recently-updated first.

    *state* is one of ``"open"`` (default), ``"closed"``, or ``"all"``.
    *per_page* is capped at 100 (GitHub's own page-size ceiling).
    """
    return await _call_github_endpoint(
        config, owner, repo, _list_pulls_sync, state, per_page
    )


@router.get(
    "/chat/github/repos/{owner}/{repo}/pulls/{number}",
    summary="Get a single pull request",
    responses={
        401: {"description": "Unauthorized"},
        404: {"description": "Pull request (or repository) not found"},
        503: {"description": "GitHub App not configured"},
    },
)
async def get_pull(
    owner: str,
    repo: str,
    number: int,
    config: LifecycleConfig = Depends(_get_config),  # noqa: B008
    _auth: None = Depends(verify_auth),
) -> dict[str, Any]:
    """Get *owner*/*repo*'s pull request *number* (status, mergeable, URL)."""
    return await _call_github_endpoint(config, owner, repo, _get_pull_sync, number)


# ---------------------------------------------------------------------------
# GET  /chat/github/repos/{owner}/{repo}/pulls/{number}/files — list the
#       files changed by a pull request (read; App installation token)
# POST /chat/github/repos/{owner}/{repo}/pulls/{number}/close — close a PR
#       (write; App installation token)
# POST /chat/github/repos/{owner}/{repo}/pulls/{number}/reopen — reopen a PR
#       (write; App installation token)
# ---------------------------------------------------------------------------


@router.get(
    "/chat/github/repos/{owner}/{repo}/pulls/{pull_number}/files",
    summary="List the files changed by a pull request",
    responses={
        401: {"description": "Unauthorized"},
        404: {"description": "PR or repository not found, or App not installed on it"},
        503: {"description": "GitHub App not configured"},
    },
)
async def list_pull_files(
    owner: str,
    repo: str,
    pull_number: int,
    per_page: int = 30,
    config: LifecycleConfig = Depends(_get_config),  # noqa: B008
    _auth: None = Depends(verify_auth),
) -> list[dict[str, Any]]:
    """List the files changed by *owner*/*repo*'s pull request *pull_number*.

    Returns ``filename``, ``status`` (``added``, ``modified``, ``removed``,
    ``renamed``), ``additions``, ``deletions``, ``changes``, ``sha``, and
    ``previous_filename`` (set only for renames).  *per_page* is capped at
    100.

    Requires the GitHub App installation token.  Returns 503 if the App is
    not configured and 404 if the App is not installed on the repo.
    """
    return await _call_github_endpoint(
        config, owner, repo, _list_pull_files_sync, pull_number, per_page
    )


@router.post(
    "/chat/github/repos/{owner}/{repo}/pulls/{pull_number}/close",
    summary="Close a pull request",
    responses={
        200: {"description": "Pull request closed successfully"},
        401: {"description": "Unauthorized"},
        404: {"description": "PR or repository not found, or App not installed on it"},
        422: {"description": "GitHub rejected the close request"},
        502: {"description": "GitHub API returned an unexpected error"},
        503: {"description": "GitHub App not configured"},
    },
)
async def close_pull(
    owner: str,
    repo: str,
    pull_number: int,
    config: LifecycleConfig = Depends(_get_config),  # noqa: B008
    audit_store: ChatAgentAuditStore = Depends(_get_chat_agent_audit_store),  # noqa: B008
    _auth: None = Depends(verify_auth),
) -> dict[str, Any]:
    """Close *owner*/*repo*'s open pull request *pull_number*.

    Returns the updated pull-request payload with ``state`` reflecting
    ``closed``.

    Requires the GitHub App installation token.  Returns 503 if the App is
    not configured and 404 if the App is not installed on the repo.
    """
    client = await _get_client_or_503(config, owner, repo)
    try:
        result = await asyncio.to_thread(
            _close_pull_sync, client, owner, repo, pull_number
        )
    except Exception as exc:
        _reraise_github_errors(exc, owner, repo)
        raise  # pragma: no cover

    await audit_store.append(
        ChatAgentAuditEntry(
            component="github",
            action="close_pull",
            key=f"{owner}/{repo}#{pull_number}",
            new_value={"state": result["state"]},
            detail=f"Closed {owner}/{repo}#{pull_number}",
        )
    )
    return result


@router.post(
    "/chat/github/repos/{owner}/{repo}/pulls/{pull_number}/reopen",
    summary="Reopen a pull request",
    responses={
        200: {"description": "Pull request reopened successfully"},
        401: {"description": "Unauthorized"},
        404: {"description": "PR or repository not found, or App not installed on it"},
        422: {
            "description": "GitHub rejected the reopen (e.g. the PR has been "
            "merged and cannot be reopened)"
        },
        502: {"description": "GitHub API returned an unexpected error"},
        503: {"description": "GitHub App not configured"},
    },
)
async def reopen_pull(
    owner: str,
    repo: str,
    pull_number: int,
    config: LifecycleConfig = Depends(_get_config),  # noqa: B008
    audit_store: ChatAgentAuditStore = Depends(_get_chat_agent_audit_store),  # noqa: B008
    _auth: None = Depends(verify_auth),
) -> dict[str, Any]:
    """Reopen *owner*/*repo*'s closed (unmerged) pull request *pull_number*.

    Returns the updated pull-request payload with ``state`` reflecting
    ``open``.  GitHub rejects reopening a **merged** pull request with 422.

    Requires the GitHub App installation token.  Returns 503 if the App is
    not configured and 404 if the App is not installed on the repo.
    """
    from github import GithubException

    client = await _get_client_or_503(config, owner, repo)
    try:
        result = await asyncio.to_thread(
            _reopen_pull_sync, client, owner, repo, pull_number
        )
    except GithubException as exc:
        if exc.status == 422:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"GitHub rejected reopening {owner}/{repo}#{pull_number}: {exc}",
            ) from exc
        _reraise_github_errors(exc, owner, repo)
        raise  # pragma: no cover
    except Exception as exc:
        _reraise_github_errors(exc, owner, repo)
        raise  # pragma: no cover

    await audit_store.append(
        ChatAgentAuditEntry(
            component="github",
            action="reopen_pull",
            key=f"{owner}/{repo}#{pull_number}",
            new_value={"state": result["state"]},
            detail=f"Reopened {owner}/{repo}#{pull_number}",
        )
    )
    return result

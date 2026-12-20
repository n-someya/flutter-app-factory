"""Idempotent GitHub repository, branch, and secrets provisioning via gh CLI."""

from __future__ import annotations

from typing import Mapping, Optional

from .models import CommandRunner, StepResult, StepStatus, default_command_runner


def _sanitize(text: str, secrets: Mapping[str, str]) -> str:
    cleaned = text.strip()
    for value in secrets.values():
        if value:
            cleaned = cleaned.replace(value, "***")
    return cleaned


def ensure_github_repo(
    repo: str,
    *,
    private: bool = True,
    dry_run: bool = False,
    runner: Optional[CommandRunner] = None,
) -> StepResult:
    """Reuse an existing GitHub repository or create it with gh CLI."""
    exec_runner = runner or default_command_runner
    view_res = exec_runner(["gh", "repo", "view", repo, "--json", "nameWithOwner"], None, None)
    if view_res.returncode == 0:
        return StepResult(
            step="github.repo",
            status=StepStatus.REUSED,
            detail=f"Repository {repo} already exists",
        )

    if dry_run:
        return StepResult(
            step="github.repo",
            status=StepStatus.SKIPPED,
            detail=f"Dry-run: would create repository {repo}",
        )

    visibility_flag = "--private" if private else "--public"
    create_res = exec_runner(["gh", "repo", "create", repo, visibility_flag], None, None)
    if create_res.returncode != 0:
        return StepResult(
            step="github.repo",
            status=StepStatus.FAILED,
            detail=f"Failed to create repository {repo}: {create_res.stderr.strip()}",
        )

    return StepResult(
        step="github.repo",
        status=StepStatus.CREATED,
        detail=f"Created repository {repo}",
    )


def ensure_production_branch(
    repo: str,
    *,
    base_branch: str = "main",
    target_branch: str = "production",
    dry_run: bool = False,
    runner: Optional[CommandRunner] = None,
) -> StepResult:
    """Reuse or create the production branch from the base branch HEAD SHA."""
    exec_runner = runner or default_command_runner
    check_res = exec_runner(
        ["gh", "api", f"repos/{repo}/git/ref/heads/{target_branch}"],
        None,
        None,
    )
    if check_res.returncode == 0:
        return StepResult(
            step="github.production_branch",
            status=StepStatus.REUSED,
            detail=f"Branch {target_branch} already exists on {repo}",
        )

    if dry_run:
        return StepResult(
            step="github.production_branch",
            status=StepStatus.SKIPPED,
            detail=f"Dry-run: would create branch {target_branch} from {base_branch} on {repo}",
        )

    sha_res = exec_runner(
        [
            "gh",
            "api",
            f"repos/{repo}/git/ref/heads/{base_branch}",
            "--jq",
            ".object.sha",
        ],
        None,
        None,
    )
    sha = sha_res.stdout.strip()
    if sha_res.returncode != 0 or not sha:
        return StepResult(
            step="github.production_branch",
            status=StepStatus.FAILED,
            detail=(
                f"Could not resolve {base_branch} SHA on {repo}: "
                f"{sha_res.stderr.strip() or 'empty SHA'}"
            ),
        )

    create_res = exec_runner(
        [
            "gh",
            "api",
            f"repos/{repo}/git/refs",
            "-f",
            f"ref=refs/heads/{target_branch}",
            "-f",
            f"sha={sha}",
        ],
        None,
        None,
    )
    if create_res.returncode != 0:
        return StepResult(
            step="github.production_branch",
            status=StepStatus.FAILED,
            detail=f"Failed to create branch {target_branch} on {repo}: {create_res.stderr.strip()}",
        )

    return StepResult(
        step="github.production_branch",
        status=StepStatus.CREATED,
        detail=f"Created branch {target_branch} from {base_branch} ({sha[:7]}) on {repo}",
    )


def sync_github_secrets(
    repo: str,
    secrets: Mapping[str, str],
    *,
    dry_run: bool = False,
    runner: Optional[CommandRunner] = None,
) -> list[StepResult]:
    """Set GitHub Actions secrets via stdin without exposing secret values in logs."""
    exec_runner = runner or default_command_runner
    results: list[StepResult] = []

    for name in sorted(secrets.keys()):
        value = secrets[name]
        step_id = f"github.secret.{name}"
        if not value:
            results.append(
                StepResult(
                    step=step_id,
                    status=StepStatus.SKIPPED,
                    detail=f"Skipped empty secret {name}",
                )
            )
            continue

        if dry_run:
            results.append(
                StepResult(
                    step=step_id,
                    status=StepStatus.SKIPPED,
                    detail=f"Dry-run: would set secret {name} on {repo}",
                )
            )
            continue

        res = exec_runner(
            ["gh", "secret", "set", name, "--repo", repo],
            None,
            value,
        )
        if res.returncode != 0:
            safe_err = _sanitize(res.stderr, secrets)
            results.append(
                StepResult(
                    step=step_id,
                    status=StepStatus.FAILED,
                    detail=f"Failed to set secret {name} on {repo}: {safe_err}",
                )
            )
        else:
            results.append(
                StepResult(
                    step=step_id,
                    status=StepStatus.UPDATED,
                    detail=f"Synced secret {name} to {repo}",
                )
            )

    return results

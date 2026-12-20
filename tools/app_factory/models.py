"""Domain models, validation, and atomic file helpers for App Factory."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any, Callable, Mapping, Optional, Sequence


PACKAGE_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]*(\.[a-zA-Z][a-zA-Z0-9_]*)+$")
BUNDLE_ID_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9-]*(\.[a-zA-Z0-9-]+)+$")
GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
DEPLOYMENT_TARGET_RE = re.compile(r"^\d+(\.\d+)?$")
ADMOB_APP_ID_RE = re.compile(r"^ca-app-pub-\d+~\d+$")
ADMOB_AD_UNIT_ID_RE = re.compile(r"^ca-app-pub-\d+/\d+$")
VALID_PLAY_TRACKS = frozenset({"internal", "alpha", "beta", "production"})


@dataclass(frozen=True)
class CommandResult:
    """Outcome of a subprocess invocation."""

    returncode: int
    stdout: str
    stderr: str


CommandRunner = Callable[[Sequence[str], Optional[Path], Optional[str]], CommandResult]


def default_command_runner(
    cmd: Sequence[str],
    cwd: Optional[Path] = None,
    stdin_text: Optional[str] = None,
) -> CommandResult:
    """Run an external CLI command without invoking a shell."""
    completed = subprocess.run(
        list(cmd),
        cwd=str(cwd) if cwd is not None else None,
        input=stdin_text,
        text=True,
        capture_output=True,
        check=False,
    )
    return CommandResult(
        returncode=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
    )


class SpecValidationError(ValueError):
    """Raised when an AppSpec fails boundary validation."""

    def __init__(self, errors: Mapping[str, str]) -> None:
        self.errors = dict(errors)
        details = "; ".join(f"{k}: {v}" for k, v in sorted(self.errors.items()))
        super().__init__(f"Invalid AppSpec: {details}")


class StepStatus(Enum):
    """Lifecycle outcome of an idempotent bootstrap step."""

    CREATED = "created"
    REUSED = "reused"
    UPDATED = "updated"
    SKIPPED = "skipped"
    MANUAL_REQUIRED = "manual_required"
    FAILED = "failed"


@dataclass(frozen=True)
class StepResult:
    """Structured result for one step in a workflow run."""

    step: str
    status: StepStatus
    detail: str
    artifacts: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "status": self.status.value,
            "detail": self.detail,
            "artifacts": list(self.artifacts),
        }


@dataclass
class BootstrapReport:
    """Aggregated report for a CLI phase execution."""

    app_name: str
    phase: str
    steps: list[StepResult] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return all(step.status != StepStatus.FAILED for step in self.steps)

    def add(
        self,
        step: str,
        status: StepStatus,
        detail: str,
        artifacts: Sequence[str] = (),
    ) -> StepResult:
        result = StepResult(
            step=step,
            status=status,
            detail=detail,
            artifacts=tuple(artifacts),
        )
        self.steps.append(result)
        return result

    def to_dict(self) -> dict[str, Any]:
        return {
            "app_name": self.app_name,
            "phase": self.phase,
            "ok": self.ok,
            "steps": [step.to_dict() for step in self.steps],
            "metadata": dict(self.metadata),
        }

    def to_markdown(self) -> str:
        status_label = "PASS" if self.ok else "FAIL"
        lines = [
            f"# App Factory Report: {self.app_name} ({self.phase})",
            "",
            f"Overall status: **{status_label}**",
            "",
            "| Step | Status | Detail |",
            "| --- | --- | --- |",
        ]
        for step in self.steps:
            safe_detail = step.detail.replace("|", "\\|").replace("\n", " ")
            lines.append(f"| `{step.step}` | `{step.status.value}` | {safe_detail} |")
        if self.metadata:
            lines.extend(["", "## Metadata", ""])
            for key, value in sorted(self.metadata.items()):
                lines.append(f"- `{key}`: `{value}`")
        return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class AppSpec:
    """Validated specification for a Flutter app managed by App Factory."""

    app_name: str
    display_name: str
    package_name: str
    bundle_id: str
    github_repo: str
    flutter_version: str = "3.41.2"
    play_test_track: str = "alpha"
    ios_deployment_target: str = "15.0"
    android_key_alias: str = "upload"
    admob_android_app_id: str = ""
    admob_android_rewarded_id: str = ""
    admob_ios_app_id: str = ""
    admob_ios_rewarded_id: str = ""
    testers_google_group: str = ""

    @property
    def sku(self) -> str:
        return re.sub(r"[^a-zA-Z0-9._-]", "-", self.bundle_id)

    @property
    def profile_name(self) -> str:
        return f"{self.app_name} AppStore"

    def with_admob(
        self,
        *,
        android_app_id: str = "",
        android_rewarded_id: str = "",
        ios_app_id: str = "",
        ios_rewarded_id: str = "",
    ) -> AppSpec:
        updated = replace(
            self,
            admob_android_app_id=android_app_id or self.admob_android_app_id,
            admob_android_rewarded_id=android_rewarded_id or self.admob_android_rewarded_id,
            admob_ios_app_id=ios_app_id or self.admob_ios_app_id,
            admob_ios_rewarded_id=ios_rewarded_id or self.admob_ios_rewarded_id,
        )
        validate_spec(updated)
        return updated

    def to_dict(self) -> dict[str, str]:
        return {
            "app_name": self.app_name,
            "display_name": self.display_name,
            "package_name": self.package_name,
            "bundle_id": self.bundle_id,
            "github_repo": self.github_repo,
            "flutter_version": self.flutter_version,
            "play_test_track": self.play_test_track,
            "ios_deployment_target": self.ios_deployment_target,
            "android_key_alias": self.android_key_alias,
            "admob_android_app_id": self.admob_android_app_id,
            "admob_android_rewarded_id": self.admob_android_rewarded_id,
            "admob_ios_app_id": self.admob_ios_app_id,
            "admob_ios_rewarded_id": self.admob_ios_rewarded_id,
            "testers_google_group": self.testers_google_group,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AppSpec:
        if not isinstance(data, Mapping):
            raise SpecValidationError({"spec": "must be a JSON object"})

        def _str(key: str, default: str = "") -> str:
            raw = data.get(key, default)
            if raw is None:
                return default
            if not isinstance(raw, str):
                return str(raw).strip()
            return raw.strip()

        spec = cls(
            app_name=_str("app_name"),
            display_name=_str("display_name"),
            package_name=_str("package_name"),
            bundle_id=_str("bundle_id"),
            github_repo=_str("github_repo"),
            flutter_version=_str("flutter_version", "3.41.2") or "3.41.2",
            play_test_track=_str("play_test_track", "alpha") or "alpha",
            ios_deployment_target=_str("ios_deployment_target", "15.0") or "15.0",
            android_key_alias=_str("android_key_alias", "upload") or "upload",
            admob_android_app_id=_str("admob_android_app_id"),
            admob_android_rewarded_id=_str("admob_android_rewarded_id"),
            admob_ios_app_id=_str("admob_ios_app_id"),
            admob_ios_rewarded_id=_str("admob_ios_rewarded_id"),
            testers_google_group=_str("testers_google_group"),
        )
        validate_spec(spec)
        return spec

    @classmethod
    def from_file(cls, path: Path) -> AppSpec:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise SpecValidationError({"spec": f"failed to read {path}: {exc}"}) from exc
        except json.JSONDecodeError as exc:
            raise SpecValidationError({"spec": f"invalid JSON in {path}: {exc}"}) from exc
        return cls.from_dict(raw)


def validate_spec(spec: AppSpec) -> None:
    """Validate all domain invariants on AppSpec at the system boundary."""
    errors: dict[str, str] = {}

    if not spec.app_name:
        errors["app_name"] = "must be non-empty"
    elif any(ch in spec.app_name for ch in ("/", "\\", "\n", "\r")):
        errors["app_name"] = "must not contain path separators or newlines"

    if not spec.display_name:
        errors["display_name"] = "must be non-empty"
    elif any(ch in spec.display_name for ch in ("\n", "\r")):
        errors["display_name"] = "must not contain newlines"

    if not PACKAGE_NAME_RE.match(spec.package_name):
        errors["package_name"] = (
            "must be reverse-DNS Android package format (e.g. com.example.myapp)"
        )

    if not BUNDLE_ID_RE.match(spec.bundle_id):
        errors["bundle_id"] = (
            "must be reverse-DNS Apple bundle ID format (e.g. com.example.myapp)"
        )

    if not GITHUB_REPO_RE.match(spec.github_repo):
        errors["github_repo"] = "must use owner/repo format"

    if not spec.flutter_version:
        errors["flutter_version"] = "must be non-empty"

    if spec.play_test_track not in VALID_PLAY_TRACKS:
        errors["play_test_track"] = (
            f"must be one of {', '.join(sorted(VALID_PLAY_TRACKS))}"
        )

    if not DEPLOYMENT_TARGET_RE.match(spec.ios_deployment_target):
        errors["ios_deployment_target"] = "must be numeric version (e.g. 15.0)"
    else:
        parts = spec.ios_deployment_target.split(".")
        major = int(parts[0])
        minor = int(parts[1]) if len(parts) > 1 else 0
        if (major, minor) < (15, 0):
            errors["ios_deployment_target"] = "must be >= 15.0"

    if not spec.android_key_alias:
        errors["android_key_alias"] = "must be non-empty"

    if spec.admob_android_app_id and not ADMOB_APP_ID_RE.match(spec.admob_android_app_id):
        errors["admob_android_app_id"] = "must match ca-app-pub-<pub>~<app>"
    if spec.admob_ios_app_id and not ADMOB_APP_ID_RE.match(spec.admob_ios_app_id):
        errors["admob_ios_app_id"] = "must match ca-app-pub-<pub>~<app>"
    if spec.admob_android_rewarded_id and not ADMOB_AD_UNIT_ID_RE.match(
        spec.admob_android_rewarded_id
    ):
        errors["admob_android_rewarded_id"] = "must match ca-app-pub-<pub>/<unit>"
    if spec.admob_ios_rewarded_id and not ADMOB_AD_UNIT_ID_RE.match(
        spec.admob_ios_rewarded_id
    ):
        errors["admob_ios_rewarded_id"] = "must match ca-app-pub-<pub>/<unit>"

    if errors:
        raise SpecValidationError(errors)


def atomic_write_text(
    path: Path,
    content: str,
    *,
    mode: Optional[int] = None,
    encoding: str = "utf-8",
) -> StepStatus:
    """Write text atomically via temp file + os.replace, reporting CREATED/UPDATED/REUSED."""
    path.parent.mkdir(parents=True, exist_ok=True)
    existed = path.exists()
    if existed:
        try:
            existing = path.read_text(encoding=encoding)
        except OSError:
            existing = None
        if existing == content:
            if mode is not None:
                os.chmod(path, mode)
            return StepStatus.REUSED

    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="\n") as handle:
            handle.write(content)
        if mode is not None:
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    return StepStatus.UPDATED if existed else StepStatus.CREATED

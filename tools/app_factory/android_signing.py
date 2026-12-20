"""Idempotent Android upload keystore provisioning via keytool."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import os
from pathlib import Path
from typing import Optional

from .models import CommandRunner, StepStatus, atomic_write_text, default_command_runner


class AndroidSigningError(RuntimeError):
    """Raised when Android upload keystore provisioning fails."""


@dataclass(frozen=True)
class KeystoreResult:
    """Result of ensuring an Android upload keystore and key.properties."""

    status: StepStatus
    keystore_path: Path
    key_properties_path: Path
    keystore_base64: str
    key_alias: str


def _resolve_store_file_entry(keystore_path: Path, key_properties_path: Path) -> str:
    app_dir = key_properties_path.parent / "app"
    try:
        rel_to_app = keystore_path.resolve().relative_to(app_dir.resolve())
        return rel_to_app.as_posix()
    except ValueError:
        return keystore_path.name


def ensure_upload_keystore(
    keystore_path: Path,
    key_properties_path: Path,
    alias: str,
    store_password: str,
    key_password: str,
    dname: str = "CN=App Factory, OU=Mobile, O=Developer, L=Tokyo, ST=Tokyo, C=JP",
    *,
    runner: Optional[CommandRunner] = None,
) -> KeystoreResult:
    """Ensure RSA-2048 JKS upload keystore and android/key.properties exist."""
    if not alias.strip():
        raise AndroidSigningError("Android key alias must be non-empty")
    if len(store_password) < 6 or len(key_password) < 6:
        raise AndroidSigningError(
            "Keystore store_password and key_password must be at least 6 characters"
        )

    keystore_path.parent.mkdir(parents=True, exist_ok=True)
    key_properties_path.parent.mkdir(parents=True, exist_ok=True)

    exec_runner = runner or default_command_runner
    if keystore_path.exists():
        status = StepStatus.REUSED
    else:
        tmp_keystore = keystore_path.parent / f".{keystore_path.name}.tmp"
        if tmp_keystore.exists():
            tmp_keystore.unlink()
        cmd = [
            "keytool",
            "-genkeypair",
            "-v",
            "-keystore",
            str(tmp_keystore),
            "-storetype",
            "JKS",
            "-keyalg",
            "RSA",
            "-keysize",
            "2048",
            "-validity",
            "10000",
            "-alias",
            alias,
            "-storepass",
            store_password,
            "-keypass",
            key_password,
            "-dname",
            dname,
        ]
        result = exec_runner(cmd, None, None)
        if result.returncode != 0 or not tmp_keystore.exists():
            tmp_keystore.unlink(missing_ok=True)
            sanitized_err = (
                result.stderr.replace(store_password, "***").replace(key_password, "***").strip()
            )
            raise AndroidSigningError(f"keytool failed (exit {result.returncode}): {sanitized_err}")
        os.chmod(tmp_keystore, 0o600)
        os.replace(tmp_keystore, keystore_path)
        status = StepStatus.CREATED

    store_file_entry = _resolve_store_file_entry(keystore_path, key_properties_path)
    key_properties_content = (
        f"storePassword={store_password}\n"
        f"keyPassword={key_password}\n"
        f"keyAlias={alias}\n"
        f"storeFile={store_file_entry}\n"
    )
    atomic_write_text(key_properties_path, key_properties_content, mode=0o600)

    keystore_base64 = base64.b64encode(keystore_path.read_bytes()).decode("ascii")
    return KeystoreResult(
        status=status,
        keystore_path=keystore_path,
        key_properties_path=key_properties_path,
        keystore_base64=keystore_base64,
        key_alias=alias,
    )

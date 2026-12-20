"""CLI entrypoint for the App Factory toolkit."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any, Callable, Mapping, Optional, Sequence

from .admob_api import AdMobApiError, AdMobConfig, fetch_admob_ids
from .android_signing import AndroidSigningError, ensure_upload_keystore
from .asc_api import AppStoreConnectClient, AscApiError
from .github_setup import (
    ensure_github_repo,
    ensure_production_branch,
    sync_github_secrets,
)
from .models import (
    AppSpec,
    BootstrapReport,
    CommandRunner,
    SpecValidationError,
    StepStatus,
    atomic_write_text,
    default_command_runner,
)
from .scaffolder import (
    build_initial_setup_manifest,
    patch_android_manifest,
    patch_ios_info_plist,
    render_ad_constants_dart,
    scaffold_project,
    verify_project,
)


def _print_report(report: BootstrapReport, fmt: str, out: Any) -> None:
    if fmt == "json":
        out.write(json.dumps(report.to_dict(), indent=2, ensure_ascii=False) + "\n")
    else:
        out.write(report.to_markdown())


def _cmd_init_spec(args: argparse.Namespace, out: Any, err: Any) -> int:
    output_path = Path(args.output)
    if output_path.exists() and not args.overwrite:
        err.write(
            f"Refusing to overwrite existing {output_path}. Pass --overwrite to replace it.\n"
        )
        return 1

    starter = AppSpec.from_dict(
        {
            "app_name": args.app_name,
            "display_name": args.display_name,
            "package_name": args.package_name,
            "bundle_id": args.bundle_id,
            "github_repo": args.github_repo,
            "flutter_version": args.flutter_version,
            "play_test_track": args.play_test_track,
            "ios_deployment_target": args.ios_deployment_target,
            "android_key_alias": args.android_key_alias,
            "testers_google_group": args.testers_google_group,
        }
    )
    status = atomic_write_text(
        output_path,
        json.dumps(starter.to_dict(), indent=2, ensure_ascii=False) + "\n",
    )
    report = BootstrapReport(app_name=starter.app_name, phase="init-spec")
    report.add("init-spec.write", status, f"Wrote starter spec to {output_path}", (str(output_path),))
    _print_report(report, args.format, out)
    return 0


def _cmd_phase1(
    args: argparse.Namespace,
    out: Any,
    *,
    env: Mapping[str, str],
    runner: CommandRunner,
    asc_client_factory: Optional[Callable[[str, str, str], AppStoreConnectClient]] = None,
) -> int:
    spec = AppSpec.from_file(Path(args.spec))
    project_dir = Path(args.project_dir)
    dry_run = bool(args.dry_run)
    skip_remote = bool(args.skip_remote)

    report = BootstrapReport(app_name=spec.app_name, phase="phase1")
    report.metadata["package_name"] = spec.package_name
    report.metadata["bundle_id"] = spec.bundle_id
    report.metadata["github_repo"] = spec.github_repo

    default_aab_rel = "build/app/outputs/bundle/release/app-release.aab"
    for step_res in scaffold_project(
        spec,
        project_dir,
        initial_aab_path=default_aab_rel,
        dry_run=dry_run,
    ):
        report.steps.append(step_res)

    secrets_to_sync: dict[str, str] = {}

    store_pw = args.store_password or env.get("STORE_PASSWORD", "")
    key_pw = args.key_password or env.get("KEY_PASSWORD", "") or store_pw
    should_keystore = bool(args.generate_keystore or store_pw)
    if should_keystore:
        if dry_run:
            report.add(
                "android.keystore",
                StepStatus.SKIPPED,
                "Dry-run: would ensure Android upload keystore",
            )
        elif not store_pw:
            report.add(
                "android.keystore",
                StepStatus.MANUAL_REQUIRED,
                "Set STORE_PASSWORD or --store-password to generate Android upload keystore",
            )
        else:
            try:
                ks_res = ensure_upload_keystore(
                    keystore_path=project_dir / "android/app/upload-keystore.jks",
                    key_properties_path=project_dir / "android/key.properties",
                    alias=spec.android_key_alias,
                    store_password=store_pw,
                    key_password=key_pw,
                    runner=runner,
                )
                secrets_to_sync["KEYSTORE_BASE64"] = ks_res.keystore_base64
                secrets_to_sync["STORE_PASSWORD"] = store_pw
                secrets_to_sync["KEY_PASSWORD"] = key_pw
                secrets_to_sync["KEY_ALIAS"] = ks_res.key_alias
                report.add(
                    "android.keystore",
                    ks_res.status,
                    f"{ks_res.status.value.capitalize()} upload keystore at {ks_res.keystore_path}",
                    (str(ks_res.keystore_path), str(ks_res.key_properties_path)),
                )
            except AndroidSigningError as exc:
                report.add("android.keystore", StepStatus.FAILED, str(exc))
    else:
        report.add(
            "android.keystore",
            StepStatus.SKIPPED,
            "Skipped keystore generation (pass --generate-keystore or set STORE_PASSWORD)",
        )

    if not skip_remote:
        key_id = env.get("APP_STORE_CONNECT_KEY_ID", "")
        issuer_id = env.get("APP_STORE_CONNECT_ISSUER_ID", "")
        private_key = env.get("APP_STORE_CONNECT_PRIVATE_KEY", "")
        if key_id and issuer_id and private_key:
            if dry_run:
                report.add(
                    "apple.asc_bootstrap",
                    StepStatus.SKIPPED,
                    f"Dry-run: would register Bundle ID {spec.bundle_id} and profile {spec.profile_name}",
                )
            else:
                client_ctor = asc_client_factory or (
                    lambda k, i, p: AppStoreConnectClient(k, i, p)
                )
                client = client_ctor(key_id, issuer_id, private_key)
                try:
                    b_status, b_data = client.ensure_bundle_id(spec.bundle_id, spec.app_name)
                    report.add(
                        "apple.bundle_id",
                        b_status,
                        f"{b_status.value.capitalize()} Bundle ID {spec.bundle_id} (id={b_data['id']})",
                    )
                    cert = client.find_distribution_certificate()
                    report.add(
                        "apple.distribution_cert",
                        StepStatus.REUSED,
                        f"Reused distribution certificate {cert['id']} ({cert.get('certificateType', '')})",
                    )
                    p_status, p_data = client.ensure_appstore_profile(
                        spec.profile_name,
                        b_data["id"],
                        cert["id"],
                    )
                    report.add(
                        "apple.provisioning_profile",
                        p_status,
                        f"{p_status.value.capitalize()} profile {p_data['name']} (id={p_data['id']})",
                    )
                    if p_data.get("profileContent"):
                        secrets_to_sync["APPLE_PROVISIONING_PROFILE_BASE64"] = p_data["profileContent"]
                    secrets_to_sync["APP_STORE_CONNECT_KEY_ID"] = key_id
                    secrets_to_sync["APP_STORE_CONNECT_ISSUER_ID"] = issuer_id
                    secrets_to_sync["APP_STORE_CONNECT_PRIVATE_KEY"] = private_key
                except AscApiError as exc:
                    report.add("apple.asc_bootstrap", StepStatus.FAILED, str(exc))
        else:
            report.add(
                "apple.asc_bootstrap",
                StepStatus.MANUAL_REQUIRED,
                "Set APP_STORE_CONNECT_KEY_ID, APP_STORE_CONNECT_ISSUER_ID, and APP_STORE_CONNECT_PRIVATE_KEY to register Bundle ID and profile via API",
            )
    else:
        report.add("apple.asc_bootstrap", StepStatus.SKIPPED, "Skipped (--skip-remote)")

    if args.build_initial_aab:
        if dry_run:
            report.add(
                "android.initial_aab",
                StepStatus.SKIPPED,
                "Dry-run: would run flutter build appbundle --release",
            )
        else:
            build_res = runner(
                ["flutter", "build", "appbundle", "--release", "--dart-define=USE_TEST_ADS=true"],
                project_dir,
                None,
            )
            built_aab = project_dir / default_aab_rel
            if build_res.returncode != 0 or not built_aab.exists():
                report.add(
                    "android.initial_aab",
                    StepStatus.FAILED,
                    f"flutter build appbundle failed (exit {build_res.returncode}): {build_res.stderr.strip()}",
                )
            else:
                copied_rel = f"dist/initial_setup/{spec.app_name}-initial.aab"
                copied_path = project_dir / copied_rel
                copied_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(built_aab, copied_path)
                manifest = build_initial_setup_manifest(
                    spec,
                    project_dir,
                    initial_aab_path=copied_rel,
                )
                atomic_write_text(
                    project_dir / "dist/initial_setup/manifest.json",
                    json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
                )
                report.add(
                    "android.initial_aab",
                    StepStatus.CREATED,
                    f"Built initial AAB and copied to {copied_rel}",
                    (copied_rel,),
                )

    for env_secret in (
        "APPLE_CERTIFICATE_BASE64",
        "APPLE_CERTIFICATE_PASSWORD",
        "GOOGLE_PLAY_SERVICE_ACCOUNT_JSON",
    ):
        if env.get(env_secret):
            secrets_to_sync[env_secret] = env[env_secret]

    if not skip_remote:
        report.steps.append(
            ensure_github_repo(spec.github_repo, dry_run=dry_run, runner=runner)
        )
        report.steps.append(
            ensure_production_branch(spec.github_repo, dry_run=dry_run, runner=runner)
        )
        if secrets_to_sync:
            report.steps.extend(
                sync_github_secrets(
                    spec.github_repo,
                    secrets_to_sync,
                    dry_run=dry_run,
                    runner=runner,
                )
            )
    else:
        report.add("github.setup", StepStatus.SKIPPED, "Skipped (--skip-remote)")

    report.add(
        "phase2.handoff",
        StepStatus.MANUAL_REQUIRED,
        "Complete 5-minute store registration using dist/initial_setup/checklist.md, then run phase3-admob",
        ("dist/initial_setup/checklist.md", "dist/initial_setup/manifest.json"),
    )

    _print_report(report, args.format, out)
    return 0 if report.ok else 1


def _cmd_phase3_admob(
    args: argparse.Namespace,
    out: Any,
    *,
    env: Mapping[str, str],
    admob_fetcher: Optional[Callable[[str, str, str, str], AdMobConfig]] = None,
) -> int:
    project_dir = Path(args.project_dir)
    spec_path = Path(args.spec) if args.spec else None
    spec: Optional[AppSpec] = AppSpec.from_file(spec_path) if spec_path else None

    package_name = args.package_name or (spec.package_name if spec else "")
    bundle_id = args.bundle_id or (spec.bundle_id if spec else "")
    app_label = spec.app_name if spec else project_dir.name

    report = BootstrapReport(app_name=app_label, phase="phase3-admob")

    api_config = AdMobConfig()
    if args.publisher_id:
        access_token = env.get("ADMOB_ACCESS_TOKEN", "")
        if not access_token:
            report.add(
                "admob.api_fetch",
                StepStatus.FAILED,
                "ADMOB_ACCESS_TOKEN environment variable is required with --publisher-id",
            )
            _print_report(report, args.format, out)
            return 1
        fetcher = admob_fetcher or fetch_admob_ids
        try:
            api_config = fetcher(args.publisher_id, access_token, package_name, bundle_id)
            report.add(
                "admob.api_fetch",
                StepStatus.REUSED if api_config.has_any() else StepStatus.SKIPPED,
                f"Fetched AdMob config for {package_name} / {bundle_id}",
            )
        except AdMobApiError as exc:
            report.add("admob.api_fetch", StepStatus.FAILED, str(exc))
            _print_report(report, args.format, out)
            return 1

    resolved = AdMobConfig(
        android_app_id=args.android_app_id or api_config.android_app_id or (spec.admob_android_app_id if spec else ""),
        android_rewarded_id=args.android_rewarded_id or api_config.android_rewarded_id or (spec.admob_android_rewarded_id if spec else ""),
        ios_app_id=args.ios_app_id or api_config.ios_app_id or (spec.admob_ios_app_id if spec else ""),
        ios_rewarded_id=args.ios_rewarded_id or api_config.ios_rewarded_id or (spec.admob_ios_rewarded_id if spec else ""),
    )

    if not resolved.has_any():
        report.add(
            "admob.resolve",
            StepStatus.FAILED,
            "No AdMob IDs provided via --publisher-id or explicit flags",
        )
        _print_report(report, args.format, out)
        return 1

    if spec is not None:
        effective_spec = spec.with_admob(
            android_app_id=resolved.android_app_id,
            android_rewarded_id=resolved.android_rewarded_id,
            ios_app_id=resolved.ios_app_id,
            ios_rewarded_id=resolved.ios_rewarded_id,
        )
    else:
        effective_spec = AppSpec.from_dict(
            {
                "app_name": app_label,
                "display_name": app_label,
                "package_name": package_name or "com.example.placeholder",
                "bundle_id": bundle_id or "com.example.placeholder",
                "github_repo": "owner/placeholder",
                "admob_android_app_id": resolved.android_app_id,
                "admob_android_rewarded_id": resolved.android_rewarded_id,
                "admob_ios_app_id": resolved.ios_app_id,
                "admob_ios_rewarded_id": resolved.ios_rewarded_id,
            }
        )

    ad_dart_path = project_dir / "lib/core/constants/ad_constants.dart"
    dart_status = atomic_write_text(ad_dart_path, render_ad_constants_dart(effective_spec))
    report.add(
        "admob.ad_constants",
        dart_status,
        f"{dart_status.value.capitalize()} lib/core/constants/ad_constants.dart",
        ("lib/core/constants/ad_constants.dart",),
    )

    plist_path = project_dir / "ios/Runner/Info.plist"
    plist_status = patch_ios_info_plist(plist_path, effective_spec.admob_ios_app_id)
    report.add(
        "admob.info_plist",
        plist_status,
        f"{plist_status.value.capitalize()} ios/Runner/Info.plist",
        ("ios/Runner/Info.plist",),
    )

    manifest_xml_path = project_dir / "android/app/src/main/AndroidManifest.xml"
    xml_status = patch_android_manifest(manifest_xml_path, effective_spec.admob_android_app_id)
    report.add(
        "admob.android_manifest",
        xml_status,
        f"{xml_status.value.capitalize()} android/app/src/main/AndroidManifest.xml",
        ("android/app/src/main/AndroidManifest.xml",),
    )

    if spec_path is not None and spec is not None:
        spec_status = atomic_write_text(
            spec_path,
            json.dumps(effective_spec.to_dict(), indent=2, ensure_ascii=False) + "\n",
        )
        report.add(
            "admob.spec",
            spec_status,
            f"{spec_status.value.capitalize()} {spec_path}",
            (str(spec_path),),
        )

    setup_manifest_path = project_dir / "dist/initial_setup/manifest.json"
    if setup_manifest_path.exists():
        manifest_data = json.loads(setup_manifest_path.read_text(encoding="utf-8"))
        manifest_data["admob"] = {
            "android_app_id": effective_spec.admob_android_app_id,
            "android_rewarded_id": effective_spec.admob_android_rewarded_id,
            "ios_app_id": effective_spec.admob_ios_app_id,
            "ios_rewarded_id": effective_spec.admob_ios_rewarded_id,
            "uses_test_fallback": not all(
                (
                    effective_spec.admob_android_app_id,
                    effective_spec.admob_android_rewarded_id,
                    effective_spec.admob_ios_app_id,
                    effective_spec.admob_ios_rewarded_id,
                )
            ),
        }
        m_status = atomic_write_text(
            setup_manifest_path,
            json.dumps(manifest_data, indent=2, ensure_ascii=False) + "\n",
        )
        report.add(
            "admob.setup_manifest",
            m_status,
            f"{m_status.value.capitalize()} dist/initial_setup/manifest.json",
            ("dist/initial_setup/manifest.json",),
        )

    _print_report(report, args.format, out)
    return 0 if report.ok else 1


def _cmd_verify(args: argparse.Namespace, out: Any) -> int:
    spec = AppSpec.from_file(Path(args.spec)) if args.spec else None
    report = verify_project(Path(args.project_dir), spec=spec)
    _print_report(report, args.format, out)
    return 0 if report.ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="app_factory",
        description="Idempotent Flutter CI/CD App Factory CLI toolkit",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init-spec", help="Write a starter app_factory.json template")
    p_init.add_argument("--output", default="app_factory.json")
    p_init.add_argument("--app-name", default="sample_app")
    p_init.add_argument("--display-name", default="Sample App")
    p_init.add_argument("--package-name", default="com.example.sample_app")
    p_init.add_argument("--bundle-id", default="com.example.sample-app")
    p_init.add_argument("--github-repo", default="owner/sample-app")
    p_init.add_argument("--flutter-version", default="3.41.2")
    p_init.add_argument("--play-test-track", default="alpha")
    p_init.add_argument("--ios-deployment-target", default="15.0")
    p_init.add_argument("--android-key-alias", default="upload")
    p_init.add_argument("--testers-google-group", default="")
    p_init.add_argument("--overwrite", action="store_true")
    p_init.add_argument("--format", choices=("markdown", "json"), default="markdown")

    p_p1 = sub.add_parser("phase1", help="Bootstrap CI/Fastlane/signing/ASC/GitHub and Phase 2 pack")
    p_p1.add_argument("--spec", required=True, help="Path to app_factory.json")
    p_p1.add_argument("--project-dir", default=".", help="Flutter project root directory")
    p_p1.add_argument("--dry-run", action="store_true", help="Plan actions without mutating files or remotes")
    p_p1.add_argument("--skip-remote", action="store_true", help="Skip Apple ASC API and GitHub CLI calls")
    p_p1.add_argument("--build-initial-aab", action="store_true", help="Build signed initial AAB for Play Console")
    p_p1.add_argument("--generate-keystore", action="store_true", help="Generate or reuse Android upload keystore")
    p_p1.add_argument("--store-password", default="", help="Android keystore store password (or STORE_PASSWORD env)")
    p_p1.add_argument("--key-password", default="", help="Android keystore key password (or KEY_PASSWORD env)")
    p_p1.add_argument("--format", choices=("markdown", "json"), default="markdown")

    p_p3 = sub.add_parser("phase3-admob", help="Wire AdMob IDs from AdMob API v1 or explicit flags")
    p_p3.add_argument("--spec", default="", help="Optional path to app_factory.json")
    p_p3.add_argument("--project-dir", default=".", help="Flutter project root directory")
    p_p3.add_argument("--publisher-id", default="", help="AdMob publisher ID (requires ADMOB_ACCESS_TOKEN env)")
    p_p3.add_argument("--package-name", default="")
    p_p3.add_argument("--bundle-id", default="")
    p_p3.add_argument("--android-app-id", default="")
    p_p3.add_argument("--android-rewarded-id", default="")
    p_p3.add_argument("--ios-app-id", default="")
    p_p3.add_argument("--ios-rewarded-id", default="")
    p_p3.add_argument("--format", choices=("markdown", "json"), default="markdown")

    p_verify = sub.add_parser("verify", help="Verify generated CI/Fastlane/Podfile/plist/checklist files")
    p_verify.add_argument("--project-dir", default=".", help="Flutter project root directory")
    p_verify.add_argument("--spec", default="", help="Optional path to app_factory.json")
    p_verify.add_argument("--format", choices=("markdown", "json"), default="markdown")

    return parser


def run_cli(
    argv: Optional[Sequence[str]] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    runner: Optional[CommandRunner] = None,
    out: Any = None,
    err: Any = None,
    asc_client_factory: Optional[Callable[[str, str, str], AppStoreConnectClient]] = None,
    admob_fetcher: Optional[Callable[[str, str, str, str], AdMobConfig]] = None,
) -> int:
    """Execute the App Factory CLI with injectable dependencies for testability."""
    stdout = out if out is not None else sys.stdout
    stderr = err if err is not None else sys.stderr
    effective_env = env if env is not None else os.environ
    effective_runner = runner or default_command_runner

    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        if args.command == "init-spec":
            return _cmd_init_spec(args, stdout, stderr)
        if args.command == "phase1":
            return _cmd_phase1(
                args,
                stdout,
                env=effective_env,
                runner=effective_runner,
                asc_client_factory=asc_client_factory,
            )
        if args.command == "phase3-admob":
            return _cmd_phase3_admob(
                args,
                stdout,
                env=effective_env,
                admob_fetcher=admob_fetcher,
            )
        if args.command == "verify":
            return _cmd_verify(args, stdout)
    except SpecValidationError as exc:
        stderr.write(f"{exc}\n")
        return 2

    return 1


def main() -> None:
    raise SystemExit(run_cli())

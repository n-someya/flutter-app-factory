"""Unit and E2E tests for the App Factory CLI toolkit."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import plistlib
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET

from tools.app_factory.admob_api import AdMobConfig, extract_admob_config, fetch_admob_ids
from tools.app_factory.android_signing import AndroidSigningError, ensure_upload_keystore
from tools.app_factory.asc_api import (
    AppStoreConnectClient,
    AscApiError,
    der_ecdsa_sig_to_p1363,
    generate_asc_jwt,
)
from tools.app_factory.cli import run_cli
from tools.app_factory.github_setup import (
    ensure_github_repo,
    ensure_production_branch,
    sync_github_secrets,
)
from tools.app_factory.models import (
    AppSpec,
    BootstrapReport,
    CommandResult,
    SpecValidationError,
    StepStatus,
    atomic_write_text,
)
from tools.app_factory.scaffolder import (
    ADMOB_MANIFEST_META_NAME,
    ANDROID_NS,
    GOOGLE_SKADNETWORK_ID,
    GOOGLE_TEST_ANDROID_APP_ID,
    GOOGLE_TEST_IOS_APP_ID,
    patch_android_manifest,
    patch_ios_info_plist,
    scaffold_project,
    validate_workflow_yaml_stdlib,
    verify_project,
)


def _sample_spec_dict(**overrides: str) -> dict[str, str]:
    base = {
        "app_name": "pocket_quiz",
        "display_name": "Pocket Quiz",
        "package_name": "com.example.pocketquiz",
        "bundle_id": "com.example.pocketquiz",
        "github_repo": "n-someya/pocket-quiz",
        "testers_google_group": "pocket-testers@googlegroups.com",
    }
    base.update(overrides)
    return base


def _seed_flutter_skeleton(project_dir: Path) -> None:
    plist_path = project_dir / "ios/Runner/Info.plist"
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    plist_bytes = plistlib.dumps(
        {
            "CFBundleDisplayName": "Pocket Quiz",
            "CFBundleIdentifier": "$(PRODUCT_BUNDLE_IDENTIFIER)",
        },
        fmt=plistlib.FMT_XML,
    )
    plist_path.write_bytes(plist_bytes)

    manifest_path = project_dir / "android/app/src/main/AndroidManifest.xml"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        '<manifest xmlns:android="http://schemas.android.com/apk/res/android">\n'
        '    <application android:label="Pocket Quiz">\n'
        '        <meta-data android:name="flutterEmbedding" android:value="2" />\n'
        "    </application>\n"
        "</manifest>\n",
        encoding="utf-8",
    )


def _p1363_to_der(sig_bytes: bytes) -> bytes:
    """Convert 64-byte IEEE P1363 ECDSA signature back to ASN.1 DER for openssl verify."""
    assert len(sig_bytes) == 64

    def _encode_int(raw: bytes) -> bytes:
        stripped = raw.lstrip(b"\x00") or b"\x00"
        if stripped[0] & 0x80:
            stripped = b"\x00" + stripped
        return bytes([0x02, len(stripped)]) + stripped

    body = _encode_int(sig_bytes[:32]) + _encode_int(sig_bytes[32:])
    return bytes([0x30, len(body)]) + body


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + padding)


class TestModels(unittest.TestCase):
    def test_valid_spec_defaults_and_derived_fields(self) -> None:
        spec = AppSpec.from_dict(_sample_spec_dict())
        self.assertEqual(spec.flutter_version, "3.41.2")
        self.assertEqual(spec.play_test_track, "alpha")
        self.assertEqual(spec.ios_deployment_target, "15.0")
        self.assertEqual(spec.android_key_alias, "upload")
        self.assertEqual(spec.sku, "com.example.pocketquiz")
        self.assertEqual(spec.profile_name, "pocket_quiz AppStore")

    def test_boundary_validation_reports_exact_fields(self) -> None:
        bad = _sample_spec_dict(
            app_name="",
            display_name="",
            package_name="not_reverse_dns",
            bundle_id="invalid bundle",
            github_repo="missing-slash",
            ios_deployment_target="14.5",
            play_test_track="invalid_track",
            admob_android_app_id="bad-id",
            admob_ios_rewarded_id="bad-unit",
        )
        with self.assertRaises(SpecValidationError) as ctx:
            AppSpec.from_dict(bad)
        expected_fields = {
            "app_name",
            "display_name",
            "package_name",
            "bundle_id",
            "github_repo",
            "ios_deployment_target",
            "play_test_track",
            "admob_android_app_id",
            "admob_ios_rewarded_id",
        }
        self.assertEqual(set(ctx.exception.errors.keys()), expected_fields)

    def test_report_serialization_and_atomic_write_statuses(self) -> None:
        report = BootstrapReport(app_name="demo", phase="phase1", metadata={"repo": "a/b"})
        report.add("step1", StepStatus.CREATED, "Created item", ("a.txt",))
        report.add("step2", StepStatus.REUSED, "Reused item")
        self.assertTrue(report.ok)
        as_dict = report.to_dict()
        self.assertTrue(as_dict["ok"])
        self.assertEqual(len(as_dict["steps"]), 2)
        md = report.to_markdown()
        self.assertIn("PASS", md)
        self.assertIn("| `step1` | `created` | Created item |", md)

        report.add("step3", StepStatus.FAILED, "Boom")
        self.assertFalse(report.ok)
        self.assertIn("FAIL", report.to_markdown())

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "nested/file.txt"
            self.assertEqual(atomic_write_text(target, "hello\n"), StepStatus.CREATED)
            self.assertEqual(atomic_write_text(target, "hello\n"), StepStatus.REUSED)
            self.assertEqual(atomic_write_text(target, "world\n"), StepStatus.UPDATED)
            self.assertEqual(target.read_text(encoding="utf-8"), "world\n")


class TestAscApi(unittest.TestCase):
    def test_generate_es256_jwt_with_real_ephemeral_openssl_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            priv_path = tmp_dir / "ephemeral.p8"
            pub_path = tmp_dir / "ephemeral.pub.pem"

            gen = subprocess.run(
                ["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(priv_path)],
                capture_output=True,
                check=True,
            )
            self.assertEqual(gen.returncode, 0)
            subprocess.run(
                ["openssl", "ec", "-in", str(priv_path), "-pubout", "-out", str(pub_path)],
                capture_output=True,
                check=True,
            )

            pem_text = priv_path.read_text(encoding="utf-8")
            jwt_token = generate_asc_jwt(
                key_id="KEY1234567",
                issuer_id="11111111-2222-3333-4444-555555555555",
                private_key_pem=pem_text,
                ttl_seconds=600,
                now=1700000000,
            )

            parts = jwt_token.split(".")
            self.assertEqual(len(parts), 3)
            header = json.loads(_b64url_decode(parts[0]).decode("utf-8"))
            payload = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
            sig_p1363 = _b64url_decode(parts[2])

            self.assertEqual(header, {"alg": "ES256", "kid": "KEY1234567", "typ": "JWT"})
            self.assertEqual(payload["iss"], "11111111-2222-3333-4444-555555555555")
            self.assertEqual(payload["iat"], 1700000000)
            self.assertEqual(payload["exp"], 1700000600)
            self.assertEqual(payload["aud"], "appstoreconnect-v1")
            self.assertEqual(len(sig_p1363), 64)

            # Cryptographically verify the P1363 signature with OpenSSL public key
            sig_der_path = tmp_dir / "sig.der"
            sig_der_path.write_bytes(_p1363_to_der(sig_p1363))
            verify = subprocess.run(
                ["openssl", "dgst", "-sha256", "-verify", str(pub_path), "-signature", str(sig_der_path)],
                input=f"{parts[0]}.{parts[1]}".encode("ascii"),
                capture_output=True,
                check=False,
            )
            self.assertEqual(verify.returncode, 0, msg=verify.stderr.decode("utf-8", errors="replace"))

            # Also verify Base64-encoded PEM works identically
            b64_pem = base64.b64encode(pem_text.encode("utf-8")).decode("ascii")
            jwt_from_b64 = generate_asc_jwt(
                key_id="KEY1234567",
                issuer_id="11111111-2222-3333-4444-555555555555",
                private_key_pem=b64_pem,
                now=1700000000,
            )
            self.assertEqual(len(_b64url_decode(jwt_from_b64.split(".")[2])), 64)

    def test_der_to_p1363_handles_sign_padding_and_short_ints(self) -> None:
        r_with_sign = b"\x00" + bytes([0x80] + [0x11] * 31)  # 33 bytes with 0x00 sign byte
        s_short = b"\x01\x02\x03"  # 3 bytes -> left-padded to 32 bytes
        body = bytes([0x02, len(r_with_sign)]) + r_with_sign + bytes([0x02, len(s_short)]) + s_short
        der = bytes([0x30, len(body)]) + body

        p1363 = der_ecdsa_sig_to_p1363(der, part_size=32)
        self.assertEqual(len(p1363), 64)
        self.assertEqual(p1363[:32], bytes([0x80] + [0x11] * 31))
        self.assertEqual(p1363[32:], b"\x00" * 29 + b"\x01\x02\x03")

        with self.assertRaises(ValueError):
            der_ecdsa_sig_to_p1363(b"\x31\x00")

    def test_asc_client_idempotent_bundle_cert_and_profile(self) -> None:
        calls: list[tuple[str, str]] = []
        state = {"bundle_created": False, "profile_created": False}

        def fake_http(method: str, url: str, headers: dict, payload: dict | None):
            self.assertTrue(headers["Authorization"].startswith("Bearer "))
            calls.append((method, url))

            if method == "GET" and "/v1/bundleIds?" in url:
                if state["bundle_created"]:
                    return 200, {
                        "data": [
                            {
                                "id": "BID123",
                                "attributes": {
                                    "identifier": "com.example.pocketquiz",
                                    "name": "pocket_quiz",
                                    "platform": "IOS",
                                },
                            }
                        ]
                    }
                return 200, {"data": []}

            if method == "POST" and url.endswith("/v1/bundleIds"):
                state["bundle_created"] = True
                return 201, {
                    "data": {
                        "id": "BID123",
                        "attributes": payload["data"]["attributes"],
                    }
                }

            if method == "GET" and "/v1/certificates?" in url:
                return 200, {
                    "data": [
                        {
                            "id": "CERT_EXPIRED",
                            "attributes": {
                                "name": "Old Dist",
                                "certificateType": "IOS_DISTRIBUTION",
                                "expirationDate": "2024-01-01T00:00:00Z",
                            },
                        },
                        {
                            "id": "CERT_OLDER_VALID",
                            "attributes": {
                                "name": "Valid Older",
                                "certificateType": "IOS_DISTRIBUTION",
                                "expirationDate": "2027-01-01T00:00:00Z",
                            },
                        },
                        {
                            "id": "CERT_LATEST",
                            "attributes": {
                                "name": "Latest Dist",
                                "certificateType": "DISTRIBUTION",
                                "expirationDate": "2028-06-01T00:00:00Z",
                            },
                        },
                    ]
                }

            if method == "GET" and "/v1/profiles?" in url:
                if state["profile_created"]:
                    return 200, {
                        "data": [
                            {
                                "id": "PROF999",
                                "attributes": {
                                    "name": "pocket_quiz AppStore",
                                    "uuid": "UUID-999",
                                    "profileState": "ACTIVE",
                                    "profileContent": "UFJPRklMRV9CQVNFNjQ=",
                                },
                                "relationships": {
                                    "bundleId": {"data": {"id": "BID123"}},
                                    "certificates": {"data": [{"id": "CERT_LATEST"}]},
                                },
                            }
                        ]
                    }
                return 200, {"data": []}

            if method == "POST" and url.endswith("/v1/profiles"):
                state["profile_created"] = True
                return 201, {
                    "data": {
                        "id": "PROF999",
                        "attributes": {
                            "name": payload["data"]["attributes"]["name"],
                            "uuid": "UUID-999",
                            "profileState": "ACTIVE",
                            "profileContent": "UFJPRklMRV9CQVNFNjQ=",
                        },
                    }
                }

            raise AssertionError(f"Unexpected request: {method} {url}")

        fake_der = bytes([0x30, 0x06, 0x02, 0x01, 0x01, 0x02, 0x01, 0x02])
        client = AppStoreConnectClient(
            key_id="K1",
            issuer_id="ISS1",
            private_key_pem="-----BEGIN PRIVATE KEY-----\nFAKE\n-----END PRIVATE KEY-----",
            http_requester=fake_http,
            binary_runner=lambda cmd, data: (0, fake_der, b""),
            now_fn=lambda: datetime(2026, 1, 1, tzinfo=timezone.utc),
        )

        # First pass creates bundle ID and profile, reuses latest valid distribution cert
        b_status, b_data = client.ensure_bundle_id("com.example.pocketquiz", "pocket_quiz")
        self.assertEqual(b_status, StepStatus.CREATED)
        self.assertEqual(b_data["id"], "BID123")

        cert = client.find_distribution_certificate()
        self.assertEqual(cert["id"], "CERT_LATEST")

        p_status, p_data = client.ensure_appstore_profile("pocket_quiz AppStore", "BID123", "CERT_LATEST")
        self.assertEqual(p_status, StepStatus.CREATED)
        self.assertEqual(p_data["profileContent"], "UFJPRklMRV9CQVNFNjQ=")

        # Second pass reuses both without issuing POSTs
        b_status2, _ = client.ensure_bundle_id("com.example.pocketquiz", "pocket_quiz")
        p_status2, _ = client.ensure_appstore_profile("pocket_quiz AppStore", "BID123", "CERT_LATEST")
        self.assertEqual(b_status2, StepStatus.REUSED)
        self.assertEqual(p_status2, StepStatus.REUSED)

        post_calls = [url for method, url in calls if method == "POST"]
        self.assertEqual(len(post_calls), 2)

    def test_find_distribution_certificate_raises_when_all_expired(self) -> None:
        fake_der = bytes([0x30, 0x06, 0x02, 0x01, 0x01, 0x02, 0x01, 0x02])
        client = AppStoreConnectClient(
            key_id="K1",
            issuer_id="ISS1",
            private_key_pem="-----BEGIN PRIVATE KEY-----\nFAKE\n-----END PRIVATE KEY-----",
            http_requester=lambda m, u, h, p: (
                200,
                {
                    "data": [
                        {
                            "id": "OLD",
                            "attributes": {"expirationDate": "2020-01-01T00:00:00Z"},
                        }
                    ]
                },
            ),
            binary_runner=lambda cmd, data: (0, fake_der, b""),
            now_fn=lambda: datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        with self.assertRaises(AscApiError):
            client.find_distribution_certificate()


class TestAndroidSigning(unittest.TestCase):
    def test_real_keytool_create_then_idempotent_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ks_path = root / "android/app/upload-keystore.jks"
            props_path = root / "android/key.properties"

            first = ensure_upload_keystore(
                keystore_path=ks_path,
                key_properties_path=props_path,
                alias="upload",
                store_password="secret-store-pass",
                key_password="secret-key-pass",
            )
            self.assertEqual(first.status, StepStatus.CREATED)
            self.assertTrue(ks_path.exists())
            self.assertTrue(props_path.exists())
            self.assertGreater(len(base64.b64decode(first.keystore_base64)), 100)
            props_text = props_path.read_text(encoding="utf-8")
            self.assertIn("storeFile=upload-keystore.jks\n", props_text)
            self.assertIn("keyAlias=upload\n", props_text)

            # Second run must reuse existing keystore without invoking keytool
            def fail_if_called(cmd, cwd, stdin):
                raise AssertionError(f"keytool should not run on reuse: {cmd}")

            second = ensure_upload_keystore(
                keystore_path=ks_path,
                key_properties_path=props_path,
                alias="upload",
                store_password="secret-store-pass",
                key_password="secret-key-pass",
                runner=fail_if_called,
            )
            self.assertEqual(second.status, StepStatus.REUSED)
            self.assertEqual(second.keystore_base64, first.keystore_base64)

    def test_keytool_failure_redacts_passwords(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(AndroidSigningError) as ctx:
                ensure_upload_keystore(
                    keystore_path=root / "android/app/upload-keystore.jks",
                    key_properties_path=root / "android/key.properties",
                    alias="upload",
                    store_password="super-secret-store",
                    key_password="super-secret-key",
                    runner=lambda cmd, cwd, stdin: CommandResult(
                        1, "", "error with super-secret-store and super-secret-key"
                    ),
                )
            self.assertNotIn("super-secret-store", str(ctx.exception))
            self.assertNotIn("super-secret-key", str(ctx.exception))


class TestAdMobApi(unittest.TestCase):
    def test_extract_admob_config_and_paginated_fetch(self) -> None:
        apps_page1 = {
            "apps": [
                {
                    "appId": "ca-app-pub-1111111111111111~2222222222",
                    "platform": "ANDROID",
                    "linkedAppInfo": {"appStoreId": "com.example.pocketquiz"},
                }
            ],
            "nextPageToken": "p2",
        }
        apps_page2 = {
            "apps": [
                {
                    "appId": "ca-app-pub-1111111111111111~3333333333",
                    "platform": "IOS",
                    "linkedAppInfo": {"appStoreId": "com.example.pocketquiz"},
                }
            ]
        }
        units_payload = {
            "adUnits": [
                {
                    "appId": "ca-app-pub-1111111111111111~2222222222",
                    "adUnitId": "ca-app-pub-1111111111111111/9999999999",
                    "adFormat": "BANNER",
                },
                {
                    "appId": "ca-app-pub-1111111111111111~2222222222",
                    "adUnitId": "ca-app-pub-1111111111111111/4444444444",
                    "adFormat": "REWARDED",
                },
                {
                    "appId": "ca-app-pub-1111111111111111~3333333333",
                    "adUnitId": "ca-app-pub-1111111111111111/5555555555",
                    "adFormat": "REWARDED",
                },
            ]
        }

        pure = extract_admob_config(
            {"apps": apps_page1["apps"] + apps_page2["apps"]},
            units_payload,
            package_name="com.example.pocketquiz",
            bundle_id="com.example.pocketquiz",
        )
        self.assertEqual(pure.android_app_id, "ca-app-pub-1111111111111111~2222222222")
        self.assertEqual(pure.android_rewarded_id, "ca-app-pub-1111111111111111/4444444444")
        self.assertEqual(pure.ios_app_id, "ca-app-pub-1111111111111111~3333333333")
        self.assertEqual(pure.ios_rewarded_id, "ca-app-pub-1111111111111111/5555555555")

        def fake_get(url: str, headers: dict):
            self.assertEqual(headers["Authorization"], "Bearer tok-123")
            if url.endswith("/apps"):
                return apps_page1
            if "pageToken=p2" in url:
                return apps_page2
            if url.endswith("/adUnits"):
                return units_payload
            raise AssertionError(f"Unexpected URL: {url}")

        fetched = fetch_admob_ids(
            publisher_id="accounts/pub-1111111111111111",
            access_token="tok-123",
            package_name="com.example.pocketquiz",
            bundle_id="com.example.pocketquiz",
            http_get=fake_get,
        )
        self.assertEqual(fetched, pure)


class TestGitHubSetup(unittest.TestCase):
    def test_repo_branch_and_secrets_idempotent_and_no_secret_leak(self) -> None:
        recorded: list[tuple[list[str], str | None]] = []

        def fake_runner(cmd, cwd, stdin_text):
            cmd_list = list(cmd)
            recorded.append((cmd_list, stdin_text))
            if cmd_list[:3] == ["gh", "repo", "view"]:
                return CommandResult(1, "", "not found")
            if cmd_list[:3] == ["gh", "repo", "create"]:
                return CommandResult(0, "created", "")
            if cmd_list[:3] == ["gh", "api", "repos/n-someya/pocket-quiz/git/ref/heads/production"]:
                return CommandResult(1, "", "404")
            if cmd_list[:3] == ["gh", "api", "repos/n-someya/pocket-quiz/git/ref/heads/main"]:
                return CommandResult(0, "abcdef1234567890\n", "")
            if cmd_list[:3] == ["gh", "api", "repos/n-someya/pocket-quiz/git/refs"]:
                return CommandResult(0, "{}", "")
            if cmd_list[:3] == ["gh", "secret", "set"]:
                return CommandResult(0, "", "")
            raise AssertionError(f"Unexpected command: {cmd_list}")

        repo_res = ensure_github_repo("n-someya/pocket-quiz", runner=fake_runner)
        self.assertEqual(repo_res.status, StepStatus.CREATED)

        branch_res = ensure_production_branch("n-someya/pocket-quiz", runner=fake_runner)
        self.assertEqual(branch_res.status, StepStatus.CREATED)

        secret_val = "TOP-SECRET-VALUE-98765"
        secret_results = sync_github_secrets(
            "n-someya/pocket-quiz",
            {"STORE_PASSWORD": secret_val, "EMPTY_KEY": ""},
            runner=fake_runner,
        )
        by_step = {r.step: r for r in secret_results}
        self.assertEqual(by_step["github.secret.STORE_PASSWORD"].status, StepStatus.UPDATED)
        self.assertEqual(by_step["github.secret.EMPTY_KEY"].status, StepStatus.SKIPPED)
        self.assertNotIn(secret_val, by_step["github.secret.STORE_PASSWORD"].detail)

        secret_calls = [entry for entry in recorded if entry[0][:3] == ["gh", "secret", "set"]]
        self.assertEqual(len(secret_calls), 1)
        cmd_args, stdin_payload = secret_calls[0]
        self.assertEqual(cmd_args, ["gh", "secret", "set", "STORE_PASSWORD", "--repo", "n-someya/pocket-quiz"])
        self.assertNotIn(secret_val, " ".join(cmd_args))
        self.assertEqual(stdin_payload, secret_val)

        # Dry-run must not mutate secrets
        dry_results = sync_github_secrets(
            "n-someya/pocket-quiz",
            {"STORE_PASSWORD": secret_val},
            dry_run=True,
            runner=lambda c, cwd, s: (_ for _ in ()).throw(AssertionError("should not run")),
        )
        self.assertEqual(dry_results[0].status, StepStatus.SKIPPED)
        self.assertNotIn(secret_val, dry_results[0].detail)


class TestScaffolderAndVerify(unittest.TestCase):
    def test_scaffold_is_idempotent_and_patches_plist_and_manifest(self) -> None:
        spec = AppSpec.from_dict(_sample_spec_dict())
        with tempfile.TemporaryDirectory() as tmp:
            project_dir = Path(tmp)
            _seed_flutter_skeleton(project_dir)

            first_run = scaffold_project(spec, project_dir)
            self.assertTrue(all(r.status != StepStatus.FAILED for r in first_run))

            # Verify plist patches
            plist_data = plistlib.loads((project_dir / "ios/Runner/Info.plist").read_bytes())
            self.assertIs(plist_data["ITSAppUsesNonExemptEncryption"], False)
            self.assertEqual(plist_data["GADApplicationIdentifier"], GOOGLE_TEST_IOS_APP_ID)
            sk_ids = [item["SKAdNetworkIdentifier"] for item in plist_data["SKAdNetworkItems"]]
            self.assertEqual(sk_ids, [GOOGLE_SKADNETWORK_ID])

            # Verify AndroidManifest.xml patch
            root = ET.fromstring(
                (project_dir / "android/app/src/main/AndroidManifest.xml").read_text(encoding="utf-8")
            )
            metas = [
                m
                for m in root.find("application").findall("meta-data")
                if m.attrib.get(f"{{{ANDROID_NS}}}name") == ADMOB_MANIFEST_META_NAME
            ]
            self.assertEqual(len(metas), 1)
            self.assertEqual(metas[0].attrib[f"{{{ANDROID_NS}}}value"], GOOGLE_TEST_ANDROID_APP_ID)

            # Verify checklist and manifest
            checklist = (project_dir / "dist/initial_setup/checklist.md").read_text(encoding="utf-8")
            self.assertIn("com.example.pocketquiz", checklist)
            self.assertIn("pocket-testers@googlegroups.com", checklist)
            self.assertIn("https://play.google.com/apps/testing/com.example.pocketquiz", checklist)

            # Second run must be completely idempotent (every step REUSED)
            second_run = scaffold_project(spec, project_dir)
            for res in second_run:
                # manifest.json updates file_statuses from "created" to "reused" on 2nd run, 3rd run is all REUSED
                if res.step != "scaffold.dist/initial_setup/manifest.json":
                    self.assertEqual(res.status, StepStatus.REUSED, msg=f"{res.step} was {res.status}")

            third_run = scaffold_project(spec, project_dir)
            for res in third_run:
                self.assertEqual(res.status, StepStatus.REUSED, msg=f"{res.step} was {res.status}")

            # Verify no duplicate SKAdNetworkItems or meta-data entries after repeated runs
            plist_after = plistlib.loads((project_dir / "ios/Runner/Info.plist").read_bytes())
            self.assertEqual(len(plist_after["SKAdNetworkItems"]), 1)

            verify_report = verify_project(project_dir, spec=spec)
            self.assertTrue(verify_report.ok, msg=verify_report.to_markdown())

    def test_verify_detects_broken_yaml(self) -> None:
        errors = validate_workflow_yaml_stdlib("name: Bad\non:\n\tpush:\n")
        self.assertTrue(any("tab character" in err for err in errors))
        self.assertTrue(any("jobs" in err for err in errors))


class TestCliEndToEnd(unittest.TestCase):
    def test_full_cli_lifecycle_init_phase1_phase3_verify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_dir = Path(tmp) / "my_app"
            _seed_flutter_skeleton(project_dir)
            spec_path = project_dir / "app_factory.json"

            # 1. init-spec
            out = io.StringIO()
            rc = run_cli(
                [
                    "init-spec",
                    "--output",
                    str(spec_path),
                    "--app-name",
                    "pocket_quiz",
                    "--display-name",
                    "Pocket Quiz",
                    "--package-name",
                    "com.example.pocketquiz",
                    "--bundle-id",
                    "com.example.pocketquiz",
                    "--github-repo",
                    "n-someya/pocket-quiz",
                    "--format",
                    "json",
                ],
                out=out,
            )
            self.assertEqual(rc, 0)
            self.assertTrue(spec_path.exists())

            # 2. phase1 with --skip-remote
            out1 = io.StringIO()
            rc1 = run_cli(
                [
                    "phase1",
                    "--spec",
                    str(spec_path),
                    "--project-dir",
                    str(project_dir),
                    "--skip-remote",
                    "--format",
                    "json",
                ],
                out=out1,
                env={},
            )
            self.assertEqual(rc1, 0, msg=out1.getvalue())
            p1_payload = json.loads(out1.getvalue())
            self.assertTrue(p1_payload["ok"])

            # 3. phase3-admob via mocked AdMob API v1 + explicit override
            out3 = io.StringIO()
            rc3 = run_cli(
                [
                    "phase3-admob",
                    "--spec",
                    str(spec_path),
                    "--project-dir",
                    str(project_dir),
                    "--publisher-id",
                    "pub-1111111111111111",
                    "--format",
                    "json",
                ],
                out=out3,
                env={"ADMOB_ACCESS_TOKEN": "fake-token"},
                admob_fetcher=lambda pub, tok, pkg, bid: AdMobConfig(
                    android_app_id="ca-app-pub-1111111111111111~2222222222",
                    android_rewarded_id="ca-app-pub-1111111111111111/4444444444",
                    ios_app_id="ca-app-pub-1111111111111111~3333333333",
                    ios_rewarded_id="ca-app-pub-1111111111111111/5555555555",
                ),
            )
            self.assertEqual(rc3, 0, msg=out3.getvalue())

            ad_dart = (project_dir / "lib/core/constants/ad_constants.dart").read_text(encoding="utf-8")
            self.assertIn("ca-app-pub-1111111111111111~2222222222", ad_dart)
            self.assertIn("ca-app-pub-1111111111111111/4444444444", ad_dart)
            self.assertIn("ca-app-pub-1111111111111111~3333333333", ad_dart)
            self.assertIn("ca-app-pub-1111111111111111/5555555555", ad_dart)
            self.assertIn("USE_TEST_ADS", ad_dart)

            plist_data = plistlib.loads((project_dir / "ios/Runner/Info.plist").read_bytes())
            self.assertEqual(
                plist_data["GADApplicationIdentifier"],
                "ca-app-pub-1111111111111111~3333333333",
            )

            xml_text = (project_dir / "android/app/src/main/AndroidManifest.xml").read_text(
                encoding="utf-8"
            )
            self.assertIn("ca-app-pub-1111111111111111~2222222222", xml_text)

            # 4. verify
            out_v = io.StringIO()
            rc_v = run_cli(
                [
                    "verify",
                    "--project-dir",
                    str(project_dir),
                    "--spec",
                    str(spec_path),
                ],
                out=out_v,
            )
            self.assertEqual(rc_v, 0, msg=out_v.getvalue())
            self.assertIn("PASS", out_v.getvalue())

    def test_phase1_with_initial_aab_build_and_remote_mocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_dir = Path(tmp) / "app2"
            _seed_flutter_skeleton(project_dir)
            spec_path = project_dir / "app_factory.json"
            spec_path.write_text(json.dumps(_sample_spec_dict()), encoding="utf-8")

            synced_secrets: dict[str, str] = {}

            def fake_runner(cmd, cwd, stdin_text):
                cmd_list = list(cmd)
                if cmd_list[:3] == ["flutter", "build", "appbundle"]:
                    aab = project_dir / "build/app/outputs/bundle/release/app-release.aab"
                    aab.parent.mkdir(parents=True, exist_ok=True)
                    aab.write_bytes(b"FAKE-AAB-BYTES")
                    return CommandResult(0, "Built app-release.aab", "")
                if cmd_list[:3] == ["gh", "repo", "view"]:
                    return CommandResult(0, '{"nameWithOwner":"n-someya/pocket-quiz"}', "")
                if cmd_list[:3] == ["gh", "api", "repos/n-someya/pocket-quiz/git/ref/heads/production"]:
                    return CommandResult(0, "{}", "")
                if cmd_list[:3] == ["gh", "secret", "set"]:
                    synced_secrets[cmd_list[3]] = stdin_text or ""
                    return CommandResult(0, "", "")
                raise AssertionError(f"Unexpected cmd: {cmd_list}")

            fake_der = bytes([0x30, 0x06, 0x02, 0x01, 0x01, 0x02, 0x01, 0x02])

            def fake_asc_http(method, url, headers, payload):
                if method == "GET" and "/v1/bundleIds?" in url:
                    return 200, {
                        "data": [
                            {
                                "id": "BID1",
                                "attributes": {
                                    "identifier": "com.example.pocketquiz",
                                    "name": "pocket_quiz",
                                },
                            }
                        ]
                    }
                if method == "GET" and "/v1/certificates?" in url:
                    return 200, {
                        "data": [
                            {
                                "id": "CERT1",
                                "attributes": {
                                    "certificateType": "DISTRIBUTION",
                                    "expirationDate": "2029-01-01T00:00:00Z",
                                },
                            }
                        ]
                    }
                if method == "GET" and "/v1/profiles?" in url:
                    return 200, {
                        "data": [
                            {
                                "id": "PROF1",
                                "attributes": {
                                    "name": "pocket_quiz AppStore",
                                    "uuid": "U1",
                                    "profileState": "ACTIVE",
                                    "profileContent": "UFJPRklMRQ==",
                                },
                                "relationships": {
                                    "bundleId": {"data": {"id": "BID1"}},
                                    "certificates": {"data": [{"id": "CERT1"}]},
                                },
                            }
                        ]
                    }
                raise AssertionError(f"Unexpected ASC call: {method} {url}")

            out = io.StringIO()
            rc = run_cli(
                [
                    "phase1",
                    "--spec",
                    str(spec_path),
                    "--project-dir",
                    str(project_dir),
                    "--build-initial-aab",
                    "--format",
                    "json",
                ],
                out=out,
                env={
                    "APP_STORE_CONNECT_KEY_ID": "KEY1",
                    "APP_STORE_CONNECT_ISSUER_ID": "ISS1",
                    "APP_STORE_CONNECT_PRIVATE_KEY": "-----BEGIN PRIVATE KEY-----\nFAKE\n-----END PRIVATE KEY-----",
                },
                runner=fake_runner,
                asc_client_factory=lambda k, i, p: AppStoreConnectClient(
                    k,
                    i,
                    p,
                    http_requester=fake_asc_http,
                    binary_runner=lambda c, b: (0, fake_der, b""),
                    now_fn=lambda: datetime(2026, 1, 1, tzinfo=timezone.utc),
                ),
            )
            self.assertEqual(rc, 0, msg=out.getvalue())
            self.assertTrue((project_dir / "dist/initial_setup/pocket_quiz-initial.aab").exists())
            manifest = json.loads(
                (project_dir / "dist/initial_setup/manifest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(manifest["initial_aab_path"], "dist/initial_setup/pocket_quiz-initial.aab")
            self.assertTrue(manifest["initial_aab_exists"])
            self.assertEqual(synced_secrets["APPLE_PROVISIONING_PROFILE_BASE64"], "UFJPRklMRQ==")
            self.assertEqual(synced_secrets["APP_STORE_CONNECT_KEY_ID"], "KEY1")

    def test_invalid_spec_returns_exit_code_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_spec = Path(tmp) / "bad.json"
            bad_spec.write_text(json.dumps({"app_name": ""}), encoding="utf-8")
            out = io.StringIO()
            err = io.StringIO()
            rc = run_cli(["phase1", "--spec", str(bad_spec), "--skip-remote"], out=out, err=err)
            self.assertEqual(rc, 2)
            self.assertIn("Invalid AppSpec", err.getvalue())


if __name__ == "__main__":
    unittest.main()

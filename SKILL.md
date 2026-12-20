---
name: flutter-app-factory
description: Bootstrap a new Flutter app for iOS and Android store delivery with 3-tier branch CI/CD (PR validate, main test delivery with initial AAB assets, production store release). Use when spinning up a new Flutter app repository or standardizing release setup.
---

# Flutter app factory

Run the bundled Python 3 stdlib CLI in `tools/app_factory/` (`PYTHONPATH=<skill-dir> python3 -m tools.app_factory`) to bootstrap any Flutter project in three phases. Replace `<skill-dir>` with the directory containing this `SKILL.md`.

## Prerequisites (account-level, once per developer account)

Export these environment variables when running remote API steps:

- `APP_STORE_CONNECT_KEY_ID`, `APP_STORE_CONNECT_ISSUER_ID`, `APP_STORE_CONNECT_PRIVATE_KEY`
- `APPLE_CERTIFICATE_BASE64`, `APPLE_CERTIFICATE_PASSWORD`
- `GOOGLE_PLAY_SERVICE_ACCOUNT_JSON`
- `STORE_PASSWORD` (and optional `KEY_PASSWORD`) for Android upload keystore generation
- `ADMOB_ACCESS_TOKEN` (only when pulling AdMob IDs via API in Phase 3)

Reuse a single account-level Apple Distribution certificate across apps. Do not create a new certificate per app.

## Phase 1: bootstrap project, signing, CI, and initial assets

1. Generate the spec file in the target Flutter project.

	```bash
	PYTHONPATH=<skill-dir> python3 -m tools.app_factory init-spec \
	  --output app_factory.json \
	  --app-name my_app \
	  --display-name "My App" \
	  --package-name com.example.myapp \
	  --bundle-id com.example.myapp \
	  --github-repo owner/my_app \
	  --testers-google-group testers@googlegroups.com
	```

2. Preview actions with `--dry-run`, then execute Phase 1.

	```bash
	PYTHONPATH=<skill-dir> python3 -m tools.app_factory phase1 \
	  --spec app_factory.json \
	  --project-dir . \
	  --generate-keystore \
	  --build-initial-aab
	```

	Pass `--skip-remote` to run offline without App Store Connect API or GitHub CLI calls.

3. Verify the generated files before handing off to Phase 2.

	```bash
	PYTHONPATH=<skill-dir> python3 -m tools.app_factory verify --project-dir . --spec app_factory.json
	```

Phase 1 creates the 3-tier `.github/workflows/flutter_ci.yml`, `ios/Podfile` (iOS 15.0 minimum on all pods), iOS and Android Fastlane files, `lib/core/constants/ad_constants.dart`, `ios/Runner/Info.plist` export compliance and `SKAdNetworkItems`, Android keystore, Apple Bundle ID and App Store profile, GitHub repo/branch/secrets, the initial signed AAB, and `dist/initial_setup/checklist.md`.

## Phase 2: one-time manual store console setup

Open `dist/initial_setup/checklist.md` and complete the four console actions that official APIs do not expose:

1. Create the app in Google Play Console and upload the initial AAB once (`dist/initial_setup/<app>-initial.aab` or the `initial-app-release.aab` artifact from the first `main` CI run).
2. Create the new app record in App Store Connect using the Bundle ID registered in Phase 1.
3. Create the Android and iOS apps and rewarded ad units in Google AdMob Console.
4. Register the closed testing link in Testers Community (unless using the paid TC Partner API).

## Phase 3: wire AdMob IDs and activate delivery

1. Wire AdMob IDs from the AdMob v1 read API or explicit flags.

	```bash
	# Option A: fetch from AdMob API v1
	PYTHONPATH=<skill-dir> python3 -m tools.app_factory phase3-admob \
	  --spec app_factory.json \
	  --project-dir . \
	  --publisher-id pub-XXXXXXXXXXXXXXXX

	# Option B: pass IDs explicitly
	PYTHONPATH=<skill-dir> python3 -m tools.app_factory phase3-admob \
	  --spec app_factory.json \
	  --project-dir . \
	  --android-app-id "ca-app-pub-..." \
	  --android-rewarded-id "ca-app-pub-..." \
	  --ios-app-id "ca-app-pub-..." \
	  --ios-rewarded-id "ca-app-pub-..."
	```

2. Run `PYTHONPATH=<skill-dir> python3 -m tools.app_factory verify --project-dir . --spec app_factory.json` and `flutter test`.
3. Open a PR to `main` (runs `validate` only).
4. Merge to `main` to deploy with `USE_TEST_ADS=true` to Google Play closed testing (`alpha`) and TestFlight, and publish `initial-app-release.aab` and `app-testflight.ipa` artifacts.
5. After closed testing and TestFlight verification pass, merge `main` into `production` to deploy with `USE_TEST_ADS=false` to Google Play production, App Store Connect production, and GitHub Releases.

## Verification

Run the toolkit test suite from `<skill-dir>` after any edit:

```bash
python3 -W error -m unittest discover -s tools/app_factory/tests -v
```

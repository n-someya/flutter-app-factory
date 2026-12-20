# flutter-app-factory

Agent skill and zero-dependency Python 3 CLI for bootstrapping Flutter apps with 3-tier branch store delivery.

## What it provides

- **3-tier branch CI/CD** (`flutter_ci.yml`).
  - Pull requests to `main` or `production` run format, analyze, and unit tests.
  - Merges to `main` build with `USE_TEST_ADS=true`, upload `initial-app-release.aab` for first-time Play Console registration, and deploy to Google Play closed testing (`alpha`) and TestFlight (`xcode-27`).
  - Merges to `production` build with `USE_TEST_ADS=false` and deploy to Google Play production, App Store Connect production, and GitHub Releases.
- **Idempotent bootstrap CLI** (`tools/app_factory/`).
  - Registers Apple Bundle IDs and App Store provisioning profiles via App Store Connect API (`ES256` JWT using `openssl`, reusing the account's existing Apple Distribution certificate).
  - Generates Android upload keystores (`keytool`) and `android/key.properties`.
  - Scaffolds iOS `Podfile` (enforcing iOS 15.0 on all pods for Xcode 27), iOS and Android Fastlane lanes, `ad_constants.dart`, `Info.plist` export compliance and `SKAdNetworkItems`, and the Phase 2 manual console checklist.
  - Creates GitHub repositories, the `production` branch, and GitHub Actions secrets via `gh`.
  - Wires AdMob IDs from the AdMob API v1 read endpoint or explicit CLI flags.

## Install as a global agent skill

Clone the repository and symlink it into `~/.agents/skills/`:

```bash
git clone https://github.com/n-someya/flutter-app-factory.git ~/work/n-someya/flutter-app-factory
mkdir -p ~/.agents/skills
ln -s ~/work/n-someya/flutter-app-factory ~/.agents/skills/flutter-app-factory
```

See [SKILL.md](SKILL.md) for the full 3-phase workflow.

## Verify locally

```bash
python3 -W error -m unittest discover -s tools/app_factory/tests -v
```

## License

MIT. See [LICENSE](LICENSE).

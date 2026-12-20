"""Idempotent Flutter project scaffolder, plist/XML patcher, and verifier."""

from __future__ import annotations

import json
from pathlib import Path
import plistlib
import re
from typing import Any, Optional
import xml.etree.ElementTree as ET

from .models import AppSpec, BootstrapReport, StepResult, StepStatus, atomic_write_text


GOOGLE_TEST_ANDROID_APP_ID = "ca-app-pub-3940256099942544~3347511713"
GOOGLE_TEST_ANDROID_REWARDED_ID = "ca-app-pub-3940256099942544/5224354917"
GOOGLE_TEST_IOS_APP_ID = "ca-app-pub-3940256099942544~1458002511"
GOOGLE_TEST_IOS_REWARDED_ID = "ca-app-pub-3940256099942544/1712485313"
GOOGLE_SKADNETWORK_ID = "cstr6suwn9.skadnetwork"

ANDROID_NS = "http://schemas.android.com/apk/res/android"
ADMOB_MANIFEST_META_NAME = "com.google.android.gms.ads.APPLICATION_ID"

REQUIRED_SCAFFOLD_FILES = (
    ".github/workflows/flutter_ci.yml",
    "ios/Podfile",
    "ios/Flutter/Debug.xcconfig",
    "ios/Flutter/Release.xcconfig",
    "ios/Gemfile",
    "ios/fastlane/Appfile",
    "ios/fastlane/Fastfile",
    "android/Gemfile",
    "android/fastlane/Appfile",
    "android/fastlane/Fastfile",
    "lib/core/constants/ad_constants.dart",
    "dist/initial_setup/checklist.md",
    "dist/initial_setup/manifest.json",
)


def render_flutter_ci_yml(spec: AppSpec) -> str:
    """Render the 3-tier Flutter CI/CD workflow (PR validate, main test, production release)."""
    return f"""name: Flutter CI/CD

on:
  pull_request:
    branches: ["main", "production"]
  push:
    branches: ["main", "production"]

env:
  FLUTTER_VERSION: "{spec.flutter_version}"
  PLAY_TEST_TRACK: "{spec.play_test_track}"

jobs:
  validate:
    name: Validate (Format, Analyze, Test)
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4

      - name: Setup Java
        uses: actions/setup-java@v4
        with:
          distribution: "temurin"
          java-version: "17"

      - name: Setup Flutter
        uses: subosito/flutter-action@v2
        with:
          flutter-version: ${{{{ env.FLUTTER_VERSION }}}}
          channel: "stable"
          cache: true

      - name: Install dependencies
        run: flutter pub get

      - name: Verify formatting
        run: dart format --output=none --set-exit-if-changed .

      - name: Analyze project source
        run: flutter analyze

      - name: Run tests
        run: flutter test

  deploy-android-main:
    name: Build Initial AAB & Deploy Play Closed Test (main)
    needs: validate
    if: github.event_name == 'push' && github.ref == 'refs/heads/main'
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4

      - name: Setup Java
        uses: actions/setup-java@v4
        with:
          distribution: "temurin"
          java-version: "17"

      - name: Setup Flutter
        uses: subosito/flutter-action@v2
        with:
          flutter-version: ${{{{ env.FLUTTER_VERSION }}}}
          channel: "stable"
          cache: true

      - name: Setup Ruby for Android Fastlane
        uses: ruby/setup-ruby@v1
        with:
          ruby-version: "3.3"
          working-directory: "android"

      - name: Decode Keystore and Generate key.properties
        env:
          KEYSTORE_BASE64: ${{{{ secrets.KEYSTORE_BASE64 }}}}
          STORE_PASSWORD: ${{{{ secrets.STORE_PASSWORD }}}}
          KEY_PASSWORD: ${{{{ secrets.KEY_PASSWORD }}}}
          KEY_ALIAS: ${{{{ secrets.KEY_ALIAS || '{spec.android_key_alias}' }}}}
        run: |
          set -euo pipefail
          printf '%s' "$KEYSTORE_BASE64" | tr -d '\\r\\n ' | base64 --decode > android/app/upload-keystore.jks
          cat <<EOF > android/key.properties
          storePassword=$STORE_PASSWORD
          keyPassword=$KEY_PASSWORD
          keyAlias=$KEY_ALIAS
          storeFile=upload-keystore.jks
          EOF

      - name: Build Android App Bundle (Test Ads)
        env:
          GRADLE_OPTS: "-Dorg.gradle.jvmargs=-Xmx4G -XX:MaxMetaspaceSize=1G -Dorg.gradle.vfs.watch=false"
        run: |
          flutter pub get
          flutter build appbundle --release --build-number=${{{{ github.run_number }}}} --dart-define=USE_TEST_ADS=true

      - name: Upload Initial AAB Artifact
        uses: actions/upload-artifact@v4
        with:
          name: app-main-initial.aab
          path: build/app/outputs/bundle/release/app-release.aab
          retention-days: 14

      - name: Check Google Play Service Account Secret
        id: check_play_secret
        env:
          PLAY_JSON: ${{{{ secrets.GOOGLE_PLAY_SERVICE_ACCOUNT_JSON }}}}
        run: |
          if [ -n "$PLAY_JSON" ]; then
            echo "has_secret=true" >> "$GITHUB_OUTPUT"
          else
            echo "has_secret=false" >> "$GITHUB_OUTPUT"
          fi

      - name: Deploy to Google Play Closed Test
        if: steps.check_play_secret.outputs.has_secret == 'true'
        working-directory: android
        env:
          GOOGLE_PLAY_SERVICE_ACCOUNT_JSON: ${{{{ secrets.GOOGLE_PLAY_SERVICE_ACCOUNT_JSON }}}}
          PLAY_TEST_TRACK: ${{{{ env.PLAY_TEST_TRACK }}}}
        run: |
          set -euo pipefail
          printf '%s' "$GOOGLE_PLAY_SERVICE_ACCOUNT_JSON" > "$RUNNER_TEMP/play-service-account.json"
          export GOOGLE_PLAY_SERVICE_ACCOUNT_JSON_PATH="$RUNNER_TEMP/play-service-account.json"
          bundle config set --local path vendor/bundle
          bundle install --jobs 4 --retry 3
          bundle exec fastlane beta

  deploy-ios-main:
    name: Deploy to TestFlight (main)
    needs: validate
    if: github.event_name == 'push' && github.ref == 'refs/heads/main'
    runs-on: macos-latest
    steps:
      - uses: actions/checkout@v4

      - name: Setup Flutter
        uses: subosito/flutter-action@v2
        with:
          flutter-version: ${{{{ env.FLUTTER_VERSION }}}}
          channel: "stable"
          cache: true

      - name: Setup Ruby for iOS Fastlane
        uses: ruby/setup-ruby@v1
        with:
          ruby-version: "3.3"
          working-directory: "ios"

      - name: Check Apple Secrets
        id: check_secrets
        env:
          CERT_BASE64: ${{{{ secrets.APPLE_CERTIFICATE_BASE64 }}}}
          PROFILE_BASE64: ${{{{ secrets.APPLE_PROVISIONING_PROFILE_BASE64 }}}}
          KEY_ID: ${{{{ secrets.APP_STORE_CONNECT_KEY_ID }}}}
          ISSUER_ID: ${{{{ secrets.APP_STORE_CONNECT_ISSUER_ID }}}}
          PRIVATE_KEY: ${{{{ secrets.APP_STORE_CONNECT_PRIVATE_KEY }}}}
        run: |
          if [ -n "$CERT_BASE64" ] && [ -n "$PROFILE_BASE64" ] && [ -n "$KEY_ID" ] && [ -n "$ISSUER_ID" ] && [ -n "$PRIVATE_KEY" ]; then
            echo "has_secrets=true" >> "$GITHUB_OUTPUT"
          else
            echo "has_secrets=false" >> "$GITHUB_OUTPUT"
          fi

      - name: Install Apple Certificate and Provisioning Profile
        if: steps.check_secrets.outputs.has_secrets == 'true'
        env:
          BUILD_CERTIFICATE_BASE64: ${{{{ secrets.APPLE_CERTIFICATE_BASE64 }}}}
          P12_PASSWORD: ${{{{ secrets.APPLE_CERTIFICATE_PASSWORD }}}}
          BUILD_PROVISION_PROFILE_BASE64: ${{{{ secrets.APPLE_PROVISIONING_PROFILE_BASE64 }}}}
          KEYCHAIN_PASSWORD: ${{{{ secrets.KEYCHAIN_PASSWORD || 'temporal-keychain-pass-1234' }}}}
        run: |
          set -euo pipefail
          KEYCHAIN_PATH="$RUNNER_TEMP/build.keychain-db"
          security create-keychain -p "$KEYCHAIN_PASSWORD" "$KEYCHAIN_PATH"
          security set-keychain-settings -lut 21600 "$KEYCHAIN_PATH"
          security unlock-keychain -p "$KEYCHAIN_PASSWORD" "$KEYCHAIN_PATH"

          CERTIFICATE_PATH="$RUNNER_TEMP/build_certificate.p12"
          printf '%s' "$BUILD_CERTIFICATE_BASE64" | tr -d '\\r\\n ' | base64 --decode > "$CERTIFICATE_PATH"
          security import "$CERTIFICATE_PATH" -P "$P12_PASSWORD" -A -t cert -f pkcs12 -k "$KEYCHAIN_PATH"
          security set-key-partition-list -S apple-tool:,apple: -s -k "$KEYCHAIN_PASSWORD" "$KEYCHAIN_PATH"
          security list-keychains -d user -s "$KEYCHAIN_PATH" $(security list-keychains -d user | tr -d '"')
          security default-keychain -d user -s "$KEYCHAIN_PATH"

          CODE_SIGN_IDENTITY=$(security find-identity -v -p codesigning "$KEYCHAIN_PATH" | sed -n 's/.*"\\(.*Distribution.*\\)".*/\\1/p' | head -n 1 || true)
          if [ -z "$CODE_SIGN_IDENTITY" ]; then
            CODE_SIGN_IDENTITY="Apple Distribution"
          fi

          TEMP_PROFILE_PATH="$RUNNER_TEMP/temp.mobileprovision"
          printf '%s' "$BUILD_PROVISION_PROFILE_BASE64" | tr -d '\\r\\n ' | base64 --decode > "$TEMP_PROFILE_PATH"
          PROFILE_PLIST="$RUNNER_TEMP/profile.plist"
          security cms -D -i "$TEMP_PROFILE_PATH" > "$PROFILE_PLIST"

          PROFILE_UUID=$(/usr/libexec/PlistBuddy -c 'Print :UUID' "$PROFILE_PLIST")
          PROFILE_NAME=$(/usr/libexec/PlistBuddy -c 'Print :Name' "$PROFILE_PLIST")
          TEAM_ID=$(/usr/libexec/PlistBuddy -c 'Print :TeamIdentifier:0' "$PROFILE_PLIST")

          mkdir -p "$HOME/Library/MobileDevice/Provisioning Profiles"
          cp "$TEMP_PROFILE_PATH" "$HOME/Library/MobileDevice/Provisioning Profiles/${{PROFILE_UUID}}.mobileprovision"

          echo "APPLE_TEAM_ID=$TEAM_ID" >> "$GITHUB_ENV"
          echo "APPLE_PROFILE_NAME=$PROFILE_NAME" >> "$GITHUB_ENV"
          echo "APPLE_CODE_SIGN_IDENTITY=$CODE_SIGN_IDENTITY" >> "$GITHUB_ENV"

          cat <<EOF > "$RUNNER_TEMP/ExportOptions.plist"
          <?xml version="1.0" encoding="UTF-8"?>
          <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
          <plist version="1.0">
          <dict>
            <key>method</key>
            <string>app-store-connect</string>
            <key>signingStyle</key>
            <string>manual</string>
            <key>teamID</key>
            <string>${{TEAM_ID}}</string>
            <key>signingCertificate</key>
            <string>${{CODE_SIGN_IDENTITY}}</string>
            <key>provisioningProfiles</key>
            <dict>
              <key>{spec.bundle_id}</key>
              <string>${{PROFILE_NAME}}</string>
            </dict>
            <key>stripSwiftSymbols</key>
            <true/>
            <key>uploadSymbols</key>
            <true/>
          </dict>
          </plist>
          EOF

      - name: Configure Signing and Build iOS IPA (Test Ads)
        if: steps.check_secrets.outputs.has_secrets == 'true'
        run: |
          flutter pub get
          cd ios
          bundle config set --local path vendor/bundle
          bundle install --jobs 4 --retry 3
          bundle exec fastlane configure_signing
          cd ..
          flutter build ipa --release --build-number=${{{{ github.run_number }}}} --dart-define=USE_TEST_ADS=true --export-options-plist="$RUNNER_TEMP/ExportOptions.plist"
          cp build/ios/ipa/*.ipa app-testflight.ipa

      - name: Upload to TestFlight
        if: steps.check_secrets.outputs.has_secrets == 'true'
        working-directory: ios
        env:
          APP_STORE_CONNECT_KEY_ID: ${{{{ secrets.APP_STORE_CONNECT_KEY_ID }}}}
          APP_STORE_CONNECT_ISSUER_ID: ${{{{ secrets.APP_STORE_CONNECT_ISSUER_ID }}}}
          APP_STORE_CONNECT_PRIVATE_KEY: ${{{{ secrets.APP_STORE_CONNECT_PRIVATE_KEY }}}}
        run: bundle exec fastlane beta

      - name: Upload TestFlight IPA Artifact
        if: steps.check_secrets.outputs.has_secrets == 'true'
        uses: actions/upload-artifact@v4
        with:
          name: app-testflight.ipa
          path: app-testflight.ipa
          retention-days: 7

      - name: Clean up Keychain
        if: always() && steps.check_secrets.outputs.has_secrets == 'true'
        run: security delete-keychain "$RUNNER_TEMP/build.keychain-db" || true

  deploy-android-production:
    name: Deploy to Google Play Production (production)
    needs: validate
    if: github.event_name == 'push' && github.ref == 'refs/heads/production'
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4

      - name: Setup Java
        uses: actions/setup-java@v4
        with:
          distribution: "temurin"
          java-version: "17"

      - name: Setup Flutter
        uses: subosito/flutter-action@v2
        with:
          flutter-version: ${{{{ env.FLUTTER_VERSION }}}}
          channel: "stable"
          cache: true

      - name: Setup Ruby for Android Fastlane
        uses: ruby/setup-ruby@v1
        with:
          ruby-version: "3.3"
          working-directory: "android"

      - name: Decode Keystore and Generate key.properties
        env:
          KEYSTORE_BASE64: ${{{{ secrets.KEYSTORE_BASE64 }}}}
          STORE_PASSWORD: ${{{{ secrets.STORE_PASSWORD }}}}
          KEY_PASSWORD: ${{{{ secrets.KEY_PASSWORD }}}}
          KEY_ALIAS: ${{{{ secrets.KEY_ALIAS || '{spec.android_key_alias}' }}}}
        run: |
          set -euo pipefail
          printf '%s' "$KEYSTORE_BASE64" | tr -d '\\r\\n ' | base64 --decode > android/app/upload-keystore.jks
          cat <<EOF > android/key.properties
          storePassword=$STORE_PASSWORD
          keyPassword=$KEY_PASSWORD
          keyAlias=$KEY_ALIAS
          storeFile=upload-keystore.jks
          EOF

      - name: Build Production Android App Bundle
        env:
          GRADLE_OPTS: "-Dorg.gradle.jvmargs=-Xmx4G -XX:MaxMetaspaceSize=1G -Dorg.gradle.vfs.watch=false"
        run: |
          flutter pub get
          flutter build appbundle --release --build-number=${{{{ github.run_number }}}} --dart-define=USE_TEST_ADS=false

      - name: Upload Production AAB Artifact
        uses: actions/upload-artifact@v4
        with:
          name: app-release.aab
          path: build/app/outputs/bundle/release/app-release.aab
          retention-days: 14

      - name: Deploy to Google Play Production
        working-directory: android
        env:
          GOOGLE_PLAY_SERVICE_ACCOUNT_JSON: ${{{{ secrets.GOOGLE_PLAY_SERVICE_ACCOUNT_JSON }}}}
        run: |
          set -euo pipefail
          printf '%s' "$GOOGLE_PLAY_SERVICE_ACCOUNT_JSON" > "$RUNNER_TEMP/play-service-account.json"
          export GOOGLE_PLAY_SERVICE_ACCOUNT_JSON_PATH="$RUNNER_TEMP/play-service-account.json"
          bundle config set --local path vendor/bundle
          bundle install --jobs 4 --retry 3
          bundle exec fastlane release

  deploy-ios-production:
    name: Deploy to App Store Production (production)
    needs: validate
    if: github.event_name == 'push' && github.ref == 'refs/heads/production'
    runs-on: macos-latest
    steps:
      - uses: actions/checkout@v4

      - name: Setup Flutter
        uses: subosito/flutter-action@v2
        with:
          flutter-version: ${{{{ env.FLUTTER_VERSION }}}}
          channel: "stable"
          cache: true

      - name: Setup Ruby for iOS Fastlane
        uses: ruby/setup-ruby@v1
        with:
          ruby-version: "3.3"
          working-directory: "ios"

      - name: Install Apple Certificate and Provisioning Profile
        env:
          BUILD_CERTIFICATE_BASE64: ${{{{ secrets.APPLE_CERTIFICATE_BASE64 }}}}
          P12_PASSWORD: ${{{{ secrets.APPLE_CERTIFICATE_PASSWORD }}}}
          BUILD_PROVISION_PROFILE_BASE64: ${{{{ secrets.APPLE_PROVISIONING_PROFILE_BASE64 }}}}
          KEYCHAIN_PASSWORD: ${{{{ secrets.KEYCHAIN_PASSWORD || 'temporal-keychain-pass-1234' }}}}
        run: |
          set -euo pipefail
          KEYCHAIN_PATH="$RUNNER_TEMP/build.keychain-db"
          security create-keychain -p "$KEYCHAIN_PASSWORD" "$KEYCHAIN_PATH"
          security set-keychain-settings -lut 21600 "$KEYCHAIN_PATH"
          security unlock-keychain -p "$KEYCHAIN_PASSWORD" "$KEYCHAIN_PATH"

          CERTIFICATE_PATH="$RUNNER_TEMP/build_certificate.p12"
          printf '%s' "$BUILD_CERTIFICATE_BASE64" | tr -d '\\r\\n ' | base64 --decode > "$CERTIFICATE_PATH"
          security import "$CERTIFICATE_PATH" -P "$P12_PASSWORD" -A -t cert -f pkcs12 -k "$KEYCHAIN_PATH"
          security set-key-partition-list -S apple-tool:,apple: -s -k "$KEYCHAIN_PASSWORD" "$KEYCHAIN_PATH"
          security list-keychains -d user -s "$KEYCHAIN_PATH" $(security list-keychains -d user | tr -d '"')
          security default-keychain -d user -s "$KEYCHAIN_PATH"

          CODE_SIGN_IDENTITY=$(security find-identity -v -p codesigning "$KEYCHAIN_PATH" | sed -n 's/.*"\\(.*Distribution.*\\)".*/\\1/p' | head -n 1 || true)
          if [ -z "$CODE_SIGN_IDENTITY" ]; then
            CODE_SIGN_IDENTITY="Apple Distribution"
          fi

          TEMP_PROFILE_PATH="$RUNNER_TEMP/temp.mobileprovision"
          printf '%s' "$BUILD_PROVISION_PROFILE_BASE64" | tr -d '\\r\\n ' | base64 --decode > "$TEMP_PROFILE_PATH"
          PROFILE_PLIST="$RUNNER_TEMP/profile.plist"
          security cms -D -i "$TEMP_PROFILE_PATH" > "$PROFILE_PLIST"

          PROFILE_UUID=$(/usr/libexec/PlistBuddy -c 'Print :UUID' "$PROFILE_PLIST")
          PROFILE_NAME=$(/usr/libexec/PlistBuddy -c 'Print :Name' "$PROFILE_PLIST")
          TEAM_ID=$(/usr/libexec/PlistBuddy -c 'Print :TeamIdentifier:0' "$PROFILE_PLIST")

          mkdir -p "$HOME/Library/MobileDevice/Provisioning Profiles"
          cp "$TEMP_PROFILE_PATH" "$HOME/Library/MobileDevice/Provisioning Profiles/${{PROFILE_UUID}}.mobileprovision"

          echo "APPLE_TEAM_ID=$TEAM_ID" >> "$GITHUB_ENV"
          echo "APPLE_PROFILE_NAME=$PROFILE_NAME" >> "$GITHUB_ENV"
          echo "APPLE_CODE_SIGN_IDENTITY=$CODE_SIGN_IDENTITY" >> "$GITHUB_ENV"

          cat <<EOF > "$RUNNER_TEMP/ExportOptions.plist"
          <?xml version="1.0" encoding="UTF-8"?>
          <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
          <plist version="1.0">
          <dict>
            <key>method</key>
            <string>app-store-connect</string>
            <key>signingStyle</key>
            <string>manual</string>
            <key>teamID</key>
            <string>${{TEAM_ID}}</string>
            <key>signingCertificate</key>
            <string>${{CODE_SIGN_IDENTITY}}</string>
            <key>provisioningProfiles</key>
            <dict>
              <key>{spec.bundle_id}</key>
              <string>${{PROFILE_NAME}}</string>
            </dict>
            <key>stripSwiftSymbols</key>
            <true/>
            <key>uploadSymbols</key>
            <true/>
          </dict>
          </plist>
          EOF

      - name: Configure Signing and Build Production iOS IPA
        run: |
          flutter pub get
          cd ios
          bundle config set --local path vendor/bundle
          bundle install --jobs 4 --retry 3
          bundle exec fastlane configure_signing
          cd ..
          flutter build ipa --release --build-number=${{{{ github.run_number }}}} --dart-define=USE_TEST_ADS=false --export-options-plist="$RUNNER_TEMP/ExportOptions.plist"
          cp build/ios/ipa/*.ipa app-release.ipa

      - name: Upload to App Store Connect
        working-directory: ios
        env:
          APP_STORE_CONNECT_KEY_ID: ${{{{ secrets.APP_STORE_CONNECT_KEY_ID }}}}
          APP_STORE_CONNECT_ISSUER_ID: ${{{{ secrets.APP_STORE_CONNECT_ISSUER_ID }}}}
          APP_STORE_CONNECT_PRIVATE_KEY: ${{{{ secrets.APP_STORE_CONNECT_PRIVATE_KEY }}}}
        run: bundle exec fastlane release

      - name: Upload Production IPA Artifact
        uses: actions/upload-artifact@v4
        with:
          name: app-release.ipa
          path: app-release.ipa
          retention-days: 14

      - name: Clean up Keychain
        if: always()
        run: security delete-keychain "$RUNNER_TEMP/build.keychain-db" || true

  release:
    name: Create GitHub Release (production)
    needs: [deploy-android-production, deploy-ios-production]
    if: github.event_name == 'push' && github.ref == 'refs/heads/production'
    runs-on: ubuntu-latest
    permissions:
      contents: write
    steps:
      - uses: actions/checkout@v4

      - name: Download AAB
        uses: actions/download-artifact@v4
        with:
          name: app-release.aab
          path: output

      - name: Download IPA
        uses: actions/download-artifact@v4
        with:
          name: app-release.ipa
          path: output

      - name: Generate Release Tag
        id: generate_tag
        run: echo "tag=v1.0.${{{{ github.run_number }}}}" >> "$GITHUB_OUTPUT"

      - name: Create Release
        uses: softprops/action-gh-release@v2
        with:
          tag_name: ${{{{ steps.generate_tag.outputs.tag }}}}
          name: Release ${{{{ steps.generate_tag.outputs.tag }}}}
          files: |
            output/app-release.aab
            output/app-release.ipa
          generate_release_notes: true
"""


def render_ios_podfile(spec: AppSpec) -> str:
    """Render ios/Podfile enforcing minimum deployment target >= 15.0 on all pods."""
    target = spec.ios_deployment_target
    target_float = float(target)
    return f"""# Define a global platform for your project
platform :ios, '{target}'

ENV['COCOAPODS_DISABLE_STATS'] = 'true'

project 'Runner', {{
  'Debug' => :debug,
  'Profile' => :release,
  'Release' => :release,
}}

def flutter_root
  generated_xcode_build_settings_path = File.expand_path(File.join('..', 'Flutter', 'Generated.xcconfig'), __FILE__)
  unless File.exist?(generated_xcode_build_settings_path)
    raise "#{{generated_xcode_build_settings_path}} must exist. Run flutter pub get first."
  end

  File.foreach(generated_xcode_build_settings_path) do |line|
    matches = line.match(/FLUTTER_ROOT\\=(.*)/)
    return matches[1].strip if matches
  end
  raise "FLUTTER_ROOT not found in #{{generated_xcode_build_settings_path}}."
end

require File.expand_path(File.join('packages', 'flutter_tools', 'bin', 'podhelper'), flutter_root)

flutter_ios_podfile_setup

target 'Runner' do
  use_frameworks!

  flutter_install_all_ios_pods File.dirname(File.realpath(__FILE__))
  target 'RunnerTests' do
    inherit! :search_paths
  end
end

post_install do |installer|
  installer.pods_project.build_configurations.each do |config|
    if config.build_settings['IPHONEOS_DEPLOYMENT_TARGET'].to_f < {target_float:.1f}
      config.build_settings['IPHONEOS_DEPLOYMENT_TARGET'] = '{target}'
    end
  end
  installer.pods_project.targets.each do |target|
    flutter_additional_ios_build_settings(target)
    target.build_configurations.each do |config|
      if config.build_settings['IPHONEOS_DEPLOYMENT_TARGET'].to_f < {target_float:.1f}
        config.build_settings['IPHONEOS_DEPLOYMENT_TARGET'] = '{target}'
      end
    end
  end
end
"""


def render_ios_debug_xcconfig() -> str:
    return (
        '#include? "Pods/Target Support Files/Pods-Runner/Pods-Runner.debug.xcconfig"\n'
        '#include "Generated.xcconfig"\n'
    )


def render_ios_release_xcconfig() -> str:
    return (
        '#include? "Pods/Target Support Files/Pods-Runner/Pods-Runner.release.xcconfig"\n'
        '#include "Generated.xcconfig"\n'
    )


def render_gemfile() -> str:
    return 'source "https://rubygems.org"\n\ngem "fastlane"\n'


def render_ios_appfile(spec: AppSpec) -> str:
    return (
        f'app_identifier("{spec.bundle_id}")\n\n'
        'apple_id(ENV["APPLE_ID"]) if ENV["APPLE_ID"]\n'
        'team_id(ENV["APPLE_TEAM_ID"]) if ENV["APPLE_TEAM_ID"]\n'
        'itc_team_id(ENV["ITC_TEAM_ID"]) if ENV["ITC_TEAM_ID"]\n'
    )


def render_ios_fastfile() -> str:
    return """default_platform(:ios)

def load_asc_api_key
  key_id = ENV["APP_STORE_CONNECT_KEY_ID"]
  issuer_id = ENV["APP_STORE_CONNECT_ISSUER_ID"]
  private_key = ENV["APP_STORE_CONNECT_PRIVATE_KEY"]

  if key_id.to_s.strip.empty? || issuer_id.to_s.strip.empty? || private_key.to_s.strip.empty?
    UI.user_error!("Missing App Store Connect API credentials.")
  end

  cleaned_key = private_key.strip
  is_base64 = !cleaned_key.include?("BEGIN PRIVATE KEY")
  cleaned_key = cleaned_key.gsub('\\n', "\\n") unless is_base64

  app_store_connect_api_key(
    key_id: key_id.strip,
    issuer_id: issuer_id.strip,
    key_content: cleaned_key,
    is_key_content_base64: is_base64,
    in_house: false
  )
end

def resolve_ipa_path(options)
  options[:ipa_path] ||
    Dir[File.expand_path("../../build/ios/ipa/*.ipa", __dir__)].first ||
    File.expand_path("../../app-release.ipa", __dir__)
end

platform :ios do
  desc "Configure manual code signing for CI Release builds"
  lane :configure_signing do |options|
    team_id = options[:team_id] || ENV["APPLE_TEAM_ID"]
    profile_name = options[:profile_name] || ENV["APPLE_PROFILE_NAME"]
    code_sign_identity = options[:code_sign_identity] || ENV["APPLE_CODE_SIGN_IDENTITY"] || "Apple Distribution"

    UI.user_error!("Missing APPLE_TEAM_ID") if team_id.to_s.strip.empty?
    UI.user_error!("Missing APPLE_PROFILE_NAME") if profile_name.to_s.strip.empty?

    xcodeproj_path = File.expand_path("../Runner.xcodeproj", __dir__)
    update_code_signing_settings(
      use_automatic_signing: false,
      path: xcodeproj_path,
      targets: ["Runner"],
      build_configurations: ["Release"],
      team_id: team_id.strip,
      profile_name: profile_name.strip,
      code_sign_identity: code_sign_identity.strip
    )
  end

  desc "Push a new beta build to TestFlight"
  lane :beta do |options|
    ipa_path = resolve_ipa_path(options)
    UI.user_error!("IPA file not found at #{ipa_path}") unless File.exist?(ipa_path)

    upload_to_testflight(
      api_key: load_asc_api_key,
      ipa: ipa_path,
      skip_waiting_for_build_processing: true
    )
  end

  desc "Push a new release build to App Store Connect"
  lane :release do |options|
    ipa_path = resolve_ipa_path(options)
    UI.user_error!("IPA file not found at #{ipa_path}") unless File.exist?(ipa_path)

    upload_to_app_store(
      api_key: load_asc_api_key,
      ipa: ipa_path,
      skip_screenshots: true,
      skip_metadata: true,
      skip_waiting_for_build_processing: true,
      precheck_include_in_app_purchases: false,
      reject_build_waiting_for_review: false,
      submit_for_review: false
    )
  end
end
"""


def render_android_appfile(spec: AppSpec) -> str:
    return (
        'json_key_file(ENV["GOOGLE_PLAY_SERVICE_ACCOUNT_JSON_PATH"] || "")\n'
        f'package_name("{spec.package_name}")\n'
    )


def render_android_fastfile(spec: AppSpec) -> str:
    return f"""default_platform(:android)

def resolve_aab_path(options)
  options[:aab_path] ||
    File.expand_path("../../build/app/outputs/bundle/release/app-release.aab", __dir__)
end

platform :android do
  desc "Deploy signed AAB to Google Play closed testing track"
  lane :beta do |options|
    aab_path = resolve_aab_path(options)
    UI.user_error!("AAB file not found at #{{aab_path}}") unless File.exist?(aab_path)

    upload_to_play_store(
      track: options[:track] || ENV["PLAY_TEST_TRACK"] || "{spec.play_test_track}",
      aab: aab_path,
      release_status: "completed",
      skip_upload_metadata: true,
      skip_upload_images: true,
      skip_upload_screenshots: true
    )
  end

  desc "Deploy signed AAB to Google Play production track"
  lane :release do |options|
    aab_path = resolve_aab_path(options)
    UI.user_error!("AAB file not found at #{{aab_path}}") unless File.exist?(aab_path)

    upload_to_play_store(
      track: "production",
      aab: aab_path,
      release_status: "completed",
      skip_upload_metadata: true,
      skip_upload_images: true,
      skip_upload_screenshots: true
    )
  end
end
"""


def render_ad_constants_dart(spec: AppSpec) -> str:
    """Render platform-aware AdConstants with USE_TEST_ADS dart-define support."""
    android_app_id = spec.admob_android_app_id or GOOGLE_TEST_ANDROID_APP_ID
    android_rewarded_id = spec.admob_android_rewarded_id or GOOGLE_TEST_ANDROID_REWARDED_ID
    ios_app_id = spec.admob_ios_app_id or GOOGLE_TEST_IOS_APP_ID
    ios_rewarded_id = spec.admob_ios_rewarded_id or GOOGLE_TEST_IOS_REWARDED_ID

    return f"""import 'dart:io' show Platform;
import 'package:flutter/foundation.dart' show kIsWeb;

/// Platform-aware AdMob constants with compile-time USE_TEST_ADS override.
class AdConstants {{
  AdConstants._();

  static const bool useTestAds = bool.fromEnvironment(
    'USE_TEST_ADS',
    defaultValue: false,
  );

  static const String testAndroidAppId = '{GOOGLE_TEST_ANDROID_APP_ID}';
  static const String testAndroidRewardedAdUnitId = '{GOOGLE_TEST_ANDROID_REWARDED_ID}';
  static const String testIosAppId = '{GOOGLE_TEST_IOS_APP_ID}';
  static const String testIosRewardedAdUnitId = '{GOOGLE_TEST_IOS_REWARDED_ID}';

  static const String prodAndroidAppId = '{android_app_id}';
  static const String prodAndroidRewardedAdUnitId = '{android_rewarded_id}';
  static const String prodIosAppId = '{ios_app_id}';
  static const String prodIosRewardedAdUnitId = '{ios_rewarded_id}';

  static String get appId {{
    if (kIsWeb) return '';
    if (Platform.isIOS) {{
      return useTestAds ? testIosAppId : prodIosAppId;
    }}
    return useTestAds ? testAndroidAppId : prodAndroidAppId;
  }}

  static String get rewardedAdUnitId {{
    if (kIsWeb) return '';
    if (Platform.isIOS) {{
      return useTestAds ? testIosRewardedAdUnitId : prodIosRewardedAdUnitId;
    }}
    return useTestAds ? testAndroidRewardedAdUnitId : prodAndroidRewardedAdUnitId;
  }}
}}
"""


def patch_ios_info_plist(plist_path: Path, admob_ios_app_id: str) -> StepStatus:
    """Idempotently patch Info.plist with export compliance, AdMob ID, and SKAdNetwork."""
    if not plist_path.exists():
        return StepStatus.SKIPPED

    original_bytes = plist_path.read_bytes()
    data = plistlib.loads(original_bytes)
    if not isinstance(data, dict):
        raise ValueError(f"{plist_path} root object is not a plist dict")

    effective_app_id = admob_ios_app_id or GOOGLE_TEST_IOS_APP_ID
    changed = False

    if data.get("ITSAppUsesNonExemptEncryption") is not False:
        data["ITSAppUsesNonExemptEncryption"] = False
        changed = True

    if data.get("GADApplicationIdentifier") != effective_app_id:
        data["GADApplicationIdentifier"] = effective_app_id
        changed = True

    sk_items = data.get("SKAdNetworkItems")
    if not isinstance(sk_items, list):
        sk_items = []
        data["SKAdNetworkItems"] = sk_items
        changed = True

    has_google_sk = any(
        isinstance(entry, dict) and entry.get("SKAdNetworkIdentifier") == GOOGLE_SKADNETWORK_ID
        for entry in sk_items
    )
    if not has_google_sk:
        sk_items.append({"SKAdNetworkIdentifier": GOOGLE_SKADNETWORK_ID})
        changed = True

    if not changed:
        return StepStatus.REUSED

    rendered = plistlib.dumps(data, fmt=plistlib.FMT_XML, sort_keys=False).decode("utf-8")
    return atomic_write_text(plist_path, rendered)


def patch_android_manifest(manifest_path: Path, admob_android_app_id: str) -> StepStatus:
    """Idempotently patch AndroidManifest.xml with AdMob APPLICATION_ID meta-data."""
    if not manifest_path.exists():
        return StepStatus.SKIPPED

    ET.register_namespace("android", ANDROID_NS)
    tree = ET.parse(manifest_path)
    root = tree.getroot()
    app_elem = root.find("application")
    if app_elem is None:
        raise ValueError(f"{manifest_path} is missing <application> element")

    name_attr = f"{{{ANDROID_NS}}}name"
    value_attr = f"{{{ANDROID_NS}}}value"
    effective_app_id = admob_android_app_id or GOOGLE_TEST_ANDROID_APP_ID

    existing_meta = None
    for meta in app_elem.findall("meta-data"):
        if meta.attrib.get(name_attr) == ADMOB_MANIFEST_META_NAME:
            existing_meta = meta
            break

    if existing_meta is not None:
        if existing_meta.attrib.get(value_attr) == effective_app_id:
            return StepStatus.REUSED
        existing_meta.attrib[value_attr] = effective_app_id
    else:
        ET.SubElement(
            app_elem,
            "meta-data",
            {
                name_attr: ADMOB_MANIFEST_META_NAME,
                value_attr: effective_app_id,
            },
        )

    ET.indent(tree, space="    ")
    xml_text = ET.tostring(root, encoding="unicode")
    if not xml_text.endswith("\n"):
        xml_text += "\n"
    return atomic_write_text(manifest_path, xml_text)


def render_initial_setup_checklist(spec: AppSpec, initial_aab_rel: str) -> str:
    """Render Phase 2 5-minute manual console registration checklist."""
    google_group = spec.testers_google_group or "<your-testers-group>@googlegroups.com"
    play_optin_url = f"https://play.google.com/apps/testing/{spec.package_name}"
    play_store_url = f"https://play.google.com/store/apps/details?id={spec.package_name}"

    return f"""# Phase 2 Initial Store Registration Checklist ({spec.display_name})

Use the exact copy-paste values below in Google Play Console, App Store Connect, and AdMob.

## Copy-Paste Values

| Field | Value |
| --- | --- |
| App Name | `{spec.app_name}` |
| Display Name | `{spec.display_name}` |
| Android Package Name | `{spec.package_name}` |
| iOS Bundle ID | `{spec.bundle_id}` |
| App Store SKU | `{spec.sku}` |
| Provisioning Profile Name | `{spec.profile_name}` |
| Play Closed Test Track | `{spec.play_test_track}` |
| Initial AAB Path | `{initial_aab_rel}` |
| Testers Google Group | `{google_group}` |
| Testers Community Web Opt-in URL | `{play_optin_url}` |
| Play Store Listing URL | `{play_store_url}` |
| AdMob Android App Name | `{spec.display_name} (Android)` |
| AdMob iOS App Name | `{spec.display_name} (iOS)` |
| AdMob Android Rewarded Unit Name | `{spec.app_name}_rewarded_android` |
| AdMob iOS Rewarded Unit Name | `{spec.app_name}_rewarded_ios` |

## 1. Google Play Console (2 minutes)

1. Create app with display name `{spec.display_name}`.
2. Open Closed testing (`{spec.play_test_track}` track) and upload `{initial_aab_rel}` once manually so the package `{spec.package_name}` is registered for Fastlane API uploads.
3. Under Testers, attach Google Group `{google_group}` and share the opt-in URL `{play_optin_url}` with Testers Community.

## 2. App Store Connect (1 minute)

1. Open Apps -> New App.
2. Select Bundle ID `{spec.bundle_id}`, enter name `{spec.display_name}`, and set SKU `{spec.sku}`.
3. Subsequent builds upload automatically to TestFlight on `main` push and App Store on `production` push.

## 3. AdMob Console (2 minutes)

1. Add Android app `{spec.display_name} (Android)` and create Rewarded unit `{spec.app_name}_rewarded_android`.
2. Add iOS app `{spec.display_name} (iOS)` and create Rewarded unit `{spec.app_name}_rewarded_ios`.
3. Run Phase 3 to wire the generated IDs automatically:

```bash
python3 -m tools.app_factory phase3-admob \\
  --spec app_factory.json \\
  --project-dir . \\
  --android-app-id "<ca-app-pub-...~...>" \\
  --android-rewarded-id "<ca-app-pub-.../...>" \\
  --ios-app-id "<ca-app-pub-...~...>" \\
  --ios-rewarded-id "<ca-app-pub-.../...>"
```
"""


def build_initial_setup_manifest(
    spec: AppSpec,
    project_dir: Path,
    *,
    initial_aab_path: str = "build/app/outputs/bundle/release/app-release.aab",
    file_statuses: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    """Build machine-readable Phase 2 handoff manifest."""
    resolved_aab = (project_dir / initial_aab_path).exists()
    return {
        "schema_version": 1,
        "app_name": spec.app_name,
        "display_name": spec.display_name,
        "package_name": spec.package_name,
        "bundle_id": spec.bundle_id,
        "sku": spec.sku,
        "github_repo": spec.github_repo,
        "flutter_version": spec.flutter_version,
        "play_test_track": spec.play_test_track,
        "ios_deployment_target": spec.ios_deployment_target,
        "testers_google_group": spec.testers_google_group,
        "testers_opt_in_url": f"https://play.google.com/apps/testing/{spec.package_name}",
        "initial_aab_path": initial_aab_path,
        "initial_aab_exists": resolved_aab,
        "admob": {
            "android_app_id": spec.admob_android_app_id,
            "android_rewarded_id": spec.admob_android_rewarded_id,
            "ios_app_id": spec.admob_ios_app_id,
            "ios_rewarded_id": spec.admob_ios_rewarded_id,
            "uses_test_fallback": not all(
                (
                    spec.admob_android_app_id,
                    spec.admob_android_rewarded_id,
                    spec.admob_ios_app_id,
                    spec.admob_ios_rewarded_id,
                )
            ),
        },
        "files": dict(file_statuses or {}),
        "phase2_manual_steps": [
            "Create app in Google Play Console and upload initial AAB once",
            "Create app record in App Store Connect using pre-registered Bundle ID",
            "Create Android and iOS apps plus Rewarded ad units in AdMob Console",
        ],
    }


def scaffold_project(
    spec: AppSpec,
    project_dir: Path,
    *,
    initial_aab_path: str = "build/app/outputs/bundle/release/app-release.aab",
    dry_run: bool = False,
) -> list[StepResult]:
    """Generate and patch all CI/Fastlane/Podfile/AdConstants/initial setup files idempotently."""
    targets: list[tuple[str, str]] = [
        (".github/workflows/flutter_ci.yml", render_flutter_ci_yml(spec)),
        ("ios/Podfile", render_ios_podfile(spec)),
        ("ios/Flutter/Debug.xcconfig", render_ios_debug_xcconfig()),
        ("ios/Flutter/Release.xcconfig", render_ios_release_xcconfig()),
        ("ios/Gemfile", render_gemfile()),
        ("ios/fastlane/Appfile", render_ios_appfile(spec)),
        ("ios/fastlane/Fastfile", render_ios_fastfile()),
        ("android/Gemfile", render_gemfile()),
        ("android/fastlane/Appfile", render_android_appfile(spec)),
        ("android/fastlane/Fastfile", render_android_fastfile(spec)),
        ("lib/core/constants/ad_constants.dart", render_ad_constants_dart(spec)),
        (
            "dist/initial_setup/checklist.md",
            render_initial_setup_checklist(spec, initial_aab_path),
        ),
    ]

    results: list[StepResult] = []
    file_statuses: dict[str, str] = {}

    for rel_path, content in targets:
        abs_path = project_dir / rel_path
        if dry_run:
            status = StepStatus.SKIPPED
            detail = f"Dry-run: would write {rel_path}"
        else:
            status = atomic_write_text(abs_path, content)
            detail = f"{status.value.capitalize()} {rel_path}"
        file_statuses[rel_path] = status.value
        results.append(
            StepResult(
                step=f"scaffold.{rel_path}",
                status=status,
                detail=detail,
                artifacts=(rel_path,),
            )
        )

    plist_rel = "ios/Runner/Info.plist"
    plist_path = project_dir / plist_rel
    if plist_path.exists():
        if dry_run:
            p_status = StepStatus.SKIPPED
            p_detail = f"Dry-run: would patch {plist_rel}"
        else:
            p_status = patch_ios_info_plist(plist_path, spec.admob_ios_app_id)
            p_detail = f"{p_status.value.capitalize()} {plist_rel}"
    else:
        p_status = StepStatus.SKIPPED
        p_detail = f"Skipped {plist_rel} (file not present)"
    file_statuses[plist_rel] = p_status.value
    results.append(
        StepResult(step=f"patch.{plist_rel}", status=p_status, detail=p_detail, artifacts=(plist_rel,))
    )

    manifest_xml_rel = "android/app/src/main/AndroidManifest.xml"
    manifest_xml_path = project_dir / manifest_xml_rel
    if manifest_xml_path.exists():
        if dry_run:
            m_status = StepStatus.SKIPPED
            m_detail = f"Dry-run: would patch {manifest_xml_rel}"
        else:
            m_status = patch_android_manifest(manifest_xml_path, spec.admob_android_app_id)
            m_detail = f"{m_status.value.capitalize()} {manifest_xml_rel}"
    else:
        m_status = StepStatus.SKIPPED
        m_detail = f"Skipped {manifest_xml_rel} (file not present)"
    file_statuses[manifest_xml_rel] = m_status.value
    results.append(
        StepResult(
            step=f"patch.{manifest_xml_rel}",
            status=m_status,
            detail=m_detail,
            artifacts=(manifest_xml_rel,),
        )
    )

    manifest_rel = "dist/initial_setup/manifest.json"
    manifest_payload = build_initial_setup_manifest(
        spec,
        project_dir,
        initial_aab_path=initial_aab_path,
        file_statuses=file_statuses,
    )
    manifest_text = json.dumps(manifest_payload, indent=2, ensure_ascii=False) + "\n"
    if dry_run:
        man_status = StepStatus.SKIPPED
        man_detail = f"Dry-run: would write {manifest_rel}"
    else:
        man_status = atomic_write_text(project_dir / manifest_rel, manifest_text)
        man_detail = f"{man_status.value.capitalize()} {manifest_rel}"
    results.append(
        StepResult(
            step=f"scaffold.{manifest_rel}",
            status=man_status,
            detail=man_detail,
            artifacts=(manifest_rel,),
        )
    )

    return results


def validate_workflow_yaml_stdlib(content: str) -> list[str]:
    """Validate GitHub Actions workflow YAML structure using only Python stdlib."""
    errors: list[str] = []
    lines = content.splitlines()
    if not lines:
        return ["Workflow YAML is empty"]

    top_keys: set[str] = set()
    in_block_scalar = False
    block_indent = 0

    for lineno, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        leading = line[: len(line) - len(line.lstrip(" \t"))]
        if "\t" in leading:
            errors.append(f"Line {lineno}: tab character found in indentation")
            continue
        indent = len(leading)

        stripped = line.strip()
        if in_block_scalar:
            if indent > block_indent:
                continue
            in_block_scalar = False

        if stripped.startswith("#"):
            continue

        if indent == 0 and ":" in stripped:
            key = stripped.split(":", 1)[0].strip()
            top_keys.add(key)

        if re.search(r":\s*[|>][+-]?\s*$", stripped):
            in_block_scalar = True
            block_indent = indent

        if "${{" in stripped and "}}" not in stripped:
            errors.append(f"Line {lineno}: unclosed GitHub Actions expression")

    for required_key in ("name", "on", "jobs"):
        if required_key not in top_keys:
            errors.append(f"Missing top-level YAML key '{required_key}'")

    if "runs-on:" not in content:
        errors.append("Workflow jobs missing 'runs-on:' definition")

    return errors


def verify_project(project_dir: Path, spec: Optional[AppSpec] = None) -> BootstrapReport:
    """Verify all required App Factory artifacts and syntax in a Flutter project."""
    app_label = spec.app_name if spec is not None else project_dir.name
    report = BootstrapReport(app_name=app_label, phase="verify")

    missing = [rel for rel in REQUIRED_SCAFFOLD_FILES if not (project_dir / rel).exists()]
    if missing:
        report.add(
            "verify.required_files",
            StepStatus.FAILED,
            f"Missing required files: {', '.join(missing)}",
        )
    else:
        report.add(
            "verify.required_files",
            StepStatus.REUSED,
            f"All {len(REQUIRED_SCAFFOLD_FILES)} required files present",
        )

    ci_path = project_dir / ".github/workflows/flutter_ci.yml"
    if ci_path.exists():
        ci_text = ci_path.read_text(encoding="utf-8")
        yaml_errors = validate_workflow_yaml_stdlib(ci_text)
        if spec is not None and spec.bundle_id not in ci_text:
            yaml_errors.append(f"Bundle ID {spec.bundle_id} not referenced in workflow")
        if yaml_errors:
            report.add("verify.workflow_yaml", StepStatus.FAILED, "; ".join(yaml_errors))
        else:
            report.add("verify.workflow_yaml", StepStatus.REUSED, "Workflow YAML structure valid")

    podfile_path = project_dir / "ios/Podfile"
    if podfile_path.exists():
        pod_text = podfile_path.read_text(encoding="utf-8")
        match = re.search(r"platform\s+:ios,\s*'(\d+(?:\.\d+)?)'", pod_text)
        if not match or float(match.group(1)) < 15.0 or "post_install" not in pod_text:
            report.add(
                "verify.podfile",
                StepStatus.FAILED,
                "Podfile must set platform :ios >= 15.0 and enforce deployment target in post_install",
            )
        else:
            report.add(
                "verify.podfile",
                StepStatus.REUSED,
                f"Podfile valid (iOS {match.group(1)})",
            )

    manifest_path = project_dir / "dist/initial_setup/manifest.json"
    if manifest_path.exists():
        try:
            manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
            required_keys = {"app_name", "package_name", "bundle_id", "initial_aab_path"}
            missing_keys = sorted(required_keys - set(manifest_data.keys()))
            if missing_keys:
                report.add(
                    "verify.manifest_json",
                    StepStatus.FAILED,
                    f"manifest.json missing keys: {', '.join(missing_keys)}",
                )
            else:
                report.add("verify.manifest_json", StepStatus.REUSED, "manifest.json valid")
        except json.JSONDecodeError as exc:
            report.add("verify.manifest_json", StepStatus.FAILED, f"Invalid JSON: {exc}")

    plist_path = project_dir / "ios/Runner/Info.plist"
    if plist_path.exists():
        try:
            plist_data = plistlib.loads(plist_path.read_bytes())
            plist_errors: list[str] = []
            if plist_data.get("ITSAppUsesNonExemptEncryption") is not False:
                plist_errors.append("ITSAppUsesNonExemptEncryption must be false")
            if not plist_data.get("GADApplicationIdentifier"):
                plist_errors.append("GADApplicationIdentifier missing")
            sk_items = plist_data.get("SKAdNetworkItems") or []
            if not any(
                isinstance(item, dict)
                and item.get("SKAdNetworkIdentifier") == GOOGLE_SKADNETWORK_ID
                for item in sk_items
            ):
                plist_errors.append(f"SKAdNetworkItems missing {GOOGLE_SKADNETWORK_ID}")
            if plist_errors:
                report.add("verify.info_plist", StepStatus.FAILED, "; ".join(plist_errors))
            else:
                report.add("verify.info_plist", StepStatus.REUSED, "Info.plist valid")
        except Exception as exc:
            report.add("verify.info_plist", StepStatus.FAILED, f"Invalid plist: {exc}")

    android_manifest = project_dir / "android/app/src/main/AndroidManifest.xml"
    if android_manifest.exists():
        try:
            root = ET.fromstring(android_manifest.read_text(encoding="utf-8"))
            name_attr = f"{{{ANDROID_NS}}}name"
            value_attr = f"{{{ANDROID_NS}}}value"
            app_elem = root.find("application")
            found_id = ""
            if app_elem is not None:
                for meta in app_elem.findall("meta-data"):
                    if meta.attrib.get(name_attr) == ADMOB_MANIFEST_META_NAME:
                        found_id = meta.attrib.get(value_attr, "")
                        break
            if not found_id:
                report.add(
                    "verify.android_manifest",
                    StepStatus.FAILED,
                    f"AndroidManifest.xml missing {ADMOB_MANIFEST_META_NAME}",
                )
            else:
                report.add(
                    "verify.android_manifest",
                    StepStatus.REUSED,
                    "AndroidManifest.xml valid",
                )
        except ET.ParseError as exc:
            report.add("verify.android_manifest", StepStatus.FAILED, f"Invalid XML: {exc}")

    return report

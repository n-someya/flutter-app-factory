"""AdMob API v1 read-only client and pure payload extractor."""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Callable, Mapping, Optional
import urllib.error
import urllib.parse
import urllib.request


ADMOB_API_BASE = "https://admob.googleapis.com/v1"

HttpGetFn = Callable[[str, Mapping[str, str]], dict[str, Any]]


class AdMobApiError(RuntimeError):
    """Raised when an AdMob API v1 request fails."""


@dataclass(frozen=True)
class AdMobConfig:
    """Resolved AdMob App IDs and Rewarded Ad Unit IDs for Android and iOS."""

    android_app_id: str = ""
    android_rewarded_id: str = ""
    ios_app_id: str = ""
    ios_rewarded_id: str = ""

    def has_any(self) -> bool:
        return any(
            (
                self.android_app_id,
                self.android_rewarded_id,
                self.ios_app_id,
                self.ios_rewarded_id,
            )
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "android_app_id": self.android_app_id,
            "android_rewarded_id": self.android_rewarded_id,
            "ios_app_id": self.ios_app_id,
            "ios_rewarded_id": self.ios_rewarded_id,
        }


def _match_app_identifier(app: Mapping[str, Any], target_id: str) -> bool:
    if not target_id:
        return False
    linked = app.get("linkedAppInfo") or {}
    manual = app.get("manualAppInfo") or {}
    candidates = (
        linked.get("appStoreId"),
        linked.get("bundleId"),
        linked.get("displayName"),
        manual.get("displayName"),
    )
    return any(isinstance(val, str) and val.strip() == target_id for val in candidates)


def extract_admob_config(
    apps_payload: Mapping[str, Any],
    ad_units_payload: Mapping[str, Any],
    package_name: str,
    bundle_id: str,
) -> AdMobConfig:
    """Pure parser mapping AdMob v1 apps and adUnits payloads to Android/iOS IDs."""
    android_app_id = ""
    ios_app_id = ""

    for app in apps_payload.get("apps", []):
        if not isinstance(app, Mapping):
            continue
        platform = str(app.get("platform", "")).upper()
        app_id = str(app.get("appId", "")).strip()
        if not app_id:
            continue
        if platform == "ANDROID" and not android_app_id and _match_app_identifier(app, package_name):
            android_app_id = app_id
        elif platform == "IOS" and not ios_app_id and _match_app_identifier(app, bundle_id):
            ios_app_id = app_id

    android_rewarded_id = ""
    ios_rewarded_id = ""

    for unit in ad_units_payload.get("adUnits", []):
        if not isinstance(unit, Mapping):
            continue
        ad_format = str(unit.get("adFormat", "")).upper()
        if ad_format != "REWARDED":
            continue
        unit_app_id = str(unit.get("appId", "")).strip()
        unit_id = str(unit.get("adUnitId", "")).strip()
        if not unit_id:
            continue
        if android_app_id and unit_app_id == android_app_id and not android_rewarded_id:
            android_rewarded_id = unit_id
        elif ios_app_id and unit_app_id == ios_app_id and not ios_rewarded_id:
            ios_rewarded_id = unit_id

    return AdMobConfig(
        android_app_id=android_app_id,
        android_rewarded_id=android_rewarded_id,
        ios_app_id=ios_app_id,
        ios_rewarded_id=ios_rewarded_id,
    )


def _default_http_get(url: str, headers: Mapping[str, str]) -> dict[str, Any]:
    req = urllib.request.Request(url=url, method="GET")
    for key, value in headers.items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise AdMobApiError(f"AdMob API GET {url} returned HTTP {exc.code}: {body}") from exc
    except urllib.error.URLError as exc:
        raise AdMobApiError(f"Network error calling AdMob API {url}: {exc.reason}") from exc


def _fetch_paginated(
    base_url: str,
    list_key: str,
    headers: Mapping[str, str],
    http_get: HttpGetFn,
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    page_token = ""
    while True:
        url = base_url
        if page_token:
            query = urllib.parse.urlencode({"pageToken": page_token})
            url = f"{base_url}?{query}"
        payload = http_get(url, headers)
        items = payload.get(list_key, [])
        if isinstance(items, list):
            collected.extend(items)
        page_token = str(payload.get("nextPageToken", "")).strip()
        if not page_token:
            break
    return collected


def fetch_admob_ids(
    publisher_id: str,
    access_token: str,
    package_name: str,
    bundle_id: str,
    *,
    http_get: Optional[HttpGetFn] = None,
) -> AdMobConfig:
    """Fetch Android and iOS AdMob App IDs and Rewarded Ad Unit IDs via AdMob API v1."""
    clean_pub = publisher_id.strip()
    if clean_pub.startswith("accounts/"):
        clean_pub = clean_pub[len("accounts/") :]
    if not clean_pub:
        raise AdMobApiError("publisher_id must be non-empty")
    if not access_token.strip():
        raise AdMobApiError("access_token must be non-empty")

    getter = http_get or _default_http_get
    headers = {
        "Authorization": f"Bearer {access_token.strip()}",
        "Accept": "application/json",
    }

    apps = _fetch_paginated(
        f"{ADMOB_API_BASE}/accounts/{clean_pub}/apps",
        "apps",
        headers,
        getter,
    )
    ad_units = _fetch_paginated(
        f"{ADMOB_API_BASE}/accounts/{clean_pub}/adUnits",
        "adUnits",
        headers,
        getter,
    )
    return extract_admob_config(
        {"apps": apps},
        {"adUnits": ad_units},
        package_name=package_name,
        bundle_id=bundle_id,
    )

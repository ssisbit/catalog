#!/usr/bin/env python3
"""Check generated Catalog API v1 files using only the Python standard library."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def read_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    require(isinstance(data, dict), f"{path} must contain a JSON object")
    return data


def validate_timestamp(value: Any, label: str) -> None:
    require(isinstance(value, str), f"{label} must be a UTC timestamp")
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as exc:
        raise ValueError(f"{label} must use YYYY-MM-DDTHH:MM:SSZ") from exc


def validate_site(site_dir: Path) -> None:
    api_dir = site_dir / "api" / "v1"
    spec = read_json(api_dir / "openapi.json")
    require(spec.get("openapi") == "3.1.0", "OpenAPI document must use version 3.1.0")
    paths = spec.get("paths")
    require(isinstance(paths, dict), "OpenAPI document must define paths")
    for endpoint in (
        "/api/v1/catalog.json",
        "/api/v1/contributions.json",
        "/api/v1/status.json",
        "/api/v1/openapi.yaml",
        "/api/v1/openapi.json",
    ):
        require(endpoint in paths, f"OpenAPI document is missing {endpoint}")

    catalog = read_json(api_dir / "catalog.json")
    require(catalog.get("schema_version") == 1, "Catalog schema_version must be 1")
    require(catalog.get("account", {}).get("login", "").lower() == "ssisbit", "Catalog account must be ssisbit")
    require(isinstance(catalog.get("summary"), dict), "Catalog summary is required")
    repositories = catalog.get("repositories")
    require(isinstance(repositories, list), "Catalog repositories must be an array")
    for repo in repositories:
        require(isinstance(repo, dict), "Every repository entry must be an object")
        require(isinstance(repo.get("name"), str), "Repository name is required")
        require(isinstance(repo.get("version"), (str, type(None))), "Repository version must be a string or null")
    validate_timestamp(catalog.get("generated_at"), "Catalog generated_at")

    contributions = read_json(api_dir / "contributions.json")
    require(contributions.get("schema_version") == 1, "Contributions schema_version must be 1")
    require(contributions.get("account", {}).get("login", "").lower() == "ssisbit", "Contributions account must be ssisbit")
    totals = contributions.get("totals")
    require(isinstance(totals, dict), "Contribution totals are required")
    for key in ("active_days", "longest_streak_days", "current_streak_days"):
        require(isinstance(totals.get(key), int), f"Contribution total {key} is required")
    years = contributions.get("years")
    require(isinstance(years, list), "Contribution years must be an array")
    for year in years:
        require(isinstance(year.get("year"), int), "Contribution year is required")
        require(isinstance(year.get("months"), list), "Contribution months must be an array")
        for month in year["months"]:
            require(isinstance(month.get("month"), str), "Contribution month is required")
            require(isinstance(month.get("active_days"), int), "Monthly active_days is required")
    validate_timestamp(contributions.get("generated_at"), "Contributions generated_at")

    status = read_json(api_dir / "status.json")
    require(status.get("schema_version") == 1, "Status schema_version must be 1")
    require(isinstance(status.get("version"), (str, type(None))), "Status version must be a tag or null")
    require(isinstance(status.get("commit_sha"), str), "Status commit_sha is required")
    validate_timestamp(status.get("last_built"), "Status last_built")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site-dir", type=Path, default=Path("_site"))
    args = parser.parse_args()
    try:
        validate_site(args.site_dir)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"API validation failed: {exc}", file=sys.stderr)
        sys.exit(1)
    print("Catalog API v1 payloads and OpenAPI endpoints are valid.")


if __name__ == "__main__":
    main()

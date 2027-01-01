#!/usr/bin/env python3
"""Build static Catalog API v1 JSON files for GitHub Pages.

Generates:
  - <output>/api/v1/catalog.json        (required account repository catalog)
  - <output>/api/v1/contributions.json  (all-years GitHub contribution summary)
  - <output>/api/v1/accounts.json       (monthly multi-account rollup, optional)

Conforms to api/v1/openapi.yaml (OpenAPI 3.1.0 / JSON Schema Draft 2020-12).
Uses only Python standard library modules.
Adapted from https://github.com/kreier/catalog for ssisbit/catalog.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

GITHUB_API = "https://api.github.com"
GITHUB_GRAPHQL = "https://api.github.com/graphql"
API_SPEC_URL = "https://kreier.github.io/catalog/api/v1/openapi.yaml"
DEFAULT_STATUS_CACHE_URL = "https://kreier.github.io/status-api/data/status_cache.json"
USER_AGENT = "ssisbit-catalog-builder/1.0"
MAX_WORKERS = 8
HTTP_TIMEOUT = 20
RETRY_ATTEMPTS = 3


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_utc_iso(value: str | None) -> str | None:
    if not value:
        return None
    text = value.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", text):
        return text
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None


def resolve_tokens() -> tuple[str | None, str | None, str]:
    """Return (rest_token, graphql_token, auth_mode) without logging secret values."""
    rest_token = os.environ.get("GITHUB_TOKEN", "").strip() or None
    metrics_token = os.environ.get("METRICS_TOKEN", "").strip() or None
    auth_mode = "github_token"

    if not rest_token and shutil.which("gh"):
        res = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True)
        if res.returncode == 0 and res.stdout.strip():
            rest_token = res.stdout.strip()
            auth_mode = "gh_cli"

    if metrics_token:
        return rest_token or metrics_token, metrics_token, "metrics_token"
    return rest_token, rest_token, auth_mode


def http_request_json(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    payload: dict[str, Any] | None = None,
    accept: str = "application/vnd.github+json",
    github_headers: bool = False,
    timeout: int = HTTP_TIMEOUT,
    retries: int = RETRY_ATTEMPTS,
) -> tuple[Any, dict[str, str]]:
    headers = {
        "Accept": accept,
        "User-Agent": USER_AGENT,
    }
    if github_headers:
        headers["X-GitHub-Api-Version"] = "2022-11-28"
    if token:
        headers["Authorization"] = f"Bearer {token}"

    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    last_error: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                return json.loads(raw), resp_headers
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < retries:
                retry_after = exc.headers.get("Retry-After")
                delay = float(retry_after) if retry_after and retry_after.isdigit() else (2 ** attempt)
                time.sleep(min(delay, 10.0))
                last_error = exc
                continue
            raise HttpStatusError(exc.code, url, body) from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_error = exc
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise RuntimeError(f"Request failed for {url}: {exc}") from exc

    raise RuntimeError(f"Request failed for {url}: {last_error}")


class HttpStatusError(RuntimeError):
    def __init__(self, status: int, url: str, detail: str) -> None:
        super().__init__(f"HTTP {status} for {url}: {detail[:300]}")
        self.status = status
        self.url = url
        self.detail = detail


def linked_page(link_header: str, relation: str) -> str | None:
    if not link_header:
        return None
    for part in link_header.split(","):
        match = re.search(r'<([^>]+)>;\s*rel="([^"]+)"', part.strip())
        if match and match.group(2) == relation:
            return match.group(1)
    return None


def fetch_github_user(login: str, token: str | None) -> dict[str, Any]:
    data, _ = http_request_json(
        f"{GITHUB_API}/users/{urllib.parse.quote(login)}",
        token=token,
        github_headers=True,
    )
    return data


def fetch_public_repos(login: str, token: str | None) -> list[dict[str, Any]]:
    url: str | None = (
        f"{GITHUB_API}/users/{urllib.parse.quote(login)}/repos"
        "?type=owner&sort=created&direction=desc&per_page=100"
    )
    repos: list[dict[str, Any]] = []
    while url:
        page, headers = http_request_json(url, token=token, github_headers=True)
        for repo in page:
            # Strict privacy guard: never include private repositories.
            if repo.get("private") is True:
                continue
            repos.append(repo)
        url = linked_page(headers.get("link", ""), "next")
    return repos


def fetch_commit_count(owner: str, repo_name: str, default_branch: str, token: str | None) -> int:
    encoded_owner = urllib.parse.quote(owner)
    encoded_repo = urllib.parse.quote(repo_name)
    encoded_branch = urllib.parse.quote(default_branch, safe="")
    url = (
        f"{GITHUB_API}/repos/{encoded_owner}/{encoded_repo}/commits"
        f"?sha={encoded_branch}&per_page=1"
    )
    try:
        commits, headers = http_request_json(url, token=token, github_headers=True)
    except HttpStatusError as exc:
        if exc.status == 409 and "empty" in exc.detail.lower():
            return 0
        if exc.status == 404:
            return 0
        raise

    link = headers.get("link", "")
    last_url = linked_page(link, "last")
    if last_url:
        query = urllib.parse.parse_qs(urllib.parse.urlparse(last_url).query)
        if "page" in query:
            return int(query["page"][0])
    next_url = linked_page(link, "next")
    if not next_url:
        return len(commits) if isinstance(commits, list) else 0

    count = len(commits)
    while next_url:
        commits, headers = http_request_json(next_url, token=token, github_headers=True)
        count += len(commits)
        next_url = linked_page(headers.get("link", ""), "next")
    return count


def fetch_latest_version(owner: str, repo_name: str, token: str | None) -> str | None:
    encoded_owner = urllib.parse.quote(owner)
    encoded_repo = urllib.parse.quote(repo_name)
    try:
        rel, _ = http_request_json(
            f"{GITHUB_API}/repos/{encoded_owner}/{encoded_repo}/releases/latest",
            token=token,
            github_headers=True,
            retries=2,
        )
        tag = rel.get("tag_name") if isinstance(rel, dict) else None
        if isinstance(tag, str) and tag.strip():
            return tag.strip()
    except HttpStatusError as exc:
        if exc.status != 404:
            print(
                f"Warning: latest release lookup failed for {owner}/{repo_name}: {exc}",
                file=sys.stderr,
            )
    except RuntimeError as exc:
        print(
            f"Warning: latest release lookup failed for {owner}/{repo_name}: {exc}",
            file=sys.stderr,
        )

    try:
        tags, _ = http_request_json(
            f"{GITHUB_API}/repos/{encoded_owner}/{encoded_repo}/tags?per_page=1",
            token=token,
            github_headers=True,
            retries=2,
        )
        if isinstance(tags, list) and tags and isinstance(tags[0], dict):
            name = tags[0].get("name")
            if isinstance(name, str) and name.strip():
                return name.strip()
    except HttpStatusError as exc:
        if exc.status != 404:
            raise
    return None


def probe_repo_status(login: str, repo_name: str, site_url: str | None = None) -> tuple[str | None, dict[str, Any] | None]:
    base = site_url or derive_site_url(login, repo_name)
    status_url = f"{base.rstrip('/')}/api/v1/status.json"
    data = probe_json(status_url)
    if isinstance(data, dict) and data.get("schema_version") == 1:
        return status_url, data
    return None, None


def fetch_status_cache(url: str) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    try:
        data, _ = http_request_json(url, accept="application/json", retries=2)
    except Exception as exc:
        return {}, {
            "name": "kreier_status_api",
            "url": url,
            "generated_at": None,
            "status": "error",
            "note": str(exc)[:200],
        }

    lookup: dict[str, dict[str, Any]] = {}
    for group in ("repositories", "excluded_forks"):
        for item in data.get(group) or []:
            repo_name = item.get("repo")
            if isinstance(repo_name, str) and repo_name:
                lookup[repo_name] = item

    meta = {
        "name": "kreier_status_api",
        "url": url,
        "generated_at": normalize_utc_iso(data.get("generated_at")),
        "status": "ok",
        "note": f"Loaded {len(lookup)} public Pages repository entries.",
    }
    return lookup, meta


def compute_top_languages(repos: list[dict[str, Any]], limit: int = 10) -> list[dict[str, Any]]:
    totals: dict[str, dict[str, int]] = {}
    grand_bytes = 0

    for repo in repos:
        repo_langs = repo.get("languages") or []
        seen_names: set[str] = set()
        for lang in repo_langs:
            name = lang.get("name")
            if not name:
                continue
            entry = totals.setdefault(name, {"repository_count": 0, "bytes": 0, "loc": 0, "has_bytes": 0})
            if name not in seen_names:
                entry["repository_count"] += 1
                seen_names.add(name)
            b = int(lang.get("bytes") or 0)
            loc = int(lang.get("loc") or 0)
            entry["bytes"] += b
            entry["loc"] += loc
            entry["has_bytes"] = 1
            grand_bytes += b

        primary = repo.get("primary_language")
        if primary and not repo_langs and primary not in seen_names:
            entry = totals.setdefault(primary, {"repository_count": 0, "bytes": 0, "loc": 0, "has_bytes": 0})
            entry["repository_count"] += 1

    ranked = sorted(
        totals.items(),
        key=lambda kv: (-kv[1]["bytes"], -kv[1]["repository_count"], kv[0].lower()),
    )[:limit]

    result: list[dict[str, Any]] = []
    for name, vals in ranked:
        has_bytes = bool(vals["has_bytes"])
        result.append(
            {
                "name": name,
                "repository_count": vals["repository_count"],
                "bytes": vals["bytes"] if has_bytes else None,
                "loc": vals["loc"] if has_bytes else None,
                "percent": round((vals["bytes"] / grand_bytes) * 100, 1) if (has_bytes and grand_bytes > 0) else None,
            }
        )
    return result


def compute_streaks(days_by_date: dict[str, int], today_iso: str) -> tuple[int, int]:
    if not days_by_date:
        return 0, 0

    filtered = sorted(d for d in days_by_date if d <= today_iso)
    if not filtered:
        return 0, 0

    longest = 0
    running = 0
    prev_date: date | None = None
    for ds in filtered:
        cur = date.fromisoformat(ds)
        count = days_by_date[ds]
        if count > 0:
            if prev_date is not None and (cur - prev_date) == timedelta(days=1):
                running += 1
            else:
                running = 1
            if running > longest:
                longest = running
            prev_date = cur
        else:
            running = 0
            prev_date = None

    # Current streak: walk backwards from today (or yesterday if today has 0 so far).
    today = date.fromisoformat(today_iso)
    cursor = today if days_by_date.get(today_iso, 0) > 0 else today - timedelta(days=1)
    current = 0
    while days_by_date.get(cursor.isoformat(), 0) > 0:
        current += 1
        cursor -= timedelta(days=1)

    return longest, current


def fetch_contributions(
    login: str,
    created_at_iso: str | None,
    account_identity: dict[str, Any],
    graphql_token: str | None,
    fallback_token: str | None,
    auth_mode: str,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    token = graphql_token or fallback_token
    if not token:
        return None, {
            "name": "github_graphql_api",
            "url": GITHUB_GRAPHQL,
            "generated_at": utc_now_iso(),
            "status": "skipped",
            "note": "No GitHub token available for GraphQL contributionsCollection.",
        }

    now = datetime.now(timezone.utc)
    today_iso = now.date().isoformat()
    from_year = int(created_at_iso[:4]) if created_at_iso and len(created_at_iso) >= 4 else now.year
    to_year = now.year

    query = """
    query($login: String!, $from: DateTime!, $to: DateTime!) {
      user(login: $login) {
        contributionsCollection(from: $from, to: $to) {
          totalCommitContributions
          totalIssueContributions
          totalPullRequestContributions
          totalPullRequestReviewContributions
          totalRepositoryContributions
          restrictedContributionsCount
          contributionCalendar {
            totalContributions
            weeks {
              contributionDays {
                date
                contributionCount
              }
            }
          }
        }
      }
    }
    """

    effective_token = token
    effective_mode = auth_mode
    years_data: list[dict[str, Any]] = []
    days_by_date: dict[str, int] = {}
    totals = {
        "total_contributions": 0,
        "commit_contributions": 0,
        "issue_contributions": 0,
        "pull_request_contributions": 0,
        "pull_request_review_contributions": 0,
        "repository_contributions": 0,
        "restricted_contributions": 0,
    }

    try:
        for year in range(from_year, to_year + 1):
            start_dt = f"{year}-01-01T00:00:00Z"
            end_dt = f"{year}-12-31T23:59:59Z"
            variables = {"login": login, "from": start_dt, "to": end_dt}
            try:
                body, _ = http_request_json(
                    GITHUB_GRAPHQL,
                    method="POST",
                    token=effective_token,
                    payload={"query": query, "variables": variables},
                    accept="application/json",
                )
            except HttpStatusError as exc:
                if (
                    exc.status in (401, 403)
                    and effective_token != fallback_token
                    and fallback_token
                ):
                    effective_token = fallback_token
                    effective_mode = "github_token"
                    body, _ = http_request_json(
                        GITHUB_GRAPHQL,
                        method="POST",
                        token=effective_token,
                        payload={"query": query, "variables": variables},
                        accept="application/json",
                    )
                else:
                    raise

            if body.get("errors"):
                raise RuntimeError(f"GraphQL errors for {login} ({year}): {body['errors']}")

            user_obj = (body.get("data") or {}).get("user")
            if not user_obj:
                raise RuntimeError(f"GitHub GraphQL returned no user for {login}")

            cc = user_obj["contributionsCollection"]
            cal = cc["contributionCalendar"]
            month_totals: dict[str, dict[str, int]] = {}
            year_active_days = 0

            for week in cal.get("weeks") or []:
                for day in week.get("contributionDays") or []:
                    ds = day["date"]
                    if ds > today_iso or ds[:4] != str(year):
                        continue
                    count = int(day["contributionCount"])
                    days_by_date[ds] = count
                    month_key = ds[:7]
                    m_entry = month_totals.setdefault(month_key, {"total_contributions": 0, "active_days": 0})
                    m_entry["total_contributions"] += count
                    if count > 0:
                        year_active_days += 1
                        m_entry["active_days"] += 1

            total_yr = int(cal.get("totalContributions") or 0)
            commit_yr = int(cc.get("totalCommitContributions") or 0)
            issue_yr = int(cc.get("totalIssueContributions") or 0)
            pr_yr = int(cc.get("totalPullRequestContributions") or 0)
            review_yr = int(cc.get("totalPullRequestReviewContributions") or 0)
            repo_yr = int(cc.get("totalRepositoryContributions") or 0)
            restricted_yr = int(cc.get("restrictedContributionsCount") or 0)

            totals["total_contributions"] += total_yr
            totals["commit_contributions"] += commit_yr
            totals["issue_contributions"] += issue_yr
            totals["pull_request_contributions"] += pr_yr
            totals["pull_request_review_contributions"] += review_yr
            totals["repository_contributions"] += repo_yr
            totals["restricted_contributions"] += restricted_yr

            months = [
                {
                    "month": mk,
                    "total_contributions": mv["total_contributions"],
                    "active_days": mv["active_days"],
                }
                for mk, mv in sorted(month_totals.items())
            ]

            years_data.append(
                {
                    "year": year,
                    "total_contributions": total_yr,
                    "commit_contributions": commit_yr,
                    "issue_contributions": issue_yr,
                    "pull_request_contributions": pr_yr,
                    "pull_request_review_contributions": review_yr,
                    "repository_contributions": repo_yr,
                    "restricted_contributions": restricted_yr,
                    "active_days": year_active_days,
                    "months": months,
                }
            )
    except Exception as exc:
        return None, {
            "name": "github_graphql_api",
            "url": GITHUB_GRAPHQL,
            "generated_at": utc_now_iso(),
            "status": "error",
            "note": str(exc)[:200],
        }

    longest_streak, current_streak = compute_streaks(days_by_date, today_iso)
    total_active_days = sum(1 for c in days_by_date.values() if c > 0)
    start_date = min(days_by_date.keys()) if days_by_date else f"{from_year}-01-01"
    end_date = max(days_by_date.keys()) if days_by_date else today_iso

    payload = {
        "schema_version": 1,
        "api_spec": API_SPEC_URL,
        "generated_at": utc_now_iso(),
        "account": account_identity,
        "auth_mode": effective_mode,
        "has_restricted_contributions": totals["restricted_contributions"] > 0,
        "date_range": {
            "from_year": from_year,
            "to_year": to_year,
            "start_date": start_date,
            "end_date": end_date,
        },
        "totals": {
            **totals,
            "active_days": total_active_days,
            "longest_streak_days": longest_streak,
            "current_streak_days": current_streak,
        },
        "years": years_data,
    }
    return payload, {
        "name": "github_graphql_api",
        "url": GITHUB_GRAPHQL,
        "generated_at": payload["generated_at"],
        "status": "ok",
        "note": f"Fetched {len(years_data)} calendar years ({from_year}-{to_year}) via {effective_mode}.",
    }


def derive_site_url(login: str, repo_name: str) -> str:
    if repo_name.lower() == f"{login.lower()}.github.io":
        return f"https://{login}.github.io/"
    return f"https://{login}.github.io/{repo_name}/"


def build_primary_catalog(
    owner: str,
    account_meta: dict[str, Any] | None,
    schedule: dict[str, Any],
    status_cache_url: str | None,
    rest_token: str | None,
    graphql_token: str | None,
    auth_mode: str,
    include_accounts_link: bool,
    include_contributions: bool,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    user = fetch_github_user(owner, rest_token)
    created_at = normalize_utc_iso(user.get("created_at"))
    catalog_url = (account_meta or {}).get("catalog_url") or derive_site_url(owner, "catalog")

    account_identity = {
        "login": user["login"],
        "id": user.get("id"),
        "name": user.get("name") or (account_meta or {}).get("display_name"),
        "noreply_email": (account_meta or {}).get("noreply_email"),
        "html_url": user.get("html_url") or f"https://github.com/{user['login']}",
        "catalog_url": catalog_url,
        "created_at": created_at,
    }

    repos = fetch_public_repos(owner, rest_token)
    sources: list[dict[str, Any]] = [
        {
            "name": "github_rest_api",
            "url": GITHUB_API,
            "generated_at": utc_now_iso(),
            "status": "ok",
            "note": f"Fetched {len(repos)} public owned repositories.",
        }
    ]

    status_lookup: dict[str, dict[str, Any]] = {}
    if status_cache_url:
        status_lookup, status_source = fetch_status_cache(status_cache_url)
        sources.append(status_source)

    # Fetch commit counts in parallel; reuse status-api commit_count for read-only archived repos.
    commit_counts: dict[str, int] = {}
    to_fetch: list[dict[str, Any]] = []
    for repo in repos:
        name = repo["name"]
        st_entry = status_lookup.get(name)
        st_data = (st_entry or {}).get("data") if (st_entry and st_entry.get("ok")) else None
        if repo.get("archived") and isinstance(st_data, dict) and isinstance(st_data.get("commit_count"), int):
            commit_counts[name] = st_data["commit_count"]
        else:
            to_fetch.append(repo)

    if to_fetch:
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            future_map = {
                pool.submit(
                    fetch_commit_count,
                    owner,
                    repo["name"],
                    repo.get("default_branch") or "main",
                    rest_token,
                ): repo["name"]
                for repo in to_fetch
            }
            for fut in as_completed(future_map):
                name = future_map[fut]
                try:
                    commit_counts[name] = fut.result()
                except Exception as exc:
                    print(f"Warning: commit count failed for {owner}/{name}: {exc}", file=sys.stderr)
                    st_entry = status_lookup.get(name)
                    st_data = (st_entry or {}).get("data") if (st_entry and st_entry.get("ok")) else None
                    commit_counts[name] = int(st_data["commit_count"]) if isinstance(st_data, dict) and isinstance(st_data.get("commit_count"), int) else 0

    catalog_repos: list[dict[str, Any]] = []
    total_pages_size_bytes = 0
    has_any_pages_size = False

    for repo in repos:
        name = repo["name"]
        st_entry = status_lookup.get(name)
        st_ok = bool(st_entry and st_entry.get("ok") and isinstance(st_entry.get("data"), dict))
        st_data = st_entry["data"] if st_ok else {}

        has_pages = bool(repo.get("has_pages"))
        site_url = st_entry.get("site_url") if st_ok else (derive_site_url(owner, name) if has_pages else None)
        status_url = st_entry.get("status_url") if st_ok else None

        lic_obj = repo.get("license") or {}
        license_id = lic_obj.get("spdx_id")
        if license_id in (None, "", "NOASSERTION") and st_entry:
            fallback_lic = st_entry.get("license")
            if fallback_lic:
                license_id = fallback_lic
        if license_id == "":
            license_id = None

        raw_stats = st_data.get("stats") if st_ok else None
        pages_stats: dict[str, Any] | None = None
        if isinstance(raw_stats, dict) and "total_size_bytes" in raw_stats and "file_count" in raw_stats:
            pages_stats = {
                "total_size_bytes": int(raw_stats["total_size_bytes"]),
                "file_count": int(raw_stats["file_count"]),
                "html_count": int(raw_stats["html_count"]) if raw_stats.get("html_count") is not None else None,
                "image_count": int(raw_stats["image_count"]) if raw_stats.get("image_count") is not None else None,
                "largest_file_bytes": int(raw_stats["largest_file_bytes"]) if raw_stats.get("largest_file_bytes") is not None else None,
            }
            total_pages_size_bytes += pages_stats["total_size_bytes"]
            has_any_pages_size = True

        languages: list[dict[str, Any]] = []
        if st_ok and isinstance(st_data.get("languages"), list):
            for lang in st_data["languages"]:
                if isinstance(lang, dict) and lang.get("name"):
                    languages.append(
                        {
                            "name": str(lang["name"]),
                            "loc": int(lang.get("loc") or 0),
                            "bytes": int(lang.get("bytes") or 0),
                            "kb": float(lang.get("kb") or 0.0),
                            "percent": float(lang.get("percent") or 0.0),
                        }
                    )

        repo_entry: dict[str, Any] = {
            "name": name,
            "full_name": repo.get("full_name") or f"{owner}/{name}",
            "html_url": repo["html_url"],
            "description": repo.get("description"),
            "default_branch": repo.get("default_branch") or "main",
            "created_at": normalize_utc_iso(repo.get("created_at")) or utc_now_iso(),
            "updated_at": normalize_utc_iso(repo.get("updated_at")),
            "pushed_at": normalize_utc_iso(repo.get("pushed_at")),
            "last_commit_at": normalize_utc_iso(st_data.get("last_commit")) if st_ok else normalize_utc_iso(repo.get("pushed_at")),
            "size_kb": int(repo.get("size") or 0),
            "commit_count": int(commit_counts.get(name, 0)),
            "stars": int(repo.get("stargazers_count") or 0),
            "forks": int(repo.get("forks_count") or 0),
            "open_issues": int(repo.get("open_issues_count") or 0),
            "primary_language": repo.get("language"),
            "languages": languages,
            "license": license_id,
            "version": st_data.get("version") if st_ok else None,
            "archived": bool(repo.get("archived")),
            "fork": bool(repo.get("fork")),
            "has_pages": has_pages,
            "site_url": site_url,
            "status_url": status_url,
            "pages_stats": pages_stats,
            "topics": sorted(str(t) for t in (repo.get("topics") or [])),
            "data_source": "merged" if st_ok else "github_api",
        }
        catalog_repos.append(repo_entry)

    # Fill missing release/tag versions from GitHub API for non-archived repos without status-api version.
    version_targets = [
        r for r in catalog_repos
        if r.get("version") is None and not (r.get("archived") and r.get("data_source") == "merged")
    ]
    if version_targets:
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            future_map = {
                pool.submit(fetch_latest_version, owner, r["name"], rest_token): r
                for r in version_targets
            }
            for fut in as_completed(future_map):
                repo_obj = future_map[fut]
                try:
                    ver = fut.result()
                    if ver:
                        repo_obj["version"] = ver
                except Exception as exc:
                    print(f"Warning: version lookup failed for {owner}/{repo_obj['name']}: {exc}", file=sys.stderr)

    contributions_payload: dict[str, Any] | None = None
    if include_contributions:
        contributions_payload, gql_source = fetch_contributions(
            owner,
            created_at,
            account_identity,
            graphql_token,
            rest_token,
            auth_mode,
        )
        sources.append(gql_source)

    summary = {
        "public_repositories": len(catalog_repos),
        "archived_repositories": sum(1 for r in catalog_repos if r["archived"]),
        "fork_repositories": sum(1 for r in catalog_repos if r["fork"]),
        "pages_enabled_repositories": sum(1 for r in catalog_repos if r["has_pages"]),
        "total_commits_default_branch": sum(r["commit_count"] for r in catalog_repos),
        "total_size_kb": sum(r["size_kb"] for r in catalog_repos),
        "total_stars": sum(r["stars"] for r in catalog_repos),
        "total_forks": sum(r["forks"] for r in catalog_repos),
        "total_pages_size_bytes": total_pages_size_bytes if has_any_pages_size else None,
        "contributions_all_years": (
            contributions_payload["totals"]["total_contributions"]
            if contributions_payload
            else None
        ),
        "top_languages": compute_top_languages(catalog_repos, limit=10),
    }

    catalog_payload = {
        "schema_version": 1,
        "api_spec": API_SPEC_URL,
        "generated_at": utc_now_iso(),
        "account": account_identity,
        "schedule": {
            "cadence": schedule.get("cadence", "monthly"),
            "cron": schedule.get("cron"),
        },
        "links": {
            "self": "api/v1/catalog.json",
            "status": "api/v1/status.json",
            "contributions": "api/v1/contributions.json" if contributions_payload else None,
            "accounts": "api/v1/accounts.json" if include_accounts_link else None,
            "openapi": "api/v1/openapi.yaml",
        },
        "summary": summary,
        "repositories": catalog_repos,
        "sources": sources,
    }
    return catalog_payload, contributions_payload


def probe_json(url: str, timeout: int = 10) -> dict[str, Any] | None:
    try:
        data, _ = http_request_json(url, accept="application/json", timeout=timeout, retries=1)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def enrich_account_repos_metadata(
    login: str,
    repos: list[dict[str, Any]],
    rest_token: str | None,
) -> None:
    """Fill missing version fields from per-repo status.json or GitHub releases/tags."""
    missing_status = [r for r in repos if r.get("has_pages") and not r.get("version")]
    if missing_status:
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            futs = {
                pool.submit(probe_repo_status, login, r["name"], r.get("site_url")): r
                for r in missing_status
            }
            for fut in as_completed(futs):
                repo_obj = futs[fut]
                try:
                    _, st_data = fut.result()
                    if st_data and st_data.get("version"):
                        repo_obj["version"] = str(st_data["version"])
                except Exception:
                    pass

    missing_version = [r for r in repos if not r.get("version")]
    if missing_version:
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            futs = {
                pool.submit(fetch_latest_version, login, r["name"], rest_token): r
                for r in missing_version
            }
            for fut in as_completed(futs):
                repo_obj = futs[fut]
                try:
                    ver = fut.result()
                    if ver:
                        repo_obj["version"] = ver
                except Exception:
                    pass


def summarize_repo_for_accounts(repo: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": repo["name"],
        "full_name": repo["full_name"],
        "html_url": repo["html_url"],
        "description": repo.get("description"),
        "created_at": repo["created_at"],
        "pushed_at": repo.get("pushed_at"),
        "size_kb": int(repo.get("size_kb") or 0),
        "commit_count": int(repo.get("commit_count") or 0),
        "stars": int(repo.get("stars") or 0),
        "primary_language": repo.get("primary_language"),
        "archived": bool(repo.get("archived")),
        "fork": bool(repo.get("fork")),
        "has_pages": bool(repo.get("has_pages")),
        "site_url": repo.get("site_url"),
        "version": repo.get("version"),
        "license": repo.get("license"),
    }


def sort_account_repos(repos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        repos,
        key=lambda r: (
            r.get("pushed_at") or "",
            r.get("created_at") or "",
            r.get("name", "").lower(),
        ),
        reverse=True,
    )


def fetch_linked_account_summary(
    account_cfg: dict[str, Any],
    rest_token: str | None,
    graphql_token: str | None,
    auth_mode: str,
) -> dict[str, Any]:
    login = account_cfg["login"]
    checked_at = utc_now_iso()
    entry: dict[str, Any] = {
        "login": login,
        "id": account_cfg.get("id"),
        "display_name": account_cfg.get("display_name") or login,
        "role": account_cfg.get("role", "linked"),
        "html_url": f"https://github.com/{login}",
        "created_at": None,
        "active_since": account_cfg.get("active_since"),
        "catalog_repo": account_cfg.get("catalog_repo"),
        "catalog_url": account_cfg.get("catalog_url"),
        "api_url": account_cfg.get("api_url"),
        "contributions_api_url": account_cfg.get("contributions_api_url"),
        "source_mode": "unavailable",
        "source_generated_at": None,
        "public_repositories": 0,
        "archived_repositories": None,
        "fork_repositories": None,
        "pages_enabled_repositories": None,
        "total_commits_default_branch": None,
        "total_size_kb": None,
        "total_stars": None,
        "contributions_all_years": None,
        "latest_push_at": None,
        "last_checked_at": checked_at,
        "error": None,
        "top_languages": [],
        "repositories": [],
    }
    if account_cfg.get("noreply_email"):
        entry["noreply_email"] = account_cfg["noreply_email"]

    # 1. Prefer native Catalog API v1 endpoint (zero GitHub API quota).
    candidate_v1 = account_cfg.get("api_url") or f"https://{login}.github.io/catalog/api/v1/catalog.json"
    v1_data = probe_json(candidate_v1)
    if (
        v1_data
        and v1_data.get("schema_version") == 1
        and isinstance(v1_data.get("summary"), dict)
        and isinstance(v1_data.get("repositories"), list)
    ):
        acc = v1_data.get("account") or {}
        summary = v1_data["summary"]
        created_at = normalize_utc_iso(acc.get("created_at"))
        v1_repos = v1_data["repositories"]
        pushes = [normalize_utc_iso(r.get("pushed_at")) for r in v1_repos if r.get("pushed_at")]
        summarized_repos = sort_account_repos([
            summarize_repo_for_accounts(
                {
                    **r,
                    "created_at": normalize_utc_iso(r.get("created_at")) or checked_at,
                    "pushed_at": normalize_utc_iso(r.get("pushed_at")),
                }
            )
            for r in v1_repos
        ])
        entry.update(
            {
                "id": acc.get("id") or entry["id"],
                "display_name": acc.get("name") or entry["display_name"],
                "created_at": created_at,
                "active_since": created_at[:10] if created_at else entry["active_since"],
                "catalog_repo": entry["catalog_repo"] or f"{login}/catalog",
                "catalog_url": acc.get("catalog_url") or f"https://{login}.github.io/catalog/",
                "api_url": candidate_v1,
                "source_mode": "catalog_api_v1",
                "source_generated_at": normalize_utc_iso(v1_data.get("generated_at")),
                "public_repositories": int(summary.get("public_repositories", len(v1_repos))),
                "archived_repositories": int(summary.get("archived_repositories", 0)),
                "fork_repositories": int(summary.get("fork_repositories", 0)),
                "pages_enabled_repositories": int(summary.get("pages_enabled_repositories", 0)),
                "total_commits_default_branch": int(summary.get("total_commits_default_branch", 0)),
                "total_size_kb": int(summary.get("total_size_kb", 0)),
                "total_stars": int(summary.get("total_stars", 0)),
                "contributions_all_years": summary.get("contributions_all_years"),
                "latest_push_at": max((p for p in pushes if p), default=None),
                "top_languages": summary.get("top_languages") or [],
                "repositories": summarized_repos,
            }
        )
        enrich_account_repos_metadata(login, entry["repositories"], rest_token)
        candidate_contrib = (
            account_cfg.get("contributions_api_url")
            or f"https://{login}.github.io/catalog/api/v1/contributions.json"
        )
        if entry["contributions_all_years"] is None:
            c_data = probe_json(candidate_contrib)
            if c_data and isinstance(c_data.get("totals"), dict):
                entry["contributions_api_url"] = candidate_contrib
                entry["contributions_all_years"] = int(c_data["totals"].get("total_contributions") or 0)
            else:
                contrib_payload, _ = fetch_contributions(
                    login,
                    created_at,
                    {
                        "login": login,
                        "id": entry["id"],
                        "name": entry["display_name"],
                        "html_url": entry["html_url"],
                        "catalog_url": entry["catalog_url"],
                        "created_at": created_at,
                    },
                    graphql_token,
                    rest_token,
                    auth_mode,
                )
                if contrib_payload:
                    entry["contributions_all_years"] = contrib_payload["totals"]["total_contributions"]
        return entry

    # 2. Check legacy repositories.json (e.g. flynn0/catalog).
    candidate_legacy = account_cfg.get("legacy_api_url") or f"https://{login}.github.io/catalog/repositories.json"
    legacy_data = probe_json(candidate_legacy)
    has_legacy = bool(
        legacy_data
        and isinstance(legacy_data.get("repositories"), list)
        and str(legacy_data.get("account", "")).lower() == login.lower()
    )
    legacy_by_name = (
        {str(r.get("name", "")): r for r in legacy_data["repositories"]}
        if has_legacy and legacy_data is not None
        else {}
    )

    # Enrich via GitHub REST API (or full fallback if no legacy catalog exists).
    try:
        user = fetch_github_user(login, rest_token)
        repos = fetch_public_repos(login, rest_token)
        created_at = normalize_utc_iso(user.get("created_at"))
        entry["id"] = user.get("id") or entry["id"]
        entry["created_at"] = created_at
        entry["active_since"] = created_at[:10] if created_at else entry["active_since"]
        entry["html_url"] = user.get("html_url") or entry["html_url"]

        has_catalog_repo = any(r["name"].lower() == "catalog" for r in repos)
        if has_catalog_repo and not entry["catalog_repo"]:
            entry["catalog_repo"] = f"{login}/catalog"
            cat_repo_obj = next(r for r in repos if r["name"].lower() == "catalog")
            if cat_repo_obj.get("has_pages"):
                entry["catalog_url"] = f"https://{login}.github.io/catalog/"

        entry["archived_repositories"] = sum(1 for r in repos if r.get("archived"))
        entry["fork_repositories"] = sum(1 for r in repos if r.get("fork"))
        entry["pages_enabled_repositories"] = sum(1 for r in repos if r.get("has_pages"))
        entry["total_stars"] = sum(int(r.get("stargazers_count") or 0) for r in repos)
        pushes = [normalize_utc_iso(r.get("pushed_at")) for r in repos if r.get("pushed_at")]
        entry["latest_push_at"] = max((p for p in pushes if p), default=None)
        entry["top_languages"] = compute_top_languages(
            [{"primary_language": r.get("language"), "languages": []} for r in repos],
            limit=5,
        )

        summarized_repos: list[dict[str, Any]] = []
        if has_legacy and legacy_data is not None:
            l_repos = legacy_data["repositories"]
            entry["source_mode"] = "legacy_repositories_json"
            entry["catalog_repo"] = entry["catalog_repo"] or f"{login}/catalog"
            entry["catalog_url"] = entry["catalog_url"] or f"https://{login}.github.io/catalog/"
            entry["api_url"] = candidate_legacy
            entry["source_generated_at"] = normalize_utc_iso(legacy_data.get("generated_at"))
            entry["public_repositories"] = len(l_repos)
            entry["total_commits_default_branch"] = sum(int(r.get("commit_count") or 0) for r in l_repos)
            entry["total_size_kb"] = sum(int(r.get("size_kb") or 0) for r in l_repos)
            for repo in repos:
                l_repo = legacy_by_name.get(repo["name"], {})
                lic_obj = repo.get("license") or {}
                lic_id = lic_obj.get("spdx_id")
                if lic_id in ("", "NOASSERTION"):
                    lic_id = None
                summarized_repos.append(
                    summarize_repo_for_accounts(
                        {
                            "name": repo["name"],
                            "full_name": repo.get("full_name") or f"{login}/{repo['name']}",
                            "html_url": repo["html_url"],
                            "description": repo.get("description"),
                            "created_at": normalize_utc_iso(repo.get("created_at")) or checked_at,
                            "pushed_at": normalize_utc_iso(repo.get("pushed_at")),
                            "size_kb": int(l_repo.get("size_kb") if l_repo.get("size_kb") is not None else (repo.get("size") or 0)),
                            "commit_count": int(l_repo.get("commit_count") or 0),
                            "stars": int(repo.get("stargazers_count") or 0),
                            "primary_language": repo.get("language"),
                            "archived": bool(repo.get("archived")),
                            "fork": bool(repo.get("fork")),
                            "has_pages": bool(repo.get("has_pages")),
                            "site_url": derive_site_url(login, repo["name"]) if repo.get("has_pages") else None,
                            "version": None,
                            "license": lic_id,
                        }
                    )
                )
        else:
            entry["source_mode"] = "github_api"
            entry["source_generated_at"] = checked_at
            entry["public_repositories"] = len(repos)
            entry["total_size_kb"] = sum(int(r.get("size") or 0) for r in repos)
            commits_sum = 0
            for repo in repos:
                repo_commits = 0
                try:
                    repo_commits = fetch_commit_count(
                        login, repo["name"], repo.get("default_branch") or "main", rest_token
                    )
                except Exception as exc:
                    print(f"Warning: commit count failed for {login}/{repo['name']}: {exc}", file=sys.stderr)
                commits_sum += repo_commits
                lic_obj = repo.get("license") or {}
                lic_id = lic_obj.get("spdx_id")
                if lic_id in ("", "NOASSERTION"):
                    lic_id = None
                summarized_repos.append(
                    summarize_repo_for_accounts(
                        {
                            "name": repo["name"],
                            "full_name": repo.get("full_name") or f"{login}/{repo['name']}",
                            "html_url": repo["html_url"],
                            "description": repo.get("description"),
                            "created_at": normalize_utc_iso(repo.get("created_at")) or checked_at,
                            "pushed_at": normalize_utc_iso(repo.get("pushed_at")),
                            "size_kb": int(repo.get("size") or 0),
                            "commit_count": repo_commits,
                            "stars": int(repo.get("stargazers_count") or 0),
                            "primary_language": repo.get("language"),
                            "archived": bool(repo.get("archived")),
                            "fork": bool(repo.get("fork")),
                            "has_pages": bool(repo.get("has_pages")),
                            "site_url": derive_site_url(login, repo["name"]) if repo.get("has_pages") else None,
                            "version": None,
                            "license": lic_id,
                        }
                    )
                )
            entry["total_commits_default_branch"] = commits_sum
        entry["repositories"] = sort_account_repos(summarized_repos)
        enrich_account_repos_metadata(login, entry["repositories"], rest_token)

        contrib_payload, _ = fetch_contributions(
            login,
            created_at,
            {
                "login": login,
                "id": entry["id"],
                "name": entry["display_name"],
                "html_url": entry["html_url"],
                "catalog_url": entry["catalog_url"],
                "created_at": created_at,
            },
            graphql_token,
            rest_token,
            auth_mode,
        )
        if contrib_payload:
            entry["contributions_all_years"] = contrib_payload["totals"]["total_contributions"]
        return entry
    except Exception as exc:
        if has_legacy and legacy_data is not None:
            l_repos = legacy_data["repositories"]
            entry["source_mode"] = "legacy_repositories_json"
            entry["catalog_repo"] = entry["catalog_repo"] or f"{login}/catalog"
            entry["catalog_url"] = entry["catalog_url"] or f"https://{login}.github.io/catalog/"
            entry["api_url"] = candidate_legacy
            entry["source_generated_at"] = normalize_utc_iso(legacy_data.get("generated_at"))
            entry["public_repositories"] = len(l_repos)
            entry["total_commits_default_branch"] = sum(int(r.get("commit_count") or 0) for r in l_repos)
            entry["total_size_kb"] = sum(int(r.get("size_kb") or 0) for r in l_repos)
            entry["repositories"] = sort_account_repos([
                summarize_repo_for_accounts(
                    {
                        "name": r["name"],
                        "full_name": f"{login}/{r['name']}",
                        "html_url": r["html_url"],
                        "description": None,
                        "created_at": normalize_utc_iso(r.get("created_at")) or checked_at,
                        "pushed_at": None,
                        "size_kb": int(r.get("size_kb") or 0),
                        "commit_count": int(r.get("commit_count") or 0),
                        "stars": 0,
                        "primary_language": None,
                        "archived": False,
                        "fork": False,
                        "has_pages": False,
                        "site_url": None,
                        "version": None,
                        "license": None,
                    }
                )
                for r in l_repos
            ])
            entry["error"] = f"Partial REST enrichment failed: {str(exc)[:180]}"
        else:
            entry["error"] = str(exc)[:220]
        return entry


def build_accounts_overview(
    registry: dict[str, Any],
    primary_catalog: dict[str, Any],
    primary_contributions: dict[str, Any] | None,
    rest_token: str | None,
    graphql_token: str | None,
    auth_mode: str,
) -> dict[str, Any]:
    hub_login = primary_catalog["account"]["login"]
    results: list[dict[str, Any]] = []

    for acc in registry.get("accounts") or []:
        if acc["login"].lower() == hub_login.lower():
            p_acc = primary_catalog["account"]
            p_sum = primary_catalog["summary"]
            p_created = p_acc.get("created_at")
            pushes = [r["pushed_at"] for r in primary_catalog["repositories"] if r.get("pushed_at")]
            primary_entry: dict[str, Any] = {
                "login": p_acc["login"],
                "id": p_acc.get("id"),
                "display_name": p_acc.get("name") or acc.get("display_name"),
                "role": "primary",
                "html_url": p_acc["html_url"],
                "created_at": p_created,
                "active_since": p_created[:10] if p_created else acc.get("active_since"),
                "catalog_repo": acc.get("catalog_repo") or f"{p_acc['login']}/catalog",
                "catalog_url": p_acc.get("catalog_url"),
                "api_url": acc.get("api_url"),
                "contributions_api_url": acc.get("contributions_api_url") if primary_contributions else None,
                "source_mode": "catalog_api_v1",
                "source_generated_at": primary_catalog["generated_at"],
                "public_repositories": p_sum["public_repositories"],
                "archived_repositories": p_sum["archived_repositories"],
                "fork_repositories": p_sum["fork_repositories"],
                "pages_enabled_repositories": p_sum["pages_enabled_repositories"],
                "total_commits_default_branch": p_sum["total_commits_default_branch"],
                "total_size_kb": p_sum["total_size_kb"],
                "total_stars": p_sum["total_stars"],
                "contributions_all_years": p_sum.get("contributions_all_years"),
                "latest_push_at": max(pushes) if pushes else None,
                "last_checked_at": primary_catalog["generated_at"],
                "error": None,
                "top_languages": p_sum.get("top_languages") or [],
                "repositories": sort_account_repos([
                    summarize_repo_for_accounts(r) for r in primary_catalog["repositories"]
                ]),
            }
            if p_acc.get("noreply_email") or acc.get("noreply_email"):
                primary_entry["noreply_email"] = p_acc.get("noreply_email") or acc.get("noreply_email")
            results.append(primary_entry)
        else:
            print(f"Checking linked account: {acc['login']}...", flush=True)
            results.append(fetch_linked_account_summary(acc, rest_token, graphql_token, auth_mode))

    contrib_values = [a["contributions_all_years"] for a in results if a["contributions_all_years"] is not None]
    summary = {
        "total_accounts": len(results),
        "accounts_with_catalog_repo": sum(1 for a in results if a.get("catalog_repo")),
        "accounts_with_catalog_api_v1": sum(1 for a in results if a["source_mode"] == "catalog_api_v1"),
        "accounts_with_legacy_catalog": sum(1 for a in results if a["source_mode"] == "legacy_repositories_json"),
        "accounts_fallback_github_api": sum(1 for a in results if a["source_mode"] == "github_api"),
        "accounts_unavailable": sum(1 for a in results if a["source_mode"] == "unavailable"),
        "total_public_repositories": sum(a["public_repositories"] for a in results),
        "total_commits_default_branch": sum(a["total_commits_default_branch"] or 0 for a in results),
        "total_size_kb": sum(a["total_size_kb"] or 0 for a in results),
        "total_contributions_all_years": sum(contrib_values) if contrib_values else None,
    }

    return {
        "schema_version": 1,
        "api_spec": API_SPEC_URL,
        "generated_at": utc_now_iso(),
        "hub_account": hub_login,
        "schedule": {
            "cadence": (registry.get("schedule") or {}).get("cadence", "monthly"),
            "cron": (registry.get("schedule") or {}).get("cron"),
        },
        "summary": summary,
        "accounts": results,
    }


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{json.dumps(payload, indent=2)}\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", default="kreier", help="Primary GitHub account login.")
    parser.add_argument("--output-dir", default="_site", type=Path, help="Built site directory.")
    parser.add_argument("--accounts-file", default="data/accounts.json", type=Path, help="Account registry JSON.")
    parser.add_argument("--status-cache-url", default=DEFAULT_STATUS_CACHE_URL, help="status-api cache URL.")
    parser.add_argument("--skip-status-cache", action="store_true", help="Skip kreier/status-api enrichment.")
    parser.add_argument("--skip-contributions", action="store_true", help="Skip GraphQL contributions fetch.")
    parser.add_argument("--skip-accounts", action="store_true", help="Skip multi-account overview.")
    args = parser.parse_args()

    rest_token, graphql_token, auth_mode = resolve_tokens()
    if not rest_token:
        print("Warning: No GitHub token found; REST calls will be unauthenticated and GraphQL skipped.", file=sys.stderr)

    registry: dict[str, Any] = {}
    if args.accounts_file.is_file():
        registry = json.loads(args.accounts_file.read_text(encoding="utf-8"))

    primary_meta = next(
        (a for a in (registry.get("accounts") or []) if a.get("login", "").lower() == args.owner.lower()),
        None,
    )
    schedule = registry.get("schedule") or {"cadence": "monthly", "cron": "27 4 1 * *"}

    include_accounts = not args.skip_accounts and bool(registry.get("accounts"))
    status_cache_url = None if args.skip_status_cache else args.status_cache_url

    print(f"Building catalog for {args.owner}...", flush=True)
    catalog_payload, contributions_payload = build_primary_catalog(
        args.owner,
        primary_meta,
        schedule,
        status_cache_url,
        rest_token,
        graphql_token,
        auth_mode,
        include_accounts_link=include_accounts,
        include_contributions=not args.skip_contributions,
    )

    api_dir = args.output_dir / "api" / "v1"
    write_json(api_dir / "catalog.json", catalog_payload)
    print(
        f"Wrote {api_dir / 'catalog.json'} "
        f"({catalog_payload['summary']['public_repositories']} repos, "
        f"{catalog_payload['summary']['total_commits_default_branch']} commits)",
        flush=True,
    )

    if contributions_payload:
        write_json(api_dir / "contributions.json", contributions_payload)
        print(
            f"Wrote {api_dir / 'contributions.json'} "
            f"({contributions_payload['totals']['total_contributions']} contributions across "
            f"{len(contributions_payload['years'])} years)",
            flush=True,
        )

    if include_accounts:
        accounts_payload = build_accounts_overview(
            registry,
            catalog_payload,
            contributions_payload,
            rest_token,
            graphql_token,
            auth_mode,
        )
        write_json(api_dir / "accounts.json", accounts_payload)
        print(
            f"Wrote {api_dir / 'accounts.json'} "
            f"({accounts_payload['summary']['total_accounts']} accounts, "
            f"{accounts_payload['summary']['total_public_repositories']} public repos total)",
            flush=True,
        )


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

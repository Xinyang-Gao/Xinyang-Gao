#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Aggregate GitHub account data and write it back into README.md.

Usage::

    python scripts/update_profile_stats.py --user Xinyang-Gao
    python scripts/update_profile_stats.py --user Xinyang-Gao --include-forks

Required paired markers in README.md::

    <!-- STATS_SUMMARY:START --> ... <!-- STATS_SUMMARY:END -->
    <!-- LANG_STATS:START -->   ... <!-- LANG_STATS:END -->
    <!-- PINNED_REPOS:START --> ... <!-- PINNED_REPOS:END -->   # requires GITHUB_TOKEN

Optional ``GITHUB_TOKEN`` enables the 5000 req/h quota
and is required for fetching pinned repos.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

API = "https://api.github.com"
ACCEPT = "application/vnd.github+json"
API_VERSION = "2022-11-28"
UA = "xinyang-profile-readme-updater"

# Rendering principle:
# Key numbers use native Markdown tables and Mermaid charts - no third-party image services.
# The stats blocks are generated here; README only needs the paired markers.
# Key numbers use native Markdown tables and Mermaid charts — no third-party image services.
# The stats blocks are generated here; README only needs the paired markers.


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def http_json(url: str, token: str | None = None, tries: int = 4) -> dict | list:
    """Call the GitHub REST API; automatically waits and retries on rate limits."""
    for attempt in range(tries):
        req = urllib.request.Request(
            url,
            headers={
                "Accept": ACCEPT,
                "User-Agent": UA,
                "X-GitHub-Api-Version": API_VERSION,
            },
        )
        if token:
            req.add_header("Authorization", f"Bearer {token}")

        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            if attempt == tries - 1:
                raise RuntimeError(
                    f"GET {url} failed: HTTP {err.code} {err.reason}"
                ) from err
            if err.code in (403, 429):
                wait = rate_limit_wait_seconds(err.headers, attempt)
                print(f"  ! Rate limited, retrying in {wait}s", flush=True)
                time.sleep(wait)
            elif 500 <= err.code < 600:
                print(f"  ! Server error {err.code}, retrying in {5 * (attempt + 1)}s", flush=True)
                time.sleep(5 * (attempt + 1))
            else:
                raise
        except (urllib.error.URLError, TimeoutError) as err:
            if attempt == tries - 1:
                raise
            print(f"  ! Network error ({err}), retrying in {5 * (attempt + 1)}s", flush=True)
            time.sleep(5 * (attempt + 1))
    raise RuntimeError("unreachable")


def rate_limit_wait_seconds(headers, attempt: int) -> int:
    reset = headers.get("X-RateLimit-Reset")
    if reset and str(reset).isdigit():
        delta = int(reset) - int(time.time())
        if delta > 0:
            return min(delta + 2, 300)
    return min(15 * (attempt + 1), 300)


def paginate(path: str, token: str | None = None) -> list:
    """Follow pagination until all pages have been fetched."""
    items: list = []
    page = 1
    sep = "&" if "?" in path else "?"
    while True:
        data = http_json(f"{API}{path}{sep}per_page=100&page={page}", token)
        if not isinstance(data, list) or not data:
            break
        items.extend(data)
        if len(data) < 100:
            break
        page += 1
    return items


# --------------------------------------------------------------------------- #
# Formatting
# --------------------------------------------------------------------------- #
def human_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} GB"


def fmt_percent(value: float) -> str:
    return f"{value:.1f}%"


def mermaid_label(text: str) -> str:
    """Quote and escape labels so names like C++ or Visual Basic .NET stay valid."""
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"') + '"'


def table_cell(text: str) -> str:
    """Escape pipes and newlines inside a Markdown table cell."""
    return str(text).replace("|", "\\|").replace("\n", " ").strip()


# --------------------------------------------------------------------------- #
# Data collection
# --------------------------------------------------------------------------- #
def collect(user: str, token: str | None, include_forks: bool) -> dict:
    print(f"-> Reading user: @{user}", flush=True)
    profile = http_json(f"{API}/users/{user}", token)

    print("-> Reading repository list", flush=True)
    repos = paginate(f"/users/{user}/repos", token)

    targets = repos if include_forks else [r for r in repos if not r.get("fork")]
    print(
        f"  Total {len(repos)} public repos, "
        f"{len(targets)} used for stats",
        flush=True,
    )

    print("-> Aggregating language bytes", flush=True)
    lang_bytes: dict[str, int] = {}
    lang_repos: dict[str, set[str]] = {}
    total_bytes = 0
    for idx, repo in enumerate(targets, 1):
        name = repo["name"]
        try:
            langs = http_json(f"{API}/repos/{user}/{name}/languages", token)
        except RuntimeError as err:
            print(f"  ! Skipping {name}: {err}", flush=True)
            continue
        if not langs:
            continue
        for language, value in langs.items():
            lang_bytes[language] = lang_bytes.get(language, 0) + value
            lang_repos.setdefault(language, set()).add(name)
            total_bytes += value
        if idx % 10 == 0:
            print(f"  - Processed {idx}/{len(targets)}", flush=True)
        time.sleep(0.05)

    commits = None
    try:
        search = http_json(
            f"{API}/search/commits?q={urllib.parse.quote('author:' + user)}&per_page=1",
            token,
        )
        commits = int(search.get("total_count", 0))
    except RuntimeError as err:
        print(f"  ! Failed to fetch commit count: {err}", flush=True)

    return {
        "profile": profile,
        "repos": repos,
        "targets": targets,
        "lang_bytes": lang_bytes,
        "lang_repos": lang_repos,
        "total_bytes": total_bytes,
        "commits": commits,
    }


def fetch_pinned(user: str, token: str) -> list[dict]:
    """Read the repositories pinned to the profile (GraphQL, requires a token)."""
    query = """
    query Pinned($login: String!) {
      user(login: $login) {
        pinnedItems(first: 6, types: [REPOSITORY]) {
          nodes {
            ... on Repository {
              name
              description
              url
              stargazerCount
              forkCount
              primaryLanguage { name }
            }
          }
        }
      }
    }
    """
    try:
        payload = json.dumps({"query": query, "variables": {"login": user}}).encode("utf-8")
        req = urllib.request.Request(
            f"{API}/graphql",
            data=payload,
            method="POST",
            headers={
                "Accept": ACCEPT,
                "User-Agent": UA,
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as err:  # noqa: BLE001
        print(f"  ! GraphQL request failed: {err}", flush=True)
        return []

    if data.get("errors"):
        print(f"  ! GraphQL returned error: {data['errors'][0].get('message')}", flush=True)
        return []
    return (data.get("data", {}).get("user") or {}).get("pinnedItems", {}).get("nodes", [])


# --------------------------------------------------------------------------- #
# Section rendering
# --------------------------------------------------------------------------- #
def render_stats_summary(data: dict, updated_at: str) -> str:
    """Use a native Markdown table: no external assets, readable on mobile too."""
    profile = data["profile"]
    repos = data["repos"]
    targets = data["targets"]

    forks = sum(1 for r in repos if r.get("fork"))
    stars = sum(int(r.get("stargazers_count", 0)) for r in targets)
    forks_received = sum(int(r.get("forks_count", 0)) for r in targets)
    commits = data["commits"]

    joined = profile.get("created_at", "")[:10]
    followers = profile.get("followers", 0)
    following = profile.get("following", 0)
    gists = profile.get("public_gists", 0)

    items = [
        ("Public Repos", len(repos)),
        ("Own Repos", len(targets)),
    ]
    if forks:
        items.append(("Forks", forks))
    if stars:
        items.append(("Stars", stars))
    if forks_received:
        items.append(("Forked by", forks_received))
    if commits is not None:
        items.append(("Commits", commits))
    items.append(("Followers", followers))

    lines = ["| Metric | Value |", "| :--- | ---: |"]
    for label, value in items:
        lines.append(f"| {label} | {value} |")

    meta = (
        f"<sub>Joined **{joined}** · Followers **{followers}** · Following **{following}**"
        + (f" · Gists **{gists}**" if gists else "")
        + f" · Synced at {updated_at} (UTC+8)</sub>"
    )
    lines += ["", meta]
    return "\n".join(lines)


def render_lang_stats(data: dict, updated_at: str) -> str:
    """A native Mermaid pie chart plus an exact data table, replacing ASCII bars and badges."""
    lang_bytes = data["lang_bytes"]
    lang_repos = data["lang_repos"]
    total = data["total_bytes"]
    targets = data["targets"]

    if not lang_bytes:
        return "_No language data to report yet._"

    ordered = sorted(lang_bytes.items(), key=lambda kv: kv[1], reverse=True)

    lines = [
        f"**Total own-repo code: `{human_size(total)}`**"
        f" ({total:,} bytes)",
        "",
        f"Covering **{len(ordered)}** languages"
        f" · Scope: **{len(targets)}** non-fork repos",
        "",
        "```mermaid",
        "pie showData",
        "    title Language share (KB)",
    ]

    # Show at most 8 slices; fold the rest into "Others" so the pie stays accurate.
    top = ordered[:8]
    rest = ordered[8:]
    for language, value in top:
        kb = max(round(value / 1024, 2), 0.01)  # Mermaid accepts positive values only
        lines.append(f"    {mermaid_label(language)} : {kb:.2f}")
    if rest:
        kb = max(round(sum(v for _, v in rest) / 1024, 2), 0.01)
        lines.append(f'    "Others" : {kb:.2f}')

    lines += [
        "```",
        "",
        "| Language | Share | Size | Repos |",
        "| :--- | ---: | ---: | ---: |",
    ]
    for language, value in ordered:
        percent = value / total * 100 if total else 0.0
        lines.append(
            f"| **{table_cell(language)}** | {fmt_percent(percent)}"
            f" | {human_size(value)} | {len(lang_repos.get(language, ()))} |"
        )
    lines += ["", f"<sub>Last updated {updated_at} (UTC+8)</sub>"]
    return "\n".join(lines)


def render_pinned(nodes: list[dict]) -> str | None:
    """A table keeps long descriptions from being merged into the heading paragraph."""
    if not nodes:
        return None
    lines = [
        "| Repo | Language | ★ | Description |",
        "| :--- | :--- | ---: | :--- |",
    ]
    for node in nodes:
        language = (node.get("primaryLanguage") or {}).get("name")
        stars = node.get("stargazerCount", 0)
        description = table_cell(node.get("description") or "") or "—"
        lang_cell = f"`{language}`" if language else "—"
        star_cell = str(stars) if stars else "—"
        lines.append(
            f"| **[{node['name']}]({node['url']})**"
            f" | {lang_cell} | {star_cell} | {description} |"
        )
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Write back to README
# --------------------------------------------------------------------------- #
def replace_block(text: str, name: str, body: str | None) -> str:
    """Replace the content between <!-- NAME:START --> and <!-- NAME:END -->."""
    if body is None:
        return text
    pattern = re.compile(
        rf"(?s)(<!--\s*{name}:START\s*-->)(.*?)(<!--\s*{name}:END\s*-->)"
    )
    match = pattern.search(text)
    if not match:
        print(f"  ! Block {name} not found in README, skipped", flush=True)
        return text
    return f"{match.group(1)}\n{body}\n{match.group(3)}".join(
        [text[: match.start()], text[match.end():]]
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Update GitHub stats blocks in README"
    )
    parser.add_argument("--user", default="Xinyang-Gao", help="GitHub username")
    parser.add_argument("--readme", default="README.md", help="path to README")
    parser.add_argument(
        "--include-forks",
        action="store_true",
        help="include fork repos in stats",
    )
    parser.add_argument("--token", default=os.environ.get("GITHUB_TOKEN"), help="GitHub Token")
    args = parser.parse_args()

    token = (args.token or "").strip() or None
    print(
        "Auth: " + ("Token" if token else "Anonymous (60 req/h)"),
        flush=True,
    )

    data = collect(args.user, token, args.include_forks)
    updated_at = datetime.fromtimestamp(
        datetime.now(timezone.utc).timestamp(), tz=timezone(timedelta(hours=8))
    ).strftime("%Y-%m-%d %H:%M")

    pinned = fetch_pinned(args.user, token) if token else []
    if token and not pinned:
        print("  - No pinned repos, keeping existing content", flush=True)

    with open(args.readme, "r", encoding="utf-8", newline="\n") as fh:
        original = fh.read()

    text = replace_block(original, "STATS_SUMMARY", render_stats_summary(data, updated_at))
    text = replace_block(text, "LANG_STATS", render_lang_stats(data, updated_at))
    text = replace_block(text, "PINNED_REPOS", render_pinned(pinned))

    if text == original:
        print("-> No changes in README", flush=True)
        return 0

    with open(args.readme, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    print("-> README updated", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
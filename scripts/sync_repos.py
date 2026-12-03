#!/usr/bin/env python3
"""Sync public GitHub repositories into data/projects.json for the portfolio.

Deterministic by design: same API state -> byte-identical output.
Stdlib only (urllib + json), so no installs in CI.

Usage:
    python3 scripts/sync_repos.py              # write data/projects.json
    python3 scripts/sync_repos.py --dry-run    # print, do not write
    python3 scripts/sync_repos.py --check      # exit 1 if output would change

Auth: set GITHUB_TOKEN (optional; 60 req/h unauthenticated is plenty for one user).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "data" / "repos.json"
OUTPUT = ROOT / "data" / "projects.json"
API = "https://api.github.com"
MAX_PAGES = 5

# Languages with repo names that deserve nicer display (optional polish only).
TAG_LANG = {
    "Shell": "Shell",
    "TypeScript": "TypeScript",
    "JavaScript": "JavaScript",
    "Python": "Python",
    "Java": "Java",
    "C": "C",
    "C++": "C/C++",
    "Kotlin": "Kotlin",
    "Rust": "Rust",
    "HTML": "HTML",
    "CSS": "CSS",
}


def die(msg: str, code: int = 1) -> None:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


def load_config() -> dict:
    try:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    except FileNotFoundError:
        die(f"missing config: {CONFIG}")
    except json.JSONDecodeError as exc:
        die(f"invalid JSON in {CONFIG}: {exc}")
    if not isinstance(cfg, dict) or not cfg.get("user"):
        die("config must be an object with a 'user' field")
    for key in ("featured", "excluded"):
        value = cfg.get(key, [])
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            die(f"config.{key} must be a list of strings")
    if not isinstance(cfg.get("overrides", {}), dict):
        die("config.overrides must be an object")
    if not isinstance(cfg.get("manual", []), list):
        die("config.manual must be a list")
    return cfg


def api_get(url: str, token: str | None) -> tuple[object, dict]:
    req = urllib.request.Request(url)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    req.add_header("User-Agent", "portfolio-sync/1.0")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read()
            headers = dict(resp.headers)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        die(f"GitHub API {exc.code} for {url}: {detail}")
    except urllib.error.URLError as exc:
        die(f"network error for {url}: {exc.reason}")
    try:
        return json.loads(body), headers
    except json.JSONDecodeError:
        die(f"API returned non-JSON for {url}")


def next_link(header_value: str | None) -> str | None:
    if not header_value:
        return None
    match = re.search(r'<([^>]+)>;\s*rel="next"', header_value)
    return match.group(1) if match else None


def fetch_repos(user: str, token: str | None) -> list[dict]:
    url = f"{API}/users/{user}/repos?per_page=100&sort=updated&type=owner"
    repos: list[dict] = []
    for _ in range(MAX_PAGES):
        data, headers = api_get(url, token)
        if not isinstance(data, list):
            die("expected a list of repositories from the API")
        repos.extend(r for r in data if isinstance(r, dict))
        url = next_link(headers.get("Link"))
        if not url:
            break
    if not repos:
        die(f"no repositories returned for user '{user}'")
    return repos


def sanitize(text: str | None, limit: int = 400) -> str:
    if not text:
        return ""
    text = " ".join(text.split())          # collapse newlines/whitespace
    text = re.sub(r"[\x00-\x1f\x7f]", "", text)
    return text[:limit].strip()


def build_entry(repo: dict, cfg: dict) -> dict:
    name = repo.get("name") or ""
    override = (cfg.get("overrides") or {}).get(name, {}) or {}
    lang = repo.get("language") or ""
    topics = [t for t in (repo.get("topics") or []) if isinstance(t, str)]

    tags: list[str] = []
    if isinstance(override.get("tags"), list):
        tags = [str(t) for t in override["tags"]]
    else:
        if lang:
            tags.append(TAG_LANG.get(lang, lang))
        tags.extend(t for t in topics[:3] if t.lower() not in {x.lower() for x in tags})

    updated = (repo.get("pushed_at") or repo.get("updated_at") or "")[:7]

    return {
        "name": name,
        "title": sanitize(override.get("title") or name, 60),
        "desc": sanitize(override.get("desc") or repo.get("description")),
        "tags": tags,
        "url": repo.get("html_url") or f"https://github.com/{cfg['user']}/{name}",
        "stars": int(repo.get("stargazers_count") or 0),
        "lang": lang,
        "updated": updated,
        "featured": name in cfg["featured"],
        "order": int(override.get("order") or 999),
        "private": False,
    }


def build_manual(entry: dict, index: int) -> dict:
    if not isinstance(entry, dict) or not entry.get("name"):
        die(f"config.manual[{index}] must be an object with a 'name'")
    return {
        "name": str(entry["name"]),
        "title": sanitize(entry.get("title") or entry["name"], 60),
        "desc": sanitize(entry.get("desc")),
        "tags": [str(t) for t in entry.get("tags") or []],
        "url": sanitize(entry.get("url"), 300),
        "stars": int(entry.get("stars") or 0),
        "lang": sanitize(entry.get("lang"), 30),
        "updated": sanitize(entry.get("updated"), 7),
        "featured": bool(entry.get("featured", False)),
        "order": int(entry.get("order") or 999),
        "private": bool(entry.get("private", True)),
    }


def sort_key(project: dict) -> tuple:
    return (project["order"], 0 if project["featured"] else 1, project["name"].lower())


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync GitHub repos into portfolio JSON")
    parser.add_argument("--dry-run", action="store_true", help="print output, do not write")
    parser.add_argument("--check", action="store_true", help="exit 1 if output would change")
    args = parser.parse_args()

    cfg = load_config()
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    user = cfg["user"]

    repos = fetch_repos(user, token)

    projects: list[dict] = []
    for repo in repos:
        name = repo.get("name")
        if not name:
            continue
        if name in cfg["excluded"]:
            continue
        if repo.get("private") or repo.get("visibility") not in (None, "public"):
            continue
        if repo.get("fork") and not cfg.get("includeForks"):
            continue
        if repo.get("archived") and not cfg.get("includeArchived"):
            continue
        projects.append(build_entry(repo, cfg))

    for i, entry in enumerate(cfg.get("manual", [])):
        projects.append(build_manual(entry, i))

    # dedupe by name, last write wins (manual can override a discovered repo)
    by_name: dict[str, dict] = {}
    for project in projects:
        by_name[project["name"].lower()] = project
    projects = sorted(by_name.values(), key=sort_key)

    payload = {
        "user": user,
        "count": len(projects),
        "projects": projects,
    }
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"

    if args.check:
        current = OUTPUT.read_text(encoding="utf-8") if OUTPUT.exists() else ""
        if current != text:
            die("data/projects.json is out of date (run: python3 scripts/sync_repos.py)", 1)
        print("data/projects.json is up to date")
        return

    if args.dry_run:
        print(text)
        return

    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(text, encoding="utf-8")
    print(f"wrote {OUTPUT.relative_to(ROOT)} — {len(projects)} projects")


if __name__ == "__main__":
    main()

"""Find releases published in the organization's public repositories and review each one once.

Private repositories are never reviewed: this repository is public, so its Actions logs
are too, and nothing about a private repository may appear in them.
"""
import json
import os
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path

from review import review, send

# Re-scan this far behind the previous run so releases indexed late are not missed;
# IDs already handled in that window are remembered and skipped.
OVERLAP = timedelta(hours=1)
# With no saved state (first run, or the cache expired), don't announce a backlog.
INITIAL_LOOKBACK = timedelta(hours=1)

QUERY = """query($org: String!, $after: String) {
  organization(login: $org) {
    repositories(first: 50, after: $after, isFork: false, isArchived: false, privacy: PUBLIC) {
      pageInfo { hasNextPage endCursor }
      nodes {
        databaseId nameWithOwner isPrivate
        releases(first: 10, orderBy: {field: CREATED_AT, direction: DESC}) {
          nodes { databaseId tagName isPrerelease isDraft publishedAt description url }
        }
      }
    }
  }
}"""


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def published_releases(org: str, token: str, request: Callable) -> list[dict]:
    """Return every non-draft release of the org's public, active, non-fork repositories as review events."""
    events, after = [], None
    while True:
        result = request("https://api.github.com/graphql",
                         {"query": QUERY, "variables": {"org": org, "after": after}},
                         {"Authorization": f"Bearer {token}", "User-Agent": "FalkorDB-release-marketing"},
                         "GitHub GraphQL")
        if result.get("errors") or not (result.get("data") or {}).get("organization"):
            raise RuntimeError("GitHub GraphQL query failed")
        repos = result["data"]["organization"]["repositories"]
        for repo in repos["nodes"]:
            if repo["isPrivate"]:  # the query asks for public ones; never log or review another
                continue
            for rel in repo["releases"]["nodes"]:
                if rel["isDraft"] or not rel["publishedAt"]:
                    continue
                events.append({
                    "published_at": parse_time(rel["publishedAt"]),
                    "repository": {"id": repo["databaseId"], "full_name": repo["nameWithOwner"]},
                    "release": {"id": rel["databaseId"], "tag_name": rel["tagName"],
                                "prerelease": rel["isPrerelease"], "body": rel["description"],
                                "html_url": rel["url"]},
                })
        if not repos["pageInfo"]["hasNextPage"]:
            return events
        after = repos["pageInfo"]["endCursor"]


def scan(env: Mapping[str, str], state: dict, now: datetime,
         request: Callable = send, reviewer: Callable = review) -> tuple[dict, int]:
    """Review releases published since the last run. Returns the new state and the failure count."""
    since = parse_time(env["SINCE"]) if env.get("SINCE") else (
        parse_time(state["since"]) - OVERLAP if state.get("since") else now - INITIAL_LOOKBACK)
    seen = {int(k): parse_time(v) for k, v in state.get("seen", {}).items()}
    dry_run = env.get("DRY_RUN") == "true"

    events = [e for e in published_releases(env["ORG"], env["GITHUB_TOKEN"], request)
              if e["published_at"] > since and e["release"]["id"] not in seen]
    print(f"{len(events)} new release(s) since {since.isoformat()}.")
    failures = 0
    for event in sorted(events, key=lambda e: e["published_at"]):
        name = f"{event['repository']['full_name']}@{event['release']['tag_name']}"
        print(f"::group::{name}")
        try:
            reviewer(event, env, request, dry_run=dry_run)
            seen[event["release"]["id"]] = event["published_at"]
        except Exception as error:  # keep going; unseen releases are retried within OVERLAP
            failures += 1
            print(f"::error::{name}: {error}")
        print("::endgroup::")

    cutoff = now - OVERLAP
    return {"since": now.isoformat(),
            "seen": {str(k): v.isoformat() for k, v in seen.items() if v >= cutoff}}, failures


if __name__ == "__main__":
    path = Path(os.environ["STATE_FILE"])
    state = json.loads(path.read_text()) if path.exists() else {}
    new_state, failed = scan(os.environ, state, datetime.now(timezone.utc))
    path.write_text(json.dumps(new_state))
    if failed:
        raise SystemExit(f"{failed} release review(s) failed")

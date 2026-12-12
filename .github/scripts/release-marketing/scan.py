"""Find releases published in the organization's public repositories and review each one once.

Private repositories are never reviewed: this repository is public, so its Actions logs
are too, and nothing about a private repository may appear in them.
"""
import json
import os
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path

from review import BufferRejection, UncertainDiscordDelivery, buffer_channels, queue_buffer, review, send

# Re-scan this far behind the previous run so releases indexed late are not missed;
# IDs already handled in that window are remembered and skipped.
OVERLAP = timedelta(hours=1)
# With no saved state (first run, or the cache expired), don't announce a backlog.
INITIAL_LOOKBACK = timedelta(hours=1)
# A release whose review failed is retried on every run for this long, even after it
# leaves the time window, and then given up with a warning.
RETRY_FOR = timedelta(hours=24)
# Four Copilot calls at the five-minute per-call timeout fit comfortably within
# the 30-minute job limit. Remaining releases stay eligible for the next run.
MAX_REVIEWS_PER_RUN = 4

# Releases can only be ordered by creation (commit) time, not publication time, so a
# release published today can sit behind many newer ones: read every page of them.
RELEASES = """releases(first: 100, after: $releasesAfter) {
          pageInfo { hasNextPage endCursor }
          nodes { databaseId tagName isPrerelease isDraft publishedAt description url }
        }"""
QUERY = """query($org: String!, $after: String, $releasesAfter: String) {
  organization(login: $org) {
    repositories(first: 25, after: $after, isFork: false, isArchived: false, privacy: PUBLIC) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id databaseId nameWithOwner isPrivate
        %s
      }
    }
  }
}""" % RELEASES
MORE_RELEASES = """query($id: ID!, $releasesAfter: String) {
  node(id: $id) {
    ... on Repository {
      %s
    }
  }
}""" % RELEASES


def parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("Timestamp must include a timezone, such as 2026-12-01T00:00:00Z")
    return parsed


def graphql(query: str, variables: dict, field: str, token: str, request: Callable) -> dict:
    """Run a GitHub GraphQL query and return data[field], failing on any error."""
    result = request("https://api.github.com/graphql", {"query": query, "variables": variables},
                     {"Authorization": f"Bearer {token}", "User-Agent": "FalkorDB-release-marketing"},
                     "GitHub GraphQL")
    if result.get("errors") or not (result.get("data") or {}).get(field):
        raise RuntimeError("GitHub GraphQL query failed")
    return result["data"][field]


def published_releases(org: str, token: str, request: Callable) -> list[dict]:
    """Return every non-draft release of the org's public, active, non-fork repositories as review events."""
    events, after = [], None
    while True:
        repos = graphql(QUERY, {"org": org, "after": after}, "organization", token, request)["repositories"]
        for repo in repos["nodes"]:
            if repo["isPrivate"]:  # the query asks for public ones; never log or review another
                continue
            releases = repo["releases"]
            while True:
                for rel in releases["nodes"]:
                    if rel["isDraft"] or not rel["publishedAt"]:
                        continue
                    events.append({
                        "published_at": parse_time(rel["publishedAt"]),
                        "repository": {"id": repo["databaseId"], "full_name": repo["nameWithOwner"]},
                        "release": {"id": rel["databaseId"], "tag_name": rel["tagName"],
                                    "prerelease": rel["isPrerelease"], "body": rel["description"],
                                    "html_url": rel["url"]},
                    })
                if not releases["pageInfo"]["hasNextPage"]:
                    break
                releases = graphql(MORE_RELEASES, {"id": repo["id"], "releasesAfter": releases["pageInfo"]["endCursor"]},
                                   "node", token, request)["releases"]
        if not repos["pageInfo"]["hasNextPage"]:
            return events
        after = repos["pageInfo"]["endCursor"]


def _deliver_buffer(channels: list[str], pending: dict[str, str], text: str, key: str,
                    request: Callable, save: Callable[[], None], *, prerelease: bool) -> bool:
    """Checkpoint per-channel outcomes. Return whether any delivery failed."""
    failed = False
    for index, channel in enumerate(channels, 1):
        if pending[channel] == "done":
            continue
        if pending[channel] == "sending":
            failed = True
            print(f"::error::Interrupted Buffer channel {index}; verify manually")
            pending[channel] = "done"
            save()
            continue
        pending[channel] = "sending"
        try:
            save()
        except Exception:
            pending[channel] = "pending"
            raise
        try:
            queue_buffer(channel, text, key, request, prerelease=prerelease)
        except BufferRejection as error:
            failed = True
            pending[channel] = "pending"
            save()
            print(f"::error::Buffer channel {index}: {error}; will retry")
            continue
        except Exception:
            failed = True
            print(f"::error::Buffer channel {index} delivery uncertain; verify manually")
        else:
            print(f"Queued announcement on Buffer channel {index}.")
        pending[channel] = "done"
        save()
    return failed


def scan(env: Mapping[str, str], state: dict, now: datetime,
         request: Callable = send, reviewer: Callable = review,
         checkpoint: Callable[[dict], None] | None = None) -> tuple[dict, int]:
    """Review a bounded batch and checkpoint completion state after each release."""
    # `since` is where this run's search starts. `stored_since` is the watermark kept while a
    # backlog remains; the next run searches from it minus OVERLAP, i.e. from `since` again.
    if env.get("SINCE"):
        since = parse_time(env["SINCE"])
    elif state.get("since"):
        since = parse_time(state["since"]) - OVERLAP
    else:
        since = now - INITIAL_LOOKBACK
    stored_since = since + OVERLAP
    seen = {int(k): parse_time(v) for k, v in state.get("seen", {}).items()}
    # Release ID -> when its review first failed; retried until RETRY_FOR has passed.
    retry = {int(k): parse_time(v) for k, v in state.get("retry", {}).items()}
    # Persisted before a Discord POST. If a runner disappears before confirming
    # delivery, the next run requires manual recovery instead of reposting.
    discord_attempted = {int(k): parse_time(v) for k, v in state.get("discord_attempted", {}).items()}
    discord_sent = set(map(int, state.get("discord_sent", [])))
    # Reuse the Chat draft on retries instead of calling Copilot and sending it again.
    chat_sent = {int(k): v for k, v in state.get("chat_sent", {}).items()}
    dry_run = env.get("DRY_RUN") == "true"
    channels = [] if dry_run else buffer_channels(env)
    # Retain terminal Buffer outcomes so configuration changes cannot requeue them.
    buffer_pending = {int(k): dict(v) for k, v in state.get("buffer_pending", {}).items()}

    def snapshot(watermark: datetime, keep_seen: dict) -> dict:
        live_retry = {k: v for k, v in retry.items() if now - v < RETRY_FOR}
        return {"since": watermark.isoformat(),
                "seen": {str(k): v.isoformat() for k, v in keep_seen.items()},
                # Also drops entries for releases that were deleted while waiting for a retry.
                "retry": {str(k): v.isoformat() for k, v in live_retry.items()},
                "discord_attempted": {str(k): v.isoformat() for k, v in discord_attempted.items()},
                "discord_sent": sorted(k for k in discord_sent if k in live_retry),
                "buffer_pending": {str(k): v.copy() for k, v in buffer_pending.items() if k in live_retry},
                "chat_sent": {str(k): v for k, v in chat_sent.items() if k in live_retry}}

    def save() -> None:
        if checkpoint:
            checkpoint(snapshot(stored_since, seen))

    events = [e for e in published_releases(env["ORG"], env["GITHUB_TOKEN"], request)
              if (e["published_at"] > since or e["release"]["id"] in retry
                  or e["release"]["id"] in discord_attempted)
              and e["release"]["id"] not in seen]
    print(f"{len(events)} new or retried release(s) since {since.isoformat()}.")

    # Give up on releases that have failed for RETRY_FOR here, not only when they win a
    # review slot, so a full batch can't silently restart their retry clock.
    for event in events:
        rid = event["release"]["id"]
        # A recorded Discord attempt must reach the manual-verification error below instead.
        if rid in retry and rid not in discord_attempted and now - retry[rid] >= RETRY_FOR:
            name = f"{event['repository']['full_name']}@{event['release']['tag_name']}"
            print(f"::warning::{name}: still failing after {RETRY_FOR // timedelta(hours=1)} hours; "
                  "giving up, review it by hand")
            del retry[rid]
            chat_sent.pop(rid, None)
            seen[rid] = event["published_at"]
    events = [e for e in events if e["release"]["id"] not in seen]

    # New releases first, then retries, so failing releases can't take every slot.
    failures = 0
    batch = sorted(events, key=lambda e: (e["release"]["id"] in retry, e["published_at"]))
    for event in batch[:MAX_REVIEWS_PER_RUN]:
        rid = event["release"]["id"]
        name = f"{event['repository']['full_name']}@{event['release']['tag_name']}"
        print(f"::group::{name}")

        def done() -> None:
            seen[rid] = event["published_at"]
            retry.pop(rid, None)
            discord_attempted.pop(rid, None)
            discord_sent.discard(rid)
            chat_sent.pop(rid, None)

        if rid in discord_attempted:
            print(f"::error::{name}: Discord delivery may have completed before the previous run ended; "
                  "verify the channel and recover manually")
            done()
            failures += 1
            print("::endgroup::")
            save()
            continue

        def before_discord() -> None:
            discord_attempted[rid] = now
            try:
                save()
            except Exception:
                discord_attempted.pop(rid, None)
                raise

        def after_chat(post: str) -> None:
            chat_sent[rid] = post
            retry.setdefault(rid, now)
            save()

        def after_discord() -> None:
            discord_sent.add(rid)
            discord_attempted.pop(rid, None)
            buffer_pending.setdefault(rid, dict.fromkeys(channels, "pending"))
            save()

        discord = bool(env.get("DISCORD_ANNOUNCEMENTS_WEBHOOK_URL"))
        try:
            needs_review = rid not in chat_sent or (discord and rid not in discord_sent)
            if dry_run or needs_review:
                reviewer(event, env, request, dry_run=dry_run,
                         before_discord=before_discord if discord else None,
                         after_chat=after_chat if discord or channels else None,
                         sent_post=chat_sent.get(rid),
                         after_discord=after_discord if discord and channels else None)
            if channels and rid in chat_sent and (not discord or rid in discord_sent):
                pending = buffer_pending.setdefault(rid, {})
                for channel in channels:
                    pending.setdefault(channel, "pending")
                text = f"{chat_sent[rid]}\n\n{event['release']['html_url']}"
                if _deliver_buffer(channels, pending, text, env["BUFFER_API_KEY"], request, save,
                                   prerelease=event["release"]["prerelease"]):
                    failures += 1
                if all(pending[channel] == "done" for channel in channels):
                    done()
            else:
                done()
        except UncertainDiscordDelivery as error:
            failures += 1
            done()
            print(f"::error::{name}: {error}")
        except Exception as error:  # keep going; the release is retried on later runs
            failures += 1
            print(f"::error::{name}: {error}")
            retry.setdefault(rid, now)
            discord_attempted.pop(rid, None)
        print("::endgroup::")
        save()

    cutoff = now - OVERLAP
    backlog = any(event["release"]["id"] not in seen for event in events)
    result = snapshot(stored_since if backlog else now,
                      seen if backlog else {k: v for k, v in seen.items() if v >= cutoff})
    if checkpoint:
        checkpoint(result)
    return result, failures


def save_state(path: Path, state: dict) -> None:
    """Atomically replace state so an interrupted write leaves the prior file intact."""
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with temporary.open("w") as output:
        json.dump(state, output)
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, path)


if __name__ == "__main__":
    path = Path(os.environ["STATE_FILE"])
    state = json.loads(path.read_text()) if path.exists() else {}
    new_state, failed = scan(os.environ, state, datetime.now(timezone.utc),
                             checkpoint=lambda saved: save_state(path, saved))
    save_state(path, new_state)
    if failed:
        raise SystemExit(f"{failed} release review(s) failed")

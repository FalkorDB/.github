import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from review import HTTPStatusError, UncertainDiscordDelivery, review
from scan import MAX_REVIEWS_PER_RUN, save_state, scan

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
ENV = {"ORG": "FalkorDB", "GITHUB_TOKEN": "t"}
BUFFER_ENV = {**ENV, "BUFFER_API_KEY": "test-key", "BUFFER_CHANNEL_IDS": "first, second,first",
              "MARKETING_GOOGLE_CHAT_WEBHOOK_URL": "https://chat.googleapis.com/v1/spaces/x/messages?key=k"}
QUEUED = {"data": {"createPost": {"__typename": "PostActionSuccess", "post": {"id": "123"}}}}


def release_page(releases, next_cursor=None):
    return {"pageInfo": {"hasNextPage": next_cursor is not None, "endCursor": next_cursor},
            "nodes": [{"databaseId": rid, "tagName": f"v{rid}", "isPrerelease": False, "isDraft": draft,
                       "publishedAt": at, "description": "notes", "url": f"https://x/{rid}"}
                      for rid, at, draft in releases]}


def graphql(*releases, private=False, next_cursor=None):
    return {"data": {"organization": {"repositories": {
        "pageInfo": {"hasNextPage": False, "endCursor": None},
        "nodes": [{"id": "R_1", "databaseId": 1, "nameWithOwner": "FalkorDB/new-repo", "isPrivate": private,
                   "releases": release_page(releases, next_cursor)}]}}}}


class ScanTest(unittest.TestCase):
    def test_reviews_only_new_published_releases_once(self):
        request = Mock(return_value=graphql(
            (1, "2026-12-10T11:50:00Z", False),   # new
            (2, "2026-12-10T11:20:00Z", False),   # inside overlap, already handled
            (3, "2026-12-10T11:55:00Z", True),    # draft
            (4, "2026-12-10T09:00:00Z", False)))  # before the window
        reviewer = Mock()
        state = {"since": "2026-12-10T11:30:00+00:00", "seen": {"2": "2026-12-10T11:20:00+00:00"}}
        new_state, failures = scan(ENV, state, NOW, request, reviewer)
        self.assertEqual([c.args[0]["release"]["id"] for c in reviewer.call_args_list], [1])
        self.assertEqual(failures, 0)
        self.assertEqual(new_state, {"since": NOW.isoformat(),
                                     "seen": {"1": "2026-12-10T11:50:00+00:00", "2": "2026-12-10T11:20:00+00:00"},
                                     "retry": {}, "discord_attempted": {}, "discord_sent": [],
                                     "chat_sent": {}, "buffer_pending": {}})

    def test_buffer_retries_only_rejected_channels_after_chat_and_discord(self):
        env = {**BUFFER_ENV, "DISCORD_ANNOUNCEMENTS_WEBHOOK_URL": "https://discord.com/api/webhooks/1/secret"}
        page = graphql((7, "2026-12-10T11:50:00Z", False))
        rejected = {"data": {"createPost": {"__typename": "LimitReachedError"}}}
        request = Mock(side_effect=[page, {}, {}, rejected, QUEUED, page, QUEUED])
        checkpoints = []
        with patch("review.draft_post", return_value="New graph import") as draft:
            state, failures = scan(env, {}, NOW, request, checkpoint=checkpoints.append)
            self.assertEqual(failures, 1)
            self.assertEqual(state["buffer_pending"], {"7": {"first": "pending", "second": "done"}})
            first_attempt = next(s for s in checkpoints if s["buffer_pending"].get("7", {}).get("first") == "sending")
            self.assertEqual(first_attempt["buffer_pending"]["7"], {"first": "sending", "second": "pending"})
            self.assertEqual(first_attempt["discord_attempted"], {})
            state, failures = scan(env, state, NOW + timedelta(minutes=30), request)
            draft.assert_called_once()
        self.assertEqual((failures, state["buffer_pending"]), (0, {}))
        self.assertIn("7", state["seen"])
        self.assertEqual([c.args[3] for c in request.call_args_list],
                         ["GitHub GraphQL", "Google Chat", "Discord", "Buffer", "Buffer", "GitHub GraphQL", "Buffer"])
        for call, channel in zip([request.call_args_list[i] for i in (3, 4, 6)], ["first", "second", "first"]):
            url, payload, headers, _ = call.args
            self.assertEqual(url, "https://api.buffer.com/")
            self.assertEqual(headers, {"Authorization": "Bearer test-key"})
            self.assertEqual(payload["variables"]["input"], {
                "channelId": channel, "text": "New graph import\n\nhttps://x/7",
                "schedulingType": "automatic", "mode": "addToQueue"})

    def test_bluesky_shortening_preserves_prerelease_status_and_url(self):
        page = graphql((7, "2026-12-10T11:50:00Z", False))
        page["data"]["organization"]["repositories"]["nodes"][0]["releases"]["nodes"][0]["isPrerelease"] = True
        lead = "FalkorDB adds graph imports."
        discovery = {"data": {"channel": {"service": "bluesky"}}}
        env = {**BUFFER_ENV, "BUFFER_CHANNEL_IDS": "first"}

        for label in ("", "Prerelease: ", "Pre-release: "):
            with self.subTest(label=label):
                draft = f"{label}{lead} {'Import large graphs directly. ' * 10}This is a prerelease."
                request = Mock(side_effect=[page, {}, discovery, QUEUED])
                with patch("review.draft_post", return_value=draft):
                    _, failures = scan(env, {}, NOW, request)

                self.assertEqual(failures, 0)
                text = request.call_args.args[1]["variables"]["input"]["text"]
                self.assertTrue(text.startswith(f"{label or 'Prerelease: '}{lead}"), text)
                self.assertTrue(text.endswith("\n\nhttps://x/7"))
                self.assertLessEqual(len(text), 300)

    def test_buffer_uncertain_or_interrupted_channel_is_not_reposted(self):
        page = graphql((7, "2026-12-10T11:50:00Z", False))
        for response in (TimeoutError("test-key"), {"errors": [{"message": "test-key"}]}, {},
                         {"data": {"createPost": {"__typename": "PostActionSuccess", "post": {}}}},
                         {"data": {"createPost": {"__typename": "UnexpectedError"}}}):
            request = Mock(side_effect=[page, {}, response, QUEUED])
            checkpoints = []
            with patch("review.draft_post", return_value="Import graphs"), patch("builtins.print") as log:
                state, failures = scan(BUFFER_ENV, {}, NOW, request, checkpoint=checkpoints.append)
                self.assertEqual(failures, 1)
                self.assertIn("7", state["seen"])
                self.assertNotIn("test-key", str(log.call_args_list))
                self.assertEqual(request.call_count, 4)
                resumed = Mock(side_effect=[page, QUEUED])
                state, failures = scan(BUFFER_ENV, checkpoints[1], NOW, resumed)
                self.assertEqual(failures, 1)
                self.assertEqual(resumed.call_count, 2)
                self.assertEqual(resumed.call_args.args[1]["variables"]["input"]["channelId"], "second")

    def test_buffer_checkpoints_explicit_rejection_before_continuing(self):
        page = graphql((7, "2026-12-10T11:50:00Z", False))
        for rejection, message in (
            ({"data": {"createPost": {"__typename": "SomeNewMutationError"}}},
             "Buffer rejected the post (SomeNewMutationError)"),
            ({"data": {"createPost": {"__typename": "Not a GraphQL name Error"}}},
             "Buffer rejected the post"),
            *(({"data": None, "errors": [{"extensions": {"code": code}}]},
               f"Buffer rejected the request ({code})")
              for code in ("UNAUTHORIZED", "FORBIDDEN", "NOT_FOUND", "RATE_LIMIT_EXCEEDED")),
        ):
            with self.subTest(rejection=rejection):
                checkpoints = []
                request = Mock(side_effect=[page, {}, rejection, SystemExit])
                with (patch("review.draft_post", return_value="Import graphs"),
                      patch("builtins.print") as printed, self.assertRaises(SystemExit)):
                    scan(BUFFER_ENV, {}, NOW, request, checkpoint=checkpoints.append)
                printed.assert_any_call(f"::error::Buffer channel 1: {message}; will retry")
                self.assertEqual(checkpoints[-2]["buffer_pending"]["7"],
                                 {"first": "pending", "second": "pending"})
                resumed = Mock(side_effect=[page, QUEUED])
                _, failures = scan(BUFFER_ENV, checkpoints[-1], NOW, resumed)
                self.assertEqual(failures, 1)  # the second request was interrupted
                self.assertEqual(resumed.call_args.args[1]["variables"]["input"]["channelId"], "first")

    def test_buffer_retry_includes_new_channels_without_reposting_to_completed_ones(self):
        page = graphql((7, "2026-12-10T11:50:00Z", False))
        env = {**BUFFER_ENV, "BUFFER_CHANNEL_IDS": "first,third"}
        state = {"retry": {"7": NOW.isoformat()}, "chat_sent": {"7": "Import graphs"},
                 "buffer_pending": {"7": {"first": "done", "second": "pending"}}}
        request = Mock(side_effect=[page, QUEUED])
        state, failures = scan(env, state, NOW, request)
        self.assertEqual(failures, 0)
        self.assertIn("7", state["seen"])
        self.assertEqual(request.call_args.args[1]["variables"]["input"]["channelId"], "third")

    def test_newly_configured_discord_delivers_saved_draft_before_buffer_retry(self):
        page = graphql((7, "2026-12-10T11:50:00Z", False))
        page["data"]["organization"]["repositories"]["nodes"][0]["releases"]["nodes"][0]["description"] = ""
        env = {**BUFFER_ENV, "DISCORD_ANNOUNCEMENTS_WEBHOOK_URL": "https://discord.com/api/webhooks/1/secret"}
        state = {"retry": {"7": NOW.isoformat()}, "chat_sent": {"7": "Import graphs"},
                 "buffer_pending": {"7": {"first": "done", "second": "pending"}}}
        checkpoints = []
        request = Mock(side_effect=[page, {}, SystemExit])
        with self.assertRaises(SystemExit):
            scan(env, state, NOW, request, checkpoint=checkpoints.append)
        self.assertEqual([c.args[3] for c in request.call_args_list], ["GitHub GraphQL", "Discord", "Buffer"])
        self.assertEqual(checkpoints[-2]["discord_attempted"], {})
        self.assertEqual(checkpoints[-2]["buffer_pending"]["7"], {"first": "done", "second": "pending"})
        resumed = Mock(side_effect=[page, QUEUED])
        _, failures = scan(env, checkpoints[-2], NOW, resumed)
        self.assertEqual(failures, 0)
        self.assertEqual([c.args[3] for c in resumed.call_args_list], ["GitHub GraphQL", "Buffer"])

    def test_buffer_requires_complete_config_and_never_sends_dry_runs_or_skips(self):
        for missing in ("BUFFER_API_KEY", "BUFFER_CHANNEL_IDS"):
            with self.assertRaisesRegex(ValueError, "BUFFER_CHANNEL_IDS"):
                scan({**BUFFER_ENV, missing: ""}, {}, NOW, Mock())
        for dry_run, post in (("true", "Import graphs"), ("false", "")):
            request = Mock(return_value=graphql((7, "2026-12-10T11:50:00Z", False)))
            with patch("review.draft_post", return_value=post):
                _, failures = scan({**BUFFER_ENV, "DRY_RUN": dry_run}, {}, NOW, request)
            self.assertEqual(failures, 0)
            request.assert_called_once()

    def test_failed_review_is_not_marked_handled_so_next_run_retries(self):
        request = Mock(return_value=graphql((1, "2026-12-10T11:50:00Z", False), (5, "2026-12-10T11:51:00Z", False)))
        reviewer = Mock(side_effect=[RuntimeError("Google Chat returned HTTP 500"), None])
        new_state, failures = scan(ENV, {}, NOW, request, reviewer)
        self.assertEqual(failures, 1)
        self.assertEqual(list(new_state["seen"]), ["5"])

    def test_failed_release_is_retried_after_it_leaves_the_window_until_it_succeeds(self):
        request = Mock(return_value=graphql((1, "2026-12-10T11:45:00Z", False)))
        reviewer = Mock(side_effect=RuntimeError("Google Chat returned HTTP 500"))
        state, now = {}, NOW
        for _ in range(6):  # three hours of failures: well past the one-hour window
            state, failures = scan(ENV, state, now, request, reviewer)
            self.assertEqual(failures, 1)
            now += timedelta(minutes=30)
        self.assertEqual(reviewer.call_count, 6)
        self.assertEqual(state["retry"], {"1": NOW.isoformat()})
        reviewer.side_effect = None
        state, failures = scan(ENV, state, now, request, reviewer)
        self.assertEqual((reviewer.call_count, failures, state["retry"]), (7, 0, {}))
        scan(ENV, state, now + timedelta(minutes=30), request, reviewer)
        self.assertEqual(reviewer.call_count, 7)  # handled; never reviewed again

    def test_release_still_failing_after_a_day_is_given_up_with_a_warning(self):
        request = Mock(return_value=graphql((1, "2026-12-09T11:45:00Z", False)))
        reviewer = Mock(side_effect=RuntimeError("Google Chat returned HTTP 500"))
        state = {"since": "2026-12-10T11:30:00+00:00", "retry": {"1": "2026-12-09T12:00:00+00:00"}}
        with patch("builtins.print") as printed:
            state, _ = scan(ENV, state, NOW, request, reviewer)
        self.assertEqual(state["retry"], {})
        self.assertIn("::warning::FalkorDB/new-repo@v1", " ".join(str(c) for c in printed.call_args_list))
        scan(ENV, state, NOW + timedelta(minutes=30), request, reviewer)
        reviewer.assert_not_called()  # given up before another (billed) attempt

    def test_reads_every_page_of_a_repositorys_releases(self):
        request = Mock(side_effect=[
            graphql(*[(rid, "2026-12-01T00:00:00Z", False) for rid in range(100, 200)], next_cursor="c1"),
            {"data": {"node": {"releases": release_page([(7, "2026-12-10T11:50:00Z", False)])}}},
        ])
        reviewer = Mock()
        scan(ENV, {}, NOW, request, reviewer)
        self.assertEqual(request.call_args.args[1]["variables"], {"id": "R_1", "releasesAfter": "c1"})
        self.assertEqual([c.args[0]["release"]["id"] for c in reviewer.call_args_list], [7])

    def test_only_public_repositories_are_queried_and_reviewed(self):
        request = Mock(return_value=graphql((1, "2026-12-10T11:50:00Z", False), private=True))
        reviewer = Mock()
        with patch("builtins.print") as printed:
            _, failures = scan(ENV, {}, NOW, request, reviewer)
        self.assertIn("privacy: PUBLIC", request.call_args.args[1]["query"])
        reviewer.assert_not_called()
        self.assertEqual(failures, 0)
        self.assertNotIn("new-repo", " ".join(str(c) for c in printed.call_args_list))

    def test_graphql_errors_fail_the_run(self):
        with self.assertRaises(RuntimeError):
            scan(ENV, {}, NOW, Mock(return_value={"errors": [{"message": "x"}]}), Mock())

    def test_manual_since_requires_timezone(self):
        request = Mock()
        with self.assertRaisesRegex(ValueError, "must include a timezone"):
            scan({**ENV, "SINCE": "2026-12-01T00:00:00"}, {}, NOW, request, Mock())
        request.assert_not_called()

    def test_review_batch_checkpoints_success_and_leaves_backlog_for_next_run(self):
        releases = [(rid, f"2026-12-10T11:{rid:02}:00Z", False) for rid in range(40, 46)]
        request = Mock(return_value=graphql(*releases))
        reviewer = Mock()
        checkpoints = []

        state, failures = scan(ENV, {}, NOW, request, reviewer, checkpoints.append)
        self.assertEqual(failures, 0)
        self.assertEqual(reviewer.call_count, MAX_REVIEWS_PER_RUN)
        self.assertEqual(state["since"], NOW.isoformat())  # next run searches from NOW - OVERLAP again
        self.assertEqual(len(state["seen"]), MAX_REVIEWS_PER_RUN)
        self.assertEqual(len(checkpoints), MAX_REVIEWS_PER_RUN + 1)
        self.assertIn("seen", checkpoints[-1])

        reviewer.reset_mock()
        state, failures = scan(ENV, state, NOW + timedelta(minutes=30), request, reviewer)
        self.assertEqual(failures, 0)
        self.assertEqual([call.args[0]["release"]["id"] for call in reviewer.call_args_list], [44, 45])
        self.assertEqual(state["since"], (NOW + timedelta(minutes=30)).isoformat())

    def test_first_run_reviews_only_the_initial_lookback(self):
        request = Mock(return_value=graphql((1, "2026-12-10T10:30:00Z", False), (2, "2026-12-10T11:10:00Z", False)))
        reviewer = Mock()
        scan(ENV, {}, NOW, request, reviewer)
        self.assertEqual([c.args[0]["release"]["id"] for c in reviewer.call_args_list], [2])

    def test_failing_retries_cannot_take_every_slot_from_a_new_release(self):
        retries = [(rid, f"2026-12-10T10:{rid:02}:00Z", False) for rid in range(10, 10 + MAX_REVIEWS_PER_RUN)]
        request = Mock(return_value=graphql(*retries, (99, "2026-12-10T11:50:00Z", False)))
        reviewer = Mock(side_effect=lambda event, *a, **k: event["release"]["id"] != 99 and 1 / 0)
        state = {"since": "2026-12-10T11:30:00+00:00",
                 "retry": {str(rid): "2026-12-10T10:30:00+00:00" for rid, _, _ in retries}}
        state, _ = scan(ENV, state, NOW, request, reviewer)
        self.assertEqual(reviewer.call_args_list[0].args[0]["release"]["id"], 99)
        self.assertIn("99", state["seen"])

    def test_expired_retry_is_given_up_with_a_warning_even_when_the_batch_is_full(self):
        new = [(rid, f"2026-12-10T11:{rid:02}:00Z", False) for rid in range(40, 40 + MAX_REVIEWS_PER_RUN)]
        request = Mock(return_value=graphql(*new, (7, "2026-12-09T11:00:00Z", False)))
        reviewer = Mock()
        state = {"since": "2026-12-10T11:30:00+00:00", "retry": {"7": "2026-12-09T11:30:00+00:00"}}
        with patch("builtins.print") as printed:
            state, _ = scan(ENV, state, NOW, request, reviewer)
        self.assertIn("::warning::FalkorDB/new-repo@v7", " ".join(str(c) for c in printed.call_args_list))
        self.assertNotIn(7, [c.args[0]["release"]["id"] for c in reviewer.call_args_list])
        self.assertEqual(state["retry"], {})

    def test_uncertain_discord_delivery_is_not_retried_automatically(self):
        env = {**ENV, "DISCORD_ANNOUNCEMENTS_WEBHOOK_URL": "https://discord.com/api/webhooks/1/secret"}
        request = Mock(return_value=graphql((7, "2026-12-10T11:50:00Z", False)))
        def fail_after_attempt(event, env, request, *, before_discord, **kwargs):
            before_discord()
            raise UncertainDiscordDelivery("verify channel manually")

        reviewer = Mock(side_effect=fail_after_attempt)
        checkpoints = []
        with patch("builtins.print") as printed:
            state, failures = scan(env, {}, NOW, request, reviewer, checkpoints.append)
        self.assertEqual(checkpoints[0]["discord_attempted"], {"7": NOW.isoformat()})
        self.assertEqual(failures, 1)
        self.assertEqual(state["seen"], {"7": "2026-12-10T11:50:00+00:00"})
        self.assertEqual(state["retry"], {})
        self.assertIn("verify channel manually", " ".join(str(c) for c in printed.call_args_list))

        reviewer.reset_mock()
        state, failures = scan(env, state, NOW + timedelta(minutes=30), request, reviewer)
        self.assertEqual(failures, 0)
        reviewer.assert_not_called()

    def test_explicit_discord_rejection_clears_attempt_marker_and_retries(self):
        env = {**ENV, "DISCORD_ANNOUNCEMENTS_WEBHOOK_URL": "https://discord.com/api/webhooks/1/secret"}
        request = Mock(return_value=graphql((7, "2026-12-10T11:50:00Z", False)))

        def reject_once(event, env, request, *, before_discord, **kwargs):
            before_discord()
            raise HTTPStatusError("Discord", 429)

        reviewer = Mock(side_effect=reject_once)
        checkpoints = []
        state, failures = scan(env, {}, NOW, request, reviewer, checkpoints.append)
        self.assertEqual(failures, 1)
        self.assertEqual(state["retry"], {"7": NOW.isoformat()})
        self.assertEqual(state["discord_attempted"], {})

        reviewer.side_effect = None
        reviewer.return_value = None
        reviewer.reset_mock()
        state, failures = scan(env, state, NOW + timedelta(minutes=30), request, reviewer)
        self.assertEqual(failures, 0)
        reviewer.assert_called_once()

    def test_discord_retry_reuses_sent_draft_without_repeating_copilot_or_chat(self):
        env = {**ENV, "DISCORD_ANNOUNCEMENTS_WEBHOOK_URL": "https://discord.com/api/webhooks/1/secret",
               "MARKETING_GOOGLE_CHAT_WEBHOOK_URL": "https://chat.googleapis.com/v1/spaces/x/messages?key=k"}
        graph = Mock(return_value=graphql((7, "2026-12-10T11:50:00Z", False)))
        ask = Mock(return_value='{"post": "FalkorDB adds vector search"}')
        discord_status = [429, None]

        def deliver(url, payload, headers, service):
            if service == "Discord" and (status := discord_status.pop(0)):
                raise HTTPStatusError("Discord", status)
            return {}

        delivery = Mock(side_effect=deliver)

        def reviewer(event, env, _request, **kwargs):
            review(event, env, delivery, ask=ask, **kwargs)

        with patch("builtins.print"):
            state, failures = scan(env, {}, NOW, graph, reviewer, lambda s: None)
            self.assertEqual(failures, 1)
            self.assertEqual(state["chat_sent"], {"7": "FalkorDB adds vector search"})
            state, failures = scan(env, state, NOW + timedelta(minutes=30), graph, reviewer, lambda s: None)
        self.assertEqual(failures, 0)
        ask.assert_called_once()
        self.assertEqual([c.args[3] for c in delivery.call_args_list], ["Google Chat", "Discord", "Discord"])
        self.assertEqual(delivery.call_args_list[2].args[1]["content"],
                         "FalkorDB adds vector search\n\nhttps://x/7")
        self.assertEqual(state["chat_sent"], {})
        self.assertIn("7", state["seen"])

    def test_sent_draft_is_dropped_when_discord_retries_expire(self):
        request = Mock(return_value=graphql((7, "2026-12-10T11:50:00Z", False)))
        state = {"since": NOW.isoformat(), "seen": {},
                 "retry": {"7": (NOW - timedelta(days=2)).isoformat()}, "chat_sent": {"7": "draft"}}
        reviewer = Mock()
        with patch("builtins.print"):
            state, _ = scan(ENV, state, NOW, request, reviewer)
        reviewer.assert_not_called()
        self.assertEqual(state["chat_sent"], {})

    def test_sent_draft_is_not_resent_to_chat_when_discord_is_unconfigured(self):
        request = Mock(return_value=graphql((7, "2026-12-10T11:50:00Z", False)))
        state = {"since": NOW.isoformat(), "seen": {}, "retry": {"7": NOW.isoformat()},
                 "chat_sent": {"7": "draft"}}
        reviewer = Mock()
        with patch("builtins.print"):
            state, failures = scan(ENV, state, NOW + timedelta(minutes=30), request, reviewer)
        reviewer.assert_not_called()
        self.assertEqual((failures, state["chat_sent"], state["retry"]), (0, {}, {}))
        self.assertIn("7", state["seen"])

    def test_interrupted_discord_attempt_is_flagged_for_manual_recovery(self):
        request = Mock(return_value={"data": {"organization": {"repositories": {
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": [{"id": "R_1", "databaseId": 1, "nameWithOwner": "FalkorDB/new-repo",
                       "isPrivate": False, "releases": release_page(
                           [(7, "2026-12-10T11:50:00Z", False)])}]}}}})
        state = {"since": (NOW - timedelta(minutes=30)).isoformat(), "seen": {}, "retry": {},
                 "discord_attempted": {"7": NOW.isoformat()}}
        reviewer = Mock()
        with patch("builtins.print") as printed:
            result, failures = scan(ENV, state, NOW, request, reviewer)
        reviewer.assert_not_called()
        self.assertEqual(failures, 1)
        self.assertIn("7", result["seen"])
        self.assertNotIn("7", result["discord_attempted"])
        self.assertIn("verify the channel", " ".join(str(c) for c in printed.call_args_list))

    def test_expired_retry_with_discord_attempt_still_requires_manual_recovery(self):
        request = Mock(return_value=graphql((7, "2026-12-10T11:50:00Z", False)))
        old = (NOW - timedelta(days=2)).isoformat()
        state = {"since": NOW.isoformat(), "seen": {}, "retry": {"7": old},
                 "discord_attempted": {"7": old}, "chat_sent": {"7": "draft"}}
        reviewer = Mock()
        with patch("builtins.print") as printed:
            result, failures = scan(ENV, state, NOW, request, reviewer)
        reviewer.assert_not_called()
        self.assertEqual(failures, 1)
        self.assertIn("7", result["seen"])
        output = " ".join(str(c) for c in printed.call_args_list)
        self.assertIn("verify the channel", output)
        self.assertNotIn("giving up", output)

    def test_failed_pre_send_checkpoint_rolls_back_marker_and_allows_retry(self):
        env = {**ENV, "DISCORD_ANNOUNCEMENTS_WEBHOOK_URL": "https://discord.com/api/webhooks/1/secret"}
        request = Mock(return_value=graphql((7, "2026-12-10T11:50:00Z", False)))

        def attempt_discord(event, env, request, *, before_discord, **kwargs):
            before_discord()

        reviewer = Mock(side_effect=attempt_discord)
        checkpoint = Mock(side_effect=[OSError("disk full"), None, None])
        state, failures = scan(env, {}, NOW, request, reviewer, checkpoint)
        self.assertEqual(failures, 1)
        self.assertEqual(state["retry"], {"7": NOW.isoformat()})
        self.assertEqual(state["discord_attempted"], {})

        reviewer.side_effect = None
        reviewer.return_value = None
        reviewer.reset_mock()
        state, failures = scan(env, state, NOW + timedelta(minutes=30), request, reviewer)
        self.assertEqual(failures, 0)
        reviewer.assert_called_once()

    def test_save_state_replaces_file_with_complete_json(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text('{"old": true}')
            save_state(path, {"since": NOW.isoformat(), "seen": {}, "retry": {}})
            self.assertEqual(json.loads(path.read_text())["since"], NOW.isoformat())
            self.assertEqual([p.name for p in path.parent.iterdir()], ["state.json"])


if __name__ == "__main__":
    unittest.main()

import json
import subprocess
import unittest
from unittest.mock import Mock, patch

from review import HTTPStatusError, MAX_PROMPT_BYTES, UncertainDiscordDelivery, ask_copilot, build_prompt, queue_buffer, review


class ReleaseReviewTest(unittest.TestCase):
    def setUp(self):
        self.event = {
            "repository": {"id": 1, "full_name": "FalkorDB/example"},
            "release": {"id": 2, "tag_name": "v1", "prerelease": False,
                        "body": "Add graph import", "html_url": "https://github.com/FalkorDB/example/releases/tag/v1"},
        }
        self.env = {"MARKETING_GOOGLE_CHAT_WEBHOOK_URL": "https://chat.googleapis.com/v1/spaces/example/messages?key=test&token=test"}

    def model(self, post):
        return Mock(return_value=json.dumps({"post": post}) + "\n")

    def test_buffer_shortens_only_bluesky_and_keeps_the_release_url(self):
        url = self.event["release"]["html_url"]
        lead = "Spring Data FalkorDB now supports constructor-based DTO projections."
        post = lead + " " + "More supported query capabilities " * 9
        original = post.rstrip() + "\n\n" + url

        for service, expected in (("bluesky", lead + "\n\n" + url), ("twitter", original)):
            with self.subTest(service=service):
                send = Mock(side_effect=[
                    {"data": {"channel": {"service": service}}},
                    {"data": {"createPost": {"__typename": "PostActionSuccess", "post": {"id": "post"}}}},
                ])
                queue_buffer("channel", original, "key", send)
                payload = send.call_args.args[1]
                self.assertEqual(payload["variables"]["input"]["text"], expected)
                self.assertEqual(send.call_count, 2)

    def test_buffer_counts_and_keeps_complete_bluesky_graphemes(self):
        suffix = "\n\n" + self.event["release"]["html_url"]
        emoji = "\U0001f469\u200d\U0001f4bb"
        body_limit = 300 - len(suffix)
        discovery = {"data": {"channel": {"service": "bluesky"}}}
        queued = {"data": {"createPost": {"__typename": "PostActionSuccess", "post": {"id": "post"}}}}

        for body_size in (body_limit, body_limit + 1):
            with self.subTest(body_size=body_size):
                over_limit = body_size > body_limit
                send = Mock(side_effect=[discovery, queued] if over_limit else [queued])
                queue_buffer("channel", emoji * body_size + suffix, "key", send)
                expected_body = emoji * (body_limit - 1) + "…" if over_limit else emoji * body_size
                self.assertEqual(send.call_args.args[1]["variables"]["input"]["text"], expected_body + suffix)

    def test_feature_posts_only_draft_and_release_link_to_chat(self):
        send, ask = Mock(return_value={}), self.model("Import your graph.")
        review(self.event, self.env, send, ask=ask)
        prompt = ask.call_args.args[0]
        self.assertEqual(json.loads(prompt.split("Release (JSON):\n")[1])["notes"], "Add graph import")
        self.assertNotIn("chat.googleapis.com", prompt)
        (chat,) = send.call_args_list
        self.assertEqual(chat.args[1]["text"], "Social post draft for marketing review\n\n"
                         "Import your graph.\n\nRelease: " + self.event["release"]["html_url"])
        self.assertEqual(chat.args[0], self.env["MARKETING_GOOGLE_CHAT_WEBHOOK_URL"])
        self.assertEqual(chat.args[2], {})

    def test_maintenance_skips_chat(self):
        send = Mock()
        review(self.event, self.env, send, ask=self.model(""))
        send.assert_not_called()

    def test_patch_draft_without_verbatim_feature_evidence_is_not_sent(self):
        self.event["release"]["body"] = "Bump the default dependency and fix CI hangs. Update workflow examples."
        env = {**self.env, "DISCORD_ANNOUNCEMENTS_WEBHOOK_URL": "https://discord.com/api/webhooks/1/secret"}
        for tag, evidence in (
            ("v1.0.2", {}),
            ("1.0.2-rc.1+build.2", {"feature_quote": ""}),
            ("v1.0.2", {"feature_quote": "Add a new CI command."}),
        ):
            with self.subTest(tag=tag, evidence=evidence):
                self.event["release"]["tag_name"] = tag
                send = Mock()
                ask = Mock(return_value=json.dumps({"post": "CI now runs reliably.", **evidence}))
                review(self.event, env, send, ask=ask)
                send.assert_not_called()

    def test_patch_can_announce_a_new_feature_with_evidence(self):
        feature = "- feat(import): Add CSV graph import from the command line."
        self.event["release"]["body"] = f"- Fix a logging issue.\n{feature}"
        post = "FalkorDB now imports CSV graphs from the command line."
        for tag in ("v1.0.2", "1.0.2-rc.1+build.2"):
            with self.subTest(tag=tag):
                self.event["release"]["tag_name"] = tag
                send = Mock(return_value={})
                ask = Mock(return_value=json.dumps({"post": post, "feature_quote": feature}))
                review(self.event, self.env, send, ask=ask)
                self.assertIn('"feature_quote"', ask.call_args.args[0].split("Release (JSON):\n")[0])
                send.assert_called_once()
                self.assertIn(post, send.call_args.args[1]["text"])

    def test_patch_accepts_generated_feature_bullets_and_common_list_markers(self):
        self.event["release"]["tag_name"] = "v1.0.2"
        post = "FalkorDB now imports CSV graphs."
        for heading, line in (
            ("### \u2728 New features\n",
             "- Add CSV graph import. ([#42](https://github.com/FalkorDB/example/pull/42))"),
            ("### New features ###\n", "- **CSV import**: Load graphs from CSV files."),
            ("### New features\n",
             "- **CSV import** \u2014 Add a CLI flag to change the default delimiter."),
            ("", "+ feat: Add CSV graph import."),
            ("", "1. feat: Add CSV graph import."),
            ("", "2) feat: Add CSV graph import."),
            ("", "feat: Add a CSV import command with a flag to change the default delimiter."),
        ):
            with self.subTest(line=line):
                self.event["release"]["body"] = f"{heading}{line}"
                send = Mock()
                ask = Mock(return_value=json.dumps({"post": post, "feature_quote": line}))
                review(self.event, self.env, send, ask=ask)
                send.assert_called_once()

    def test_patch_ignores_list_contained_fences_without_hiding_later_features(self):
        self.event["release"]["tag_name"] = "v1.0.2"
        example = "feat: Add CSV graph import."
        feature = "- Add CSV graph export."
        post = "FalkorDB adds CSV tools."
        for marker in ("- ", "1. "):
            indent = " " * len(marker)
            for fence in ("```", "~~~"):
                self.event["release"]["body"] = (
                    f"{marker}{fence}md\n{indent}{example}\n{indent}{fence}\n\n"
                    f"### \u2728 New features\n{feature}")
                for quote, expected in ((example, 0), (feature, 1)):
                    with self.subTest(marker=marker, fence=fence, quote=quote):
                        send = Mock()
                        ask = Mock(return_value=json.dumps({"post": post, "feature_quote": quote}))
                        review(self.event, self.env, send, ask=ask)
                        self.assertEqual(send.call_count, expected)

    def test_patch_rejects_maintenance_and_partial_feature_lines(self):
        self.event["release"]["tag_name"] = "v1.0.2"
        env = {**self.env, "DISCORD_ANNOUNCEMENTS_WEBHOOK_URL": "https://discord.com/api/webhooks/1/secret"}
        for line, quote in (
            ("Fix CI hangs.", "Fix CI hangs."),
            ("Bump dependencies.", "Bump dependencies."),
            ("Improve CI reliability.", "Improve CI reliability."),
            ("- feat: Fix CI hangs.", "- feat: Fix CI hangs."),
            ("- feat: Bump dependencies.", "- feat: Bump dependencies."),
            ("- feat: Improve CI reliability.", "- feat: Improve CI reliability."),
            ("- feat: Make CI run reliably.", "- feat: Make CI run reliably."),
            ("- feat: Improve import throughput.", "- feat: Improve import throughput."),
            ("- feat: Update workflow examples.", "- feat: Update workflow examples."),
            ("- feat: Change the default timeout.", "- feat: Change the default timeout."),
            ("- feat: Preserve existing configuration.", "- feat: Preserve existing configuration."),
            ("- feat: Refactor the parser.", "- feat: Refactor the parser."),
            ("- feat: Add CSV import and fix CI hangs.", "- feat: Add CSV import"),
            ("- Fix CI hangs.\n- feat: Add CSV import.", "feat: Add CSV import."),
            ("### \u2728 New features\n- Make CI run reliably.", "- Make CI run reliably."),
            ("### \u2728 New features\n- The timeout now defaults to 60 seconds.",
             "- The timeout now defaults to 60 seconds."),
            ("### New features\n- **Timeout**: Change the default timeout.",
             "- **Timeout**: Change the default timeout."),
            ("### New features\n- **Timeout** \u2014 Change the default timeout.",
             "- **Timeout** \u2014 Change the default timeout."),
            ("### New features\n- **Timeout:** Change the default timeout.",
             "- **Timeout:** Change the default timeout."),
            ("### \u2728 New features\n- Add a CLI.\n### Bug fixes\n- Add CSV import.", "- Add CSV import."),
            ("```md\n### \u2728 New features\n- Add CSV import.\n```", "- Add CSV import."),
        ):
            with self.subTest(line=line, quote=quote):
                self.event["release"]["body"] = line
                send = Mock()
                ask = Mock(return_value=json.dumps({"post": "CI now runs reliably.", "feature_quote": quote}))
                review(self.event, env, send, ask=ask)
                send.assert_not_called()

    def test_major_and_minor_releases_can_announce_improvements(self):
        post = "FalkorDB now handles large CSV imports faster."
        self.event["release"]["body"] = "Improve import throughput for large CSV files."
        for tag in ("v1.1.0", "v2.0.0-rc.1"):
            with self.subTest(tag=tag):
                self.event["release"]["tag_name"] = tag
                send = Mock(return_value={})
                review(self.event, self.env, send, ask=self.model(post))
                send.assert_called_once()

    def test_feature_is_announced_on_discord_after_chat_without_mentions(self):
        env = {**self.env, "DISCORD_ANNOUNCEMENTS_WEBHOOK_URL": "https://discord.com/api/webhooks/1/secret"}
        send = Mock(return_value={})
        checkpoint = Mock()
        review(self.event, env, send, ask=self.model("Import your graph."), before_discord=checkpoint)
        chat, discord = send.call_args_list
        checkpoint.assert_called_once_with()
        self.assertEqual(chat.args[3], "Google Chat")
        self.assertEqual(discord.args[0], "https://discord.com/api/webhooks/1/secret?wait=true")
        self.assertEqual(discord.args[1], {"content": "Import your graph.\n\n" + self.event["release"]["html_url"],
                                           "allowed_mentions": {"parse": []}})

    def test_chat_failure_never_reaches_discord(self):
        env = {**self.env, "DISCORD_ANNOUNCEMENTS_WEBHOOK_URL": "https://discord.com/api/webhooks/1/secret"}
        send = Mock(side_effect=RuntimeError("Google Chat returned HTTP 500"))
        with self.assertRaises(RuntimeError):
            review(self.event, env, send, ask=self.model("Import your graph."))
        send.assert_called_once()

    def test_non_discord_announcement_url_is_rejected(self):
        env = {**self.env, "DISCORD_ANNOUNCEMENTS_WEBHOOK_URL": "https://example.com/api/webhooks/1/secret"}
        send = Mock(return_value={})
        with self.assertRaisesRegex(ValueError, "Discord webhook"):
            review(self.event, env, send, ask=self.model("Import your graph."))
        send.assert_not_called()

    def test_invalid_discord_port_is_rejected_before_chat(self):
        for port in ("bad", "65536", "0"):
            with self.subTest(port=port):
                env = {**self.env, "DISCORD_ANNOUNCEMENTS_WEBHOOK_URL":
                       f"https://discord.com:{port}/api/webhooks/1/secret"}
                send = Mock()
                with self.assertRaisesRegex(ValueError, "Discord webhook"):
                    review(self.event, env, send, ask=self.model("Import your graph."))
                send.assert_not_called()

    def test_valid_discord_default_port_is_accepted(self):
        env = {**self.env, "DISCORD_ANNOUNCEMENTS_WEBHOOK_URL":
               "https://discord.com:443/api/webhooks/1/secret"}
        send = Mock(return_value={})
        review(self.event, env, send, ask=self.model("Import your graph."))
        self.assertIn("https://discord.com:443/api/webhooks/1/secret?wait=true",
                      [call.args[0] for call in send.call_args_list])

    def test_discord_delivery_error_is_uncertain_and_never_automatically_retried(self):
        env = {**self.env, "DISCORD_ANNOUNCEMENTS_WEBHOOK_URL": "https://discord.com/api/webhooks/1/secret"}
        send = Mock(side_effect=[{}, RuntimeError("connection lost")])
        checkpoint = Mock()
        with self.assertRaises(UncertainDiscordDelivery):
            review(self.event, env, send, ask=self.model("Import your graph."),
                   before_discord=checkpoint)
        checkpoint.assert_called_once_with()
        self.assertEqual([call.args[3] for call in send.call_args_list], ["Google Chat", "Discord"])

    def test_explicit_discord_rejection_is_not_misclassified_as_uncertain(self):
        env = {**self.env, "DISCORD_ANNOUNCEMENTS_WEBHOOK_URL": "https://discord.com/api/webhooks/1/secret"}
        send = Mock(side_effect=[{}, HTTPStatusError("Discord", 429)])
        with self.assertRaises(HTTPStatusError) as error:
            review(self.event, env, send, ask=self.model("Import your graph."))
        self.assertEqual(error.exception.status, 429)

    def test_discord_server_error_is_uncertain(self):
        env = {**self.env, "DISCORD_ANNOUNCEMENTS_WEBHOOK_URL": "https://discord.com/api/webhooks/1/secret"}
        send = Mock(side_effect=[{}, HTTPStatusError("Discord", 500)])
        with self.assertRaises(UncertainDiscordDelivery):
            review(self.event, env, send, ask=self.model("Import your graph."))

    def test_dry_run_never_reaches_chat(self):
        send = Mock()
        review(self.event, {**self.env, "MARKETING_GOOGLE_CHAT_WEBHOOK_URL": ""}, send, dry_run=True,
               ask=self.model("Import your graph."))
        send.assert_not_called()

    def test_dry_run_draft_cannot_issue_workflow_commands(self):
        with patch("builtins.print") as printed:
            review(self.event, self.env, Mock(), dry_run=True, ask=self.model("::error::injected"))
        lines = "\n".join(c.args[0] for c in printed.call_args_list).splitlines()
        token = lines[0].removeprefix("::stop-commands::")
        self.assertEqual(len(token), 32)
        self.assertEqual(lines[-1], f"::{token}::")
        self.assertIn("  ::error::injected", lines[1:-1])

    def test_empty_notes_skip_both_services(self):
        self.event["release"]["body"] = None
        send, ask = Mock(), Mock()
        review(self.event, self.env, send, ask=ask)
        send.assert_not_called()
        ask.assert_not_called()

    def test_unparseable_or_unsafe_draft_never_reaches_chat(self):
        for ask in [Mock(return_value="I can't help with that."), self.model("<users/all>"),
                    self.model("New in v2: see https://evil.example/claim"),
                    self.model("Try it at www.evil.example"),
                    self.model("Read the [docs](evil.example)"),
                    self.model("Join discord.gg/scam"), self.model("Open HXXP://x and ftp://y"),
                    self.model("Details at example.com/path"), self.model("Grab it from Evil.IO"),
                    self.model("Mail admin@sub.example.dev for access")]:
            with self.subTest(output=ask.return_value):
                send = Mock()
                with self.assertRaises(ValueError):
                    review(self.event, self.env, send, ask=ask)
                send.assert_not_called()

    def test_dotted_names_and_versions_are_not_mistaken_for_links(self):
        post = "FalkorDB v4.2.0 adds Node.js and Python 3.12 clients, e.g. for graph.query() and config.yaml."
        send = Mock(return_value={})
        review(self.event, self.env, send, ask=self.model(post))
        self.assertIn(post, send.call_args.args[1]["text"])

    def test_prompt_is_bounded_after_json_escaping(self):
        source = {"project": "FalkorDB/example", "tag": "v1", "prerelease": False,
                  "notes": "\U0001f600" * 20_000}
        prompt = build_prompt(source)
        self.assertLessEqual(len(prompt.encode("utf-8")), MAX_PROMPT_BYTES)
        payload = json.loads(prompt.split("Release (JSON):\n")[1])
        self.assertTrue(payload["notes_truncated"])

    @patch("review.subprocess.run", side_effect=subprocess.TimeoutExpired(
        ["copilot", "-p", "private release notes"], 300))
    def test_timeout_error_does_not_expose_prompt(self, run):
        with self.assertRaisesRegex(RuntimeError, "timed out") as error:
            ask_copilot("private release notes")
        self.assertNotIn("private release notes", str(error.exception))
        run.assert_called_once()

    @patch.dict("os.environ", {"PATH": "/bin", "HOME": "/tmp", "GITHUB_TOKEN": "actions-token",
                               "COPILOT_GITHUB_TOKEN": "wrong-token"}, clear=True)
    @patch("review.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "{}", ""))
    def test_cli_uses_actions_github_token_not_pat_token(self, run):
        ask_copilot("prompt")
        child_env = run.call_args.kwargs["env"]
        self.assertEqual(child_env["GITHUB_TOKEN"], "actions-token")
        self.assertNotIn("COPILOT_GITHUB_TOKEN", child_env)

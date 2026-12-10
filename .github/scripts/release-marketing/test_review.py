import json
import unittest
from unittest.mock import Mock

from review import review


class ReleaseReviewTest(unittest.TestCase):
    def setUp(self):
        self.event = {
            "repository": {"id": 1, "full_name": "FalkorDB/example", "private": False},
            "release": {"id": 2, "tag_name": "v1", "prerelease": False,
                        "body": "Add graph import", "html_url": "https://github.com/FalkorDB/example/releases/tag/v1"},
        }
        self.env = {"MARKETING_GOOGLE_CHAT_WEBHOOK_URL": "https://chat.googleapis.com/v1/spaces/example/messages?key=test&token=test"}

    def model(self, post):
        return Mock(return_value=json.dumps({"post": post}) + "\n")

    def test_feature_posts_only_draft_and_release_link_to_chat(self):
        send, ask = Mock(return_value={}), self.model("Import your graph.")
        review(self.event, self.env, send, ask=ask)
        prompt = ask.call_args.args[0]
        self.assertEqual(json.loads(prompt.split("Release (JSON):\n")[1])["notes"], "Add graph import")
        self.assertNotIn("chat.googleapis.com", prompt)
        (chat,) = send.call_args_list
        self.assertEqual(chat.args[1]["text"], "Social post draft for marketing review\n\n"
                         "Import your graph.\n\nRelease: " + self.event["release"]["html_url"])
        self.assertIn("&requestId=", chat.args[0])
        self.assertEqual(chat.args[2], {})

    def test_maintenance_skips_chat(self):
        send = Mock()
        review(self.event, self.env, send, ask=self.model(""))
        send.assert_not_called()

    def test_dry_run_never_reaches_chat(self):
        send = Mock()
        review(self.event, {**self.env, "MARKETING_GOOGLE_CHAT_WEBHOOK_URL": ""}, send, dry_run=True,
               ask=self.model("Import your graph."))
        send.assert_not_called()

    def test_empty_notes_skip_both_services(self):
        self.event["release"]["body"] = None
        send, ask = Mock(), Mock()
        review(self.event, self.env, send, ask=ask)
        send.assert_not_called()
        ask.assert_not_called()

    def test_unparseable_or_unsafe_draft_never_reaches_chat(self):
        for ask in [Mock(return_value="I can't help with that."), self.model("<users/all>")]:
            with self.subTest(output=ask.return_value):
                send = Mock()
                with self.assertRaises(ValueError):
                    review(self.event, self.env, send, ask=ask)
                send.assert_not_called()

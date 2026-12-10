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
        self.env = {"AZURE_OPENAI_ENDPOINT": "https://example.openai.azure.com",
                    "AZURE_OPENAI_API_KEY": "model-only",
                    "MARKETING_GOOGLE_CHAT_WEBHOOK_URL": "https://chat.googleapis.com/v1/spaces/example/messages?key=test&token=test"}

    def model(self, post):
        return {"status": "completed", "output": [{"type": "message", "content": [
            {"type": "output_text", "text": json.dumps({"post": post})}]}]}

    def test_feature_posts_only_draft_and_release_link_to_chat(self):
        send = Mock(side_effect=[self.model("Import your graph."), {}])
        review(self.event, self.env, send)
        model, chat = send.call_args_list
        self.assertEqual(json.loads(model.args[1]["input"])["notes"], "Add graph import")
        self.assertNotIn("chat.googleapis.com", str(model))
        self.assertEqual(chat.args[1]["text"], "Social post draft for marketing review\n\n"
                         "Import your graph.\n\nRelease: " + self.event["release"]["html_url"])
        self.assertIn("&requestId=", chat.args[0])
        self.assertEqual(chat.args[2], {})

    def test_maintenance_skips_chat(self):
        send = Mock(return_value=self.model(""))
        review(self.event, self.env, send)
        send.assert_called_once()

    def test_dry_run_never_reaches_chat(self):
        send = Mock(return_value=self.model("Import your graph."))
        review(self.event, {**self.env, "MARKETING_GOOGLE_CHAT_WEBHOOK_URL": ""}, send, dry_run=True)
        send.assert_called_once()

    def test_empty_notes_skip_both_services(self):
        self.event["release"]["body"] = None
        send = Mock()
        review(self.event, self.env, send)
        send.assert_not_called()

    def test_incomplete_or_unsafe_draft_never_reaches_chat(self):
        for result in [dict(self.model("partial"), status="incomplete"), self.model("<users/all>")]:
            with self.subTest(result=result):
                send = Mock(return_value=result)
                with self.assertRaises(ValueError):
                    review(self.event, self.env, send)
                send.assert_called_once()

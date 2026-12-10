import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from scan import scan

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
ENV = {"ORG": "FalkorDB", "GITHUB_TOKEN": "t"}


def graphql(*releases, private=False):
    return {"data": {"organization": {"repositories": {
        "pageInfo": {"hasNextPage": False, "endCursor": None},
        "nodes": [{"databaseId": 1, "nameWithOwner": "FalkorDB/new-repo", "isPrivate": private,
                   "releases": {"nodes": [
                       {"databaseId": rid, "tagName": f"v{rid}", "isPrerelease": False, "isDraft": draft,
                        "publishedAt": at, "description": "notes", "url": f"https://x/{rid}"}
                       for rid, at, draft in releases]}}]}}}}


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
                                     "seen": {"1": "2026-12-10T11:50:00+00:00", "2": "2026-12-10T11:20:00+00:00"}})

    def test_failed_review_is_not_marked_handled_so_next_run_retries(self):
        request = Mock(return_value=graphql((1, "2026-12-10T11:50:00Z", False), (5, "2026-12-10T11:51:00Z", False)))
        reviewer = Mock(side_effect=[RuntimeError("Google Chat returned HTTP 500"), None])
        new_state, failures = scan(ENV, {}, NOW, request, reviewer)
        self.assertEqual(failures, 1)
        self.assertEqual(list(new_state["seen"]), ["5"])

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


if __name__ == "__main__":
    unittest.main()

import unittest
from unittest.mock import patch
from bot import advisor

class TestAdvisor(unittest.TestCase):
    @patch("bot.advisor._gh_api_request")
    def test_commit_github_fix_success(self, mock_api):
        mock_api.return_value = {"commit": {"sha": "abcdef123456789"}}
        patch_dict = {
            "repo": "vmonkii/tlbot",
            "file_path": "bot/advisor.py",
            "sha": "123",
            "summary": "fix",
            "new_code": "print('hello')"
        }
        url = advisor.commit_github_fix(patch_dict)
        self.assertIn("commit/abcdef1", url)

    @patch("bot.advisor._gh_api_request")
    def test_commit_github_fix_empty_and_non_json(self, mock_api):
        mock_api.return_value = {"raw": "Internal Server Error"}
        patch_dict = {
            "repo": "vmonkii/tlbot",
            "file_path": "bot/advisor.py",
            "sha": "123",
            "summary": "fix",
            "new_code": "print('hello')"
        }
        url = advisor.commit_github_fix(patch_dict)
        self.assertTrue(url.startswith("https://github.com/vmonkii/tlbot"))

        mock_api.side_effect = Exception("network error")
        url2 = advisor.commit_github_fix(patch_dict)
        self.assertTrue(url2.startswith("https://github.com/vmonkii/tlbot"))

if __name__ == "__main__":
    unittest.main()

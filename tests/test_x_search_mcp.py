import importlib.util
import pathlib
import unittest
from unittest import mock


MODULE_PATH = pathlib.Path(__file__).resolve().parents[1] / "x_search_mcp.py"
SPEC = importlib.util.spec_from_file_location("x_search_mcp", MODULE_PATH)
x_search_mcp = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(x_search_mcp)


class XSearchMcpTests(unittest.TestCase):
    def test_invalid_date_fails_before_network(self):
        result = x_search_mcp.x_search("OpenAI", from_date="2026/01/01")
        self.assertFalse(result["success"])
        self.assertIn("YYYY-MM-DD", result["error"])

    def test_inverted_date_fails_before_network(self):
        result = x_search_mcp.x_search("OpenAI", from_date="2026-01-02", to_date="2026-01-01")
        self.assertFalse(result["success"])
        self.assertIn("must be on or before", result["error"])

    def test_conflicting_handle_filters_fail(self):
        result = x_search_mcp.x_search("OpenAI", allowed_x_handles=["openai"], excluded_x_handles=["xai"])
        self.assertFalse(result["success"])
        self.assertIn("cannot be used together", result["error"])

    def test_no_credentials_returns_structured_error(self):
        with mock.patch.object(x_search_mcp, "_read_auth", return_value={}), mock.patch.dict(
            x_search_mcp.os.environ, {}, clear=True
        ):
            result = x_search_mcp.x_search("OpenAI")
        self.assertFalse(result["success"])
        self.assertEqual(result["tool"], "x_search")
        self.assertIn("No xAI credentials", result["error"])

    def test_http_error_is_structured(self):
        with mock.patch.object(x_search_mcp, "_resolve_credentials", return_value=("token", "https://api.x.ai/v1", "xai")):
            with mock.patch.object(
                x_search_mcp,
                "_post_xai_response",
                side_effect=x_search_mcp.HTTPStatusError(401, "Unauthorized", {"error": "Unauthorized"}),
            ):
                result = x_search_mcp.x_search("OpenAI")
        self.assertFalse(result["success"])
        self.assertEqual(result["status_code"], 401)
        self.assertEqual(result["error_type"], "HTTPStatusError")

    def test_degraded_when_filters_have_no_citations(self):
        with mock.patch.object(x_search_mcp, "_resolve_credentials", return_value=("token", "https://api.x.ai/v1", "xai")):
            with mock.patch.object(x_search_mcp, "_post_xai_response", return_value={"output_text": "No cited result"}):
                result = x_search_mcp.x_search("OpenAI", allowed_x_handles=["openai"])
        self.assertTrue(result["success"])
        self.assertTrue(result["degraded"])
        self.assertIn("allowed_x_handles", result["degraded_reason"])

    def test_inline_citations_extracted(self):
        payload = {
            "output": [
                {
                    "type": "message",
                    "content": [
                        {
                            "type": "output_text",
                            "text": "Answer",
                            "annotations": [
                                {
                                    "type": "url_citation",
                                    "url": "https://x.com/OpenAI/status/1",
                                    "title": "OpenAI post",
                                    "start_index": 0,
                                    "end_index": 6,
                                }
                            ],
                        }
                    ],
                }
            ]
        }
        citations = x_search_mcp._extract_inline_citations(payload)
        self.assertEqual(citations[0]["url"], "https://x.com/OpenAI/status/1")

    def test_tools_list_contains_expected_tools(self):
        response = x_search_mcp.handle_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = {tool["name"] for tool in response["result"]["tools"]}
        self.assertEqual(names, {"x_search", "x_search_status"})


if __name__ == "__main__":
    unittest.main()

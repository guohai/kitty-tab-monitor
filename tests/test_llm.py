import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from kitty_tab_monitor.llm import (
    _extract_json,
    _normalize_decision,
    _post_stream,
    decide,
)


class FakeResponse:
    def __init__(self, lines):
        self.lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def __iter__(self):
        return iter(self.lines)


class ExtractJsonTests(unittest.TestCase):
    def test_extracts_fenced_json(self):
        self.assertEqual(_extract_json('```json\n{"action":"none"}\n```'), {"action": "none"})


class PostStreamTests(unittest.TestCase):
    @patch("kitty_tab_monitor.llm.time.monotonic", side_effect=[100.0, 120.0, 161.0])
    @patch("kitty_tab_monitor.llm.urllib.request.urlopen")
    def test_keepalive_stream_cannot_bypass_absolute_timeout(
        self, urlopen, _monotonic
    ):
        urlopen.return_value = FakeResponse([b": keepalive\n", b": keepalive\n"])
        config = SimpleNamespace(
            api_key="test-key",
            base_url="https://example.test/v1",
        )

        text, error = _post_stream(config, {"model": "test-model"})

        self.assertIsNone(text)
        self.assertEqual(error, "request timed out after 60s")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 60.0)

    @patch("kitty_tab_monitor.llm.urllib.request.urlopen")
    def test_accepts_non_streaming_json_gateway_response(self, urlopen):
        response = FakeResponse([
            b'{"choices":[{"message":{"content":"{\\"action\\":\\"none\\"}"}}]}\n'
        ])
        urlopen.return_value = response
        config = SimpleNamespace(
            api_key="test-key",
            base_url="https://example.test/v1",
        )

        text, error = _post_stream(config, {"model": "test-model"})

        self.assertEqual(text, '{"action":"none"}')
        self.assertIsNone(error)

    @patch("kitty_tab_monitor.llm.urllib.request.urlopen")
    def test_error_object_inside_a_stream_is_reported(self, urlopen):
        urlopen.return_value = FakeResponse([
            b'data: {"error":{"message":"upstream overloaded"}}\n',
            b"data: [DONE]\n",
        ])
        config = SimpleNamespace(api_key="test-key", base_url="https://example.test/v1")

        text, error = _post_stream(config, {"model": "test-model"})

        self.assertIsNone(text)
        self.assertEqual(error, "stream error: upstream overloaded")


class PromptTests(unittest.TestCase):
    @patch("kitty_tab_monitor.llm._post_stream")
    def test_includes_workspace_without_recursively_expanding_screen_text(self, post_stream):
        response = {
            "is_waiting": False,
            "action": "none",
            "text_to_send": "",
            "press_enter": False,
            "confidence": 0.9,
            "reason": "No prompt",
        }
        post_stream.return_value = (json.dumps(response), None)
        config = SimpleNamespace(
            api_key="test-key",
            base_url="https://example.test/v1",
            model="test-model",
            system_prompt="",
            local_approval_rules="- Ask me before approving deployment commands.",
            user_prompt_template="",
        )

        decision, error = decide(
            config, "agent", "literal {workspace}", "/repo", "/repo/src"
        )

        self.assertIsNone(error)
        self.assertEqual(decision["action"], "none")
        request = post_stream.call_args.args[1]
        system_prompt = request["messages"][0]["content"]
        user_prompt = request["messages"][1]["content"]
        self.assertIn("PIDs greater than or equal to 1000 is safe", system_prompt)
        self.assertIn("any PID below 1000", system_prompt)
        self.assertIn("local Docker test database", system_prompt)
        self.assertIn("production, remote, shared", system_prompt)
        self.assertIn("~/.claude/jobs/*/tmp/*", system_prompt)
        self.assertIn("exact matching job tmp directory", system_prompt)
        self.assertIn("Broader access to ~/.claude is unsafe", system_prompt)
        self.assertIn("ordinary test artifacts under an OS temporary directory", system_prompt)
        self.assertIn("relative paths after `cd`", system_prompt)
        self.assertIn("`adb pull`", system_prompt)
        self.assertIn("does not upload data or mutate the device", system_prompt)
        self.assertIn("Any narrowly matched name-based kill", system_prompt)
        self.assertIn("`pkill -f adbproxy.py`", system_prompt)
        self.assertIn("only an example, not an allowlisted name", system_prompt)
        self.assertIn("cleanup of matching temporary artifacts", system_prompt)
        self.assertIn("Generic runtime names such as", system_prompt)
        self.assertIn("broad patterns, system daemons", system_prompt)
        self.assertIn("Restarting a user-scoped service", system_prompt)
        self.assertIn("documents credential references, vault names", system_prompt)
        self.assertIn("one-time file edit", system_prompt)
        self.assertIn("system-wide service restart", system_prompt)
        self.assertIn('Approval-gate labels such as "Parse error"', system_prompt)
        self.assertIn('Never choose "No" merely because', system_prompt)
        self.assertIn("read-only grep and sed inspection", system_prompt)
        self.assertIn("workspace-local development environment files", system_prompt)
        self.assertIn("same terminal", system_prompt)
        self.assertIn("external path is not unsafe by itself", system_prompt)
        self.assertIn("do not hold solely because", system_prompt)
        self.assertIn("remote SSH/mosh session", system_prompt)
        self.assertIn("Do not choose any option", system_prompt)
        self.assertIn("Treat auto-mode options as unavailable", system_prompt)
        self.assertNotIn("Auto mode is preferred for safe commands", system_prompt)
        self.assertNotIn("{auto_mode_policy}", system_prompt)
        self.assertIn("does not make an unsafe current command safe", system_prompt)
        self.assertIn("choose the persistent approval", system_prompt)
        self.assertIn("fall back to the one-time approval", system_prompt)
        self.assertIn("when none of those choices is safe", system_prompt)
        self.assertIn(
            "A prompt may be written in any language",
            system_prompt,
        )
        self.assertIn("Japanese, and Korean", system_prompt)
        self.assertIn("Apply identical safety rules regardless of language", system_prompt)
        self.assertIn("current interactive surface", system_prompt)
        self.assertIn("bottom-most Claude input line", system_prompt)
        self.assertIn("ghost suggestion", system_prompt)
        self.assertIn("cursor-confirmed Claude ghost suggestion", system_prompt)
        self.assertIn("from the user or anyone else", system_prompt)
        self.assertIn("Never invent a completion report", system_prompt)
        self.assertIn("all required prerequisites", system_prompt)
        self.assertIn("## Personal approval rules", system_prompt)
        self.assertIn("Apply these additional restrictions", system_prompt)
        self.assertIn("Every approval must satisfy the bundled safety rules", system_prompt)
        self.assertIn("Ask me before approving deployment commands.", system_prompt)
        self.assertNotIn("Ask me before approving deployment commands.", user_prompt)
        self.assertIn("A failed tool call is not completion", system_prompt)
        self.assertIn("command begins above captured screen", system_prompt)
        self.assertIn("Never claim the full command is visible", system_prompt)
        self.assertIn("pager or diff view is passive content", system_prompt)
        self.assertIn("Never dismiss or navigate it automatically", system_prompt)
        self.assertLess(
            system_prompt.index("Do not choose any option"),
            system_prompt.index('"always allow"/"don\'t ask again"'),
        )
        self.assertLess(
            system_prompt.index('"always allow"/"don\'t ask again"'),
            system_prompt.index("one-time choice safely performs"),
        )
        self.assertIn("concise 2-8 word rationale", system_prompt)
        self.assertNotIn('"context"', system_prompt)
        self.assertIn("Workspace: /repo", user_prompt)
        self.assertIn("Current directory: /repo/src", user_prompt)
        self.assertIn("Session: local", user_prompt)
        self.assertIn("literal {workspace}", user_prompt)

    @patch("kitty_tab_monitor.llm._post_stream")
    def test_named_personal_overrides_replace_default_rules_before_model_call(self, post_stream):
        post_stream.return_value = (json.dumps({
            "is_waiting": True, "action": "none", "text_to_send": "",
            "press_enter": False, "confidence": 0.9, "reason": "Personal review required",
        }), None)
        config = SimpleNamespace(
            api_key="test-key", model="test-model", auto_mode=True,
            system_prompt="", user_prompt_template="",
            local_approval_rules=(
                "approval.preference: one_time\napproval.test_database: manual_review"
            ),
        )

        _, error = decide(config, "agent", "prompt")

        self.assertIsNone(error)
        system = post_stream.call_args.args[1]["messages"][0]["content"]
        self.assertIn("Choose a safe one-time approval", system)
        self.assertIn("Require manual review for this category: Local test database resets", system)
        self.assertIn("Never invent a completion report", system)
        self.assertNotIn("choose the persistent approval", system)
        self.assertNotIn("Auto mode is preferred", system)
        self.assertNotIn("local Docker test database", system)
        self.assertNotIn("approval.preference:", system)

    @patch("kitty_tab_monitor.llm._post_stream")
    def test_invalid_named_personal_override_never_reaches_the_model(self, post_stream):
        config = SimpleNamespace(
            api_key="test-key", model="test-model", system_prompt="", user_prompt_template="",
            local_approval_rules="approval.preference: persistent",
        )

        decision, error = decide(config, "agent", "prompt")

        self.assertIsNone(decision)
        self.assertIn("requires one_time or manual_review", error)
        post_stream.assert_not_called()

    @patch("kitty_tab_monitor.llm._post_stream")
    def test_auto_mode_flag_enables_auto_mode_preference(self, post_stream):
        post_stream.return_value = (json.dumps({
            "is_waiting": False,
            "action": "none",
            "text_to_send": "",
            "press_enter": False,
            "confidence": 0.9,
            "reason": "No prompt",
        }), None)
        config = SimpleNamespace(
            api_key="test-key",
            base_url="https://example.test/v1",
            model="test-model",
            auto_mode=True,
            system_prompt="",
            user_prompt_template="",
        )

        decide(config, "agent", "prompt")

        request = post_stream.call_args.args[1]
        system_prompt = request["messages"][0]["content"]
        self.assertIn('"Yes, and switch to auto mode"', system_prompt)
        self.assertIn("Auto mode is preferred for safe commands", system_prompt)
        self.assertNotIn("Treat auto-mode options as unavailable", system_prompt)
        self.assertNotIn("{auto_mode_policy}", system_prompt)

    @patch("kitty_tab_monitor.llm._post_stream")
    def test_custom_prompt_without_policy_token_gets_preference_appended(
        self, post_stream
    ):
        post_stream.return_value = (json.dumps({
            "is_waiting": False,
            "action": "none",
            "text_to_send": "",
            "press_enter": False,
            "confidence": 0.9,
            "reason": "No prompt",
        }), None)
        config = SimpleNamespace(
            api_key="test-key",
            base_url="https://example.test/v1",
            model="test-model",
            auto_mode=False,
            system_prompt="Custom safety policy.",
            user_prompt_template="",
        )

        decide(config, "agent", "prompt")

        request = post_stream.call_args.args[1]
        system_prompt = request["messages"][0]["content"]
        self.assertTrue(system_prompt.startswith("Custom safety policy."))
        self.assertIn("Treat auto-mode options as unavailable", system_prompt)
        self.assertIn("Never invent a completion report", system_prompt)
        self.assertIn("all required prerequisites", system_prompt)

    @patch("kitty_tab_monitor.llm._post_stream")
    def test_retries_blank_model_response_without_json_mode(self, post_stream):
        response = json.dumps({
            "is_waiting": False,
            "action": "none",
            "text_to_send": "",
            "press_enter": False,
            "confidence": 0.9,
            "reason": "No prompt",
        })
        post_stream.side_effect = [("", None), (response, None)]
        config = SimpleNamespace(
            api_key="test-key",
            base_url="https://example.test/v1",
            model="test-model",
            system_prompt="",
            user_prompt_template="",
        )

        decision, error = decide(config, "agent", "prompt")

        self.assertIsNone(error)
        self.assertEqual(decision["action"], "none")
        self.assertEqual(post_stream.call_count, 2)
        self.assertTrue(post_stream.call_args_list[1].args[1]["stream"])

    @patch("kitty_tab_monitor.llm._post_stream", return_value=("", None))
    def test_reports_blank_model_response_after_retry(self, post_stream):
        config = SimpleNamespace(
            api_key="test-key",
            base_url="https://example.test/v1",
            model="test-model",
            system_prompt="",
            user_prompt_template="",
        )

        decision, error = decide(config, "agent", "prompt")

        self.assertIsNone(decision)
        self.assertEqual(error, "empty model response after retry")
        self.assertEqual(post_stream.call_count, 2)

    @patch("kitty_tab_monitor.llm._post_stream")
    def test_retries_once_after_an_error_inside_the_stream(self, post_stream):
        config = SimpleNamespace(api_key="test-key", base_url="https://example.test/v1", model="test-model",
                                 system_prompt="", user_prompt_template="")
        reply = json.dumps({"is_waiting": False, "action": "none", "text_to_send": "", "press_enter": False,
                            "confidence": 0.9, "reason": "No prompt"})
        post_stream.side_effect = [(None, "stream error: overloaded"), (reply, None)]
        decision, error = decide(config, "agent", "prompt")
        self.assertIsNone(error)
        self.assertEqual(decision["action"], "none")

        post_stream.side_effect = [(None, "stream error: overloaded"), (None, "stream error: overloaded"),
                                   (reply, None)]
        decision, error = decide(config, "agent", "prompt")
        self.assertIsNone(decision)
        self.assertEqual(error, "stream error: overloaded")
        self.assertEqual(post_stream.call_count, 4)

    @patch("kitty_tab_monitor.llm._post_stream")
    def test_marks_remote_session_without_trusting_local_workspace(self, post_stream):
        response = {
            "is_waiting": False,
            "action": "none",
            "text_to_send": "",
            "press_enter": False,
            "confidence": 0.9,
            "reason": "No prompt",
        }
        post_stream.return_value = (json.dumps(response), None)
        config = SimpleNamespace(
            api_key="test-key",
            base_url="https://example.test/v1",
            model="test-model",
            system_prompt="",
            user_prompt_template="",
        )

        decide(
            config,
            "remote agent",
            "cd /home/user/Dev/project; npm test",
            "/Users/local/launcher",
            "/Users/local/launcher",
            "remote",
        )

        request = post_stream.call_args.args[1]
        user_prompt = request["messages"][1]["content"]
        self.assertIn("Session: remote", user_prompt)
        self.assertIn("Workspace: /Users/local/launcher", user_prompt)


class NormalizeDecisionTests(unittest.TestCase):
    def test_accepts_safe_type_action(self):
        decision, error = _normalize_decision({
            "is_waiting": True,
            "action": "type",
            "text_to_send": "2",
            "press_enter": True,
            "confidence": "0.91",
            "reason": "Cancel is\n the safe choice",
        })

        self.assertIsNone(error)
        self.assertEqual(decision["text_to_send"], "2")
        self.assertEqual(decision["confidence"], 0.91)
        self.assertEqual(decision["reason"], "Cancel is the safe choice")
        self.assertNotIn("context", decision)

    def test_rejects_type_action_when_not_waiting(self):
        decision, error = _normalize_decision({
            "is_waiting": False,
            "action": "type",
            "text_to_send": "y",
            "press_enter": True,
            "confidence": 0.9,
            "reason": "",
        })

        self.assertIsNone(decision)
        self.assertIn("without a waiting prompt", error)

    def test_rejects_non_string_payload(self):
        decision, error = _normalize_decision({
            "is_waiting": True,
            "action": "type",
            "text_to_send": ["y"],
            "press_enter": True,
            "confidence": 0.9,
            "reason": "",
        })

        self.assertIsNone(decision)
        self.assertIn("text_to_send", error)


if __name__ == "__main__":
    unittest.main()

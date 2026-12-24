import unittest
from types import SimpleNamespace

from tools.check_policy_contract import validate_message, validate_response


class PolicyResponseContractTests(unittest.TestCase):
    def test_accepts_tagged_messages(self):
        validate_message("[commentary] Connection confirmed.\n[thinking] No caller identified.")

    def test_rejects_untagged_empty_and_misplaced_markers(self):
        for value in ("", "Connection confirmed.", "[commentary]", "[commentary] ok [thinking] no"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_message(value)

    def test_enforces_utf8_and_combined_section_limits(self):
        validate_message("[commentary]" + "é" * 250)
        for value in (
            "[commentary]" + "é" * 251,
            "[thinking] " + "a" * 300 + "\n[thinking] " + "b" * 201,
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_message(value)

    def test_requires_confirmed_tool_result_and_valid_messages(self):
        tool = SimpleNamespace(
            type="mcp_call",
            name="check_connectivity",
            status="completed",
            output='{"outcome":"confirmed"}',
        )
        message = SimpleNamespace(
            type="message",
            content=[SimpleNamespace(type="output_text", text="[commentary] Connected.")],
        )
        response = SimpleNamespace(
            status="completed", max_output_tokens=40000, output=[tool, message]
        )
        validate_response(response, 40000)
        tool.output = '{"outcome":"blocked"}'
        with self.assertRaisesRegex(ValueError, "not confirmed"):
            validate_response(response, 40000)
        tool.output = '{"outcome":"confirmed"}'
        message.content[0].text = "Connected."
        with self.assertRaisesRegex(ValueError, "section marker"):
            validate_response(response, 40000)
        message.content[0].text = "[commentary] Connected."
        response.max_output_tokens = 1000
        with self.assertRaisesRegex(ValueError, "token limit"):
            validate_response(response, 40000)

    def test_rejects_too_many_sections_and_other_bracketed_lines(self):
        for value in (
            "\n".join("[commentary] ok" for _ in range(17)),
            "[commentary] ok\n[unexpected] value",
            "[Commentary] wrong case",
            " [commentary] leading whitespace",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_message(value)

    def test_requires_tool_and_nonempty_assistant_messages(self):
        tool = SimpleNamespace(
            type="mcp_call",
            name="check_connectivity",
            status="completed",
            output='{"outcome":"confirmed"}',
        )
        message = SimpleNamespace(type="message", content=[])
        response = SimpleNamespace(status="completed", max_output_tokens=40000, output=[tool])
        with self.assertRaisesRegex(ValueError, "did not return an assistant message"):
            validate_response(response, 40000)
        response.output = [tool, message]
        with self.assertRaisesRegex(ValueError, "one to sixteen sections"):
            validate_response(response, 40000)
        message.content = [SimpleNamespace(type="output_text", text="[commentary] Connected.")]
        response.output = [message]
        with self.assertRaisesRegex(ValueError, "did not confirm"):
            validate_response(response, 40000)

import json
import unittest
from pathlib import Path

from surecall_gateway.call_context import OpenOrder
from surecall_gateway.order_matcher import OrderMatch, OrderMatcher, OrderMatchInput
from surecall_gateway.semantic import SemanticInferenceError
from tests.test_gateway_semantic import interpreter, result


def matcher_result(fields):
    return result([{"type": "output_text", "text": json.dumps(fields), "annotations": []}])


class OrderMatcherTests(unittest.IsolatedAsyncioTestCase):
    async def test_schema_matches_agent_definition(self):
        path = Path(__file__).resolve().parents[1] / "voice/order-matcher-schema.json"
        self.assertEqual(json.loads(path.read_text()), OrderMatch.model_json_schema())

    async def test_match_uses_pinned_agent_and_only_candidate_data(self):
        requests = []

        def handler(request):
            requests.append(json.loads(request.content))
            return matcher_result({"outcome": "match", "matched_order_ids": ["OP-1"]})
        async with interpreter(handler) as semantic:
            matcher = OrderMatcher(semantic._client, agent_name="matcher", agent_version="2")
            source = OrderMatchInput(
                "call-1", "selection", "the broken light",
                (OpenOrder("OP-1", "Elevator light out", "OPEN"),),
            )
            result = await matcher.match(source)
        self.assertEqual(result.outcome, "match")
        payload = json.loads(requests[0]["input"])
        self.assertEqual(
            payload["orders"], [{"order_id": "OP-1", "description": "Elevator light out"}]
        )
        self.assertNotIn("call-1", requests[0]["input"])
        self.assertEqual(requests[0]["agent_reference"]["version"], "2")
        self.assertFalse(requests[0]["store"])

    async def test_rejects_unknown_duplicate_and_inconsistent_results(self):
        source = OrderMatchInput(
            "call-1", "duplicate", "broken light", (OpenOrder("OP-1", "light", "OPEN"),)
        )
        for value in (
            {"outcome": "match", "matched_order_ids": ["OP-2"]},
            {"outcome": "match", "matched_order_ids": ["OP-1", "OP-1"]},
            {"outcome": "match", "matched_order_ids": []},
            {"outcome": "no_match", "matched_order_ids": ["OP-1"]},
            {"outcome": "ambiguous", "matched_order_ids": ["OP-1"]},
            {"outcome": "missing", "matched_order_ids": []},
        ):
            async with interpreter(lambda request, value=value: matcher_result(value)) as semantic:
                matcher = OrderMatcher(semantic._client, agent_name="matcher", agent_version="2")
                with self.assertRaises(SemanticInferenceError):
                    await matcher.match(source)

    async def test_empty_candidates_need_no_inference_and_large_input_fails(self):
        async with interpreter(lambda request: self.fail("unexpected request")) as semantic:
            matcher = OrderMatcher(semantic._client, agent_name="matcher", agent_version="2")
            result = await matcher.match(OrderMatchInput("call-1", "duplicate", "light", ()))
        self.assertEqual(result.outcome, "no_match")
        with self.assertRaises(ValueError):
            OrderMatchInput(
                "call-1", "duplicate", "light",
                tuple(OpenOrder(str(i), "light", "OPEN") for i in range(26)),
            )

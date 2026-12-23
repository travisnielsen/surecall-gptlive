import contextlib
import io
import unittest
from unittest.mock import patch

from tests.test_teams_phone_setup import ACS_ARM, OTHER, SUB, TENANT
from tools.check_event_routes import check_routes, main, might_include_incoming_call, pages
from tools.teams_phone_preflight import PreflightError

TOPIC = (
    f"/subscriptions/{SUB}/resourceGroups/example/providers/Microsoft.EventGrid/systemTopics/acs"
)
DIRECT = f"{ACS_ARM}/providers/Microsoft.EventGrid/eventSubscriptions/direct"
SYSTEM = f"{TOPIC}/eventSubscriptions/system"


def subscription(identifier: str, event_types: list[str] | None = None) -> dict[str, object]:
    return {
        "id": identifier,
        "properties": {
            "filter": {"includedEventTypes": event_types},
            "destination": {"properties": {"endpointUrl": "https://secret.test/?sig=hidden"}},
        },
    }


class EventRouteTests(unittest.TestCase):
    def test_event_type_filter_is_conservative(self) -> None:
        for event_types in (None, [], ["All"], ["Microsoft.Communication.IncomingCall"]):
            with self.subTest(event_types=event_types):
                self.assertTrue(might_include_incoming_call(subscription("one", event_types)))
        self.assertFalse(might_include_incoming_call(subscription("one", ["Example.Other"])))
        with self.assertRaises(PreflightError):
            might_include_incoming_call({"properties": {"filter": {"includedEventTypes": "bad"}}})

    @patch("tools.check_event_routes.az_json")
    def test_checks_direct_and_matching_system_topics_without_exposing_endpoints(
        self, az: unittest.mock.Mock
    ) -> None:
        az.side_effect = [
            {"tenantId": TENANT, "id": SUB},
            {"id": ACS_ARM},
            {
                "value": [
                    subscription(DIRECT),
                    subscription(DIRECT),
                    subscription(
                        f"{ACS_ARM}/providers/Microsoft.EventGrid/eventSubscriptions/different",
                        ["Example.Other"],
                    ),
                ]
            },
            {
                "value": [
                    {"id": TOPIC, "properties": {"source": ACS_ARM}},
                    {"id": "unrelated", "properties": {"source": "/other"}},
                ]
            },
            {"value": [subscription(SYSTEM)]},
        ]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            count = check_routes(TENANT, SUB, ACS_ARM)
        self.assertEqual(count, 2)
        self.assertIn("1 matching system topic", output.getvalue())
        self.assertIn(DIRECT, output.getvalue())
        self.assertIn(SYSTEM, output.getvalue())
        self.assertNotIn("hidden", output.getvalue())
        self.assertNotIn("secret.test", output.getvalue())
        self.assertEqual(az.call_count, 5)

    @patch("tools.check_event_routes.az_json")
    def test_refuses_untrusted_subscription_identifiers(self, az: unittest.mock.Mock) -> None:
        az.side_effect = [
            {"tenantId": TENANT, "id": SUB},
            {"id": ACS_ARM},
            {"value": [subscription("https://secret.test/?sig=hidden")]},
            {"value": []},
        ]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            with self.assertRaisesRegex(PreflightError, "invalid ID"):
                check_routes(TENANT, SUB, ACS_ARM)
        self.assertNotIn("hidden", output.getvalue())

    @patch("tools.check_event_routes.az_json")
    def test_empty_results_and_wrong_context(self, az: unittest.mock.Mock) -> None:
        az.side_effect = [
            {"tenantId": TENANT, "id": SUB},
            {"id": ACS_ARM},
            {"value": []},
            {"value": []},
        ]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(check_routes(TENANT, SUB, ACS_ARM), 0)
        az.reset_mock(side_effect=True)
        az.return_value = {"tenantId": OTHER, "id": SUB}
        with self.assertRaisesRegex(PreflightError, "tenant"):
            check_routes(TENANT, SUB, ACS_ARM)
        self.assertEqual(az.call_count, 1)

    @patch("tools.check_event_routes.az_json")
    def test_pagination_requires_same_management_scope_and_rejects_cycles(
        self, az: unittest.mock.Mock
    ) -> None:
        start = "https://management.azure.com/subscriptions/example?api-version=1"
        next_page = start + "&skiptoken=next"
        az.side_effect = [
            {"value": [{"id": "one"}], "nextLink": next_page},
            {"value": [{"id": "two"}]},
        ]
        self.assertEqual(len(pages(start)), 2)
        for unsafe in ("https://evil.test/subscriptions/example?x=1", start):
            with self.subTest(unsafe=unsafe):
                az.reset_mock(side_effect=True)
                az.return_value = {"value": [], "nextLink": unsafe}
                with self.assertRaisesRegex(PreflightError, "unsafe or repeated"):
                    pages(start)

    @patch("tools.check_event_routes.az_json")
    def test_incomplete_or_unexpected_results_are_errors(self, az: unittest.mock.Mock) -> None:
        start = "https://management.azure.com/subscriptions/example?api-version=1"
        for result in (
            {},
            {"value": None},
            {"value": ["not an object"]},
            {"value": [], "nextLink": 1},
        ):
            with self.subTest(result=result):
                az.return_value = result
                with self.assertRaises(PreflightError):
                    pages(start)

    @patch("tools.check_event_routes.check_routes")
    def test_cli_reports_candidates_and_errors(self, check: unittest.mock.Mock) -> None:
        arguments = [
            "check_event_routes",
            "--azure-tenant-id",
            TENANT,
            "--subscription-id",
            SUB,
            "--acs-resource-id",
            ACS_ARM,
        ]
        with patch("sys.argv", arguments), contextlib.redirect_stderr(io.StringIO()):
            check.return_value = 0
            self.assertEqual(main(), 0)
            check.return_value = 1
            self.assertEqual(main(), 2)
            check.side_effect = PreflightError("unavailable")
            self.assertEqual(main(), 1)


if __name__ == "__main__":
    unittest.main()

import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from surecall_gateway.app import GatewaySettings, create_app


class FakeAuthorizer:
    def __init__(self, value):
        self.value = value

    def authorize(self, header):
        return 200 if header == self.value else 401


class FakeCallControl:
    def __init__(self):
        self.answers = []
        self.hangups = []

    async def answer(self, context, callback, media):
        self.answers.append((context, callback, media))
        return "connection-1"

    async def hang_up(self, connection):
        self.hangups.append(connection)


class FakeCallerLookup:
    def __init__(self, result=None):
        self.result = result or SimpleNamespace(outcome="matched", greeting_name="Demo Caller")
        self.calls = []

    async def lookup_caller_greeting(self, phone):
        self.calls.append(phone)
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


async def relay(websocket, call):
    await websocket.receive_text()


class GatewayAppTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 23, tzinfo=UTC)
        self.acs = FakeCallControl()
        self.app = create_app(
            GatewaySettings(
                "https://gateway.example", "/subscriptions/test/acs", "28:orgid:target"
            ),
            FakeAuthorizer("Bearer event-grid"),
            FakeAuthorizer("Bearer acs"),
            self.acs,
            relay,
            now=lambda: self.now,
        )
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.event = {
            "id": "event-1",
            "topic": "/subscriptions/test/acs",
            "eventType": "Microsoft.Communication.IncomingCall",
            "eventTime": self.now.isoformat(),
            "data": {"incomingCallContext": "opaque", "to": {"rawId": "28:orgid:target"}},
        }

    def incoming(self, event=None, token="Bearer event-grid"):
        return self.client.post(
            "/events",
            json=[self.event if event is None else event],
            headers={"authorization": token},
        )

    def test_event_auth_validation_and_deduplication(self):
        self.assertEqual(self.incoming(token="bad").status_code, 401)
        self.assertFalse(self.acs.answers)
        response = self.client.post(
            "/events",
            json=[
                {
                    "eventType": "Microsoft.EventGrid.SubscriptionValidationEvent",
                    "data": {"validationCode": "challenge"},
                }
            ],
            headers={"authorization": "Bearer event-grid"},
        )
        self.assertEqual(response.json(), {"validationResponse": "challenge"})
        self.assertEqual(self.incoming().status_code, 200)
        self.assertEqual(self.incoming().status_code, 200)
        self.assertEqual(len(self.acs.answers), 1)

    def test_unexpected_and_stale_events_are_not_answered(self):
        for event in (
            {**self.event, "topic": "/other"},
            {**self.event, "data": {"incomingCallContext": "x", "to": {"rawId": "other"}}},
            {**self.event, "eventType": "other"},
        ):
            self.assertEqual(self.incoming(event).status_code, 400)
        self.assertEqual(
            self.incoming(
                {**self.event, "eventTime": (self.now - timedelta(minutes=5)).isoformat()}
            ).status_code,
            200,
        )
        self.assertFalse(self.acs.answers)

    def test_callback_and_media_require_verified_matching_call(self):
        self.assertEqual(self.incoming().status_code, 200)
        _, callback, media = self.acs.answers[0]
        callback_path = urlsplit(callback).path
        media_path = urlsplit(media).path
        event = [
            {
                "type": "Microsoft.Communication.CallConnected",
                "data": {"callConnectionId": "connection-1"},
            }
        ]
        self.assertEqual(self.client.post(callback_path, json=event).status_code, 401)
        wrong = [
            {"type": "Microsoft.Communication.CallConnected", "data": {"callConnectionId": "wrong"}}
        ]
        self.assertEqual(
            self.client.post(
                callback_path, json=wrong, headers={"authorization": "Bearer acs"}
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                callback_path, json=event, headers={"authorization": "Bearer acs"}
            ).status_code,
            200,
        )
        with self.assertLogs("surecall.gateway", level="WARNING") as logs:
            with self.assertRaises(WebSocketDisconnect):
                with self.client.websocket_connect(media_path):
                    pass
        self.assertIn("ACS authentication returned 401", logs.output[0])
        with self.assertLogs("surecall.gateway", level="WARNING") as logs:
            with self.assertRaises(WebSocketDisconnect):
                with self.client.websocket_connect(
                    media_path, headers={"authorization": "Bearer acs"}
                ):
                    pass
        self.assertIn("call connection header is missing", logs.output[0])
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect(
                media_path,
                headers={"authorization": "Bearer acs", "x-ms-call-connection-id": "wrong"},
            ):
                pass
        with self.client.websocket_connect(
            media_path,
            headers={"authorization": "Bearer acs", "x-ms-call-connection-id": "connection-1"},
        ) as websocket:
            websocket.send_text("done")
        self.assertEqual(self.acs.hangups, ["connection-1"])
        self.assertEqual(
            self.client.post(
                callback_path, json=event, headers={"authorization": "Bearer acs"}
            ).status_code,
            404,
        )

    def test_authenticated_acs_phone_lookup_is_deduplicated_and_cleared_on_close(self):
        lookup = FakeCallerLookup()
        acs = FakeCallControl()
        calls = []
        snapshots = []

        async def capture_call(websocket, call):
            calls.append(call)
            snapshots.append((call.greeting_outcome, call.greeting_name))
            await websocket.receive_text()

        app = create_app(
            GatewaySettings(
                "https://gateway.example", "/subscriptions/test/acs", "28:orgid:target"
            ),
            FakeAuthorizer("Bearer event-grid"),
            FakeAuthorizer("Bearer acs"),
            acs,
            capture_call,
            now=lambda: self.now,
            caller_lookup=lookup,
        )
        event = {
            **self.event,
            "data": {
                **self.event["data"],
                "from": {
                    "kind": "phoneNumber",
                    "phoneNumber": {"value": "+12045550100"},
                    "rawId": "4:+12045550100",
                },
            },
        }
        with TestClient(app) as client:
            response = client.post(
                "/events", json=[event], headers={"authorization": "Bearer event-grid"}
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(lookup.calls, ["+12045550100"])
            self.assertEqual(len(acs.answers), 1)
            media_path = urlsplit(acs.answers[0][2]).path
            with client.websocket_connect(
                media_path,
                headers={"authorization": "Bearer acs", "x-ms-call-connection-id": "connection-1"},
            ) as websocket:
                websocket.send_text("finish")
            self.assertEqual(snapshots, [("matched", "Demo Caller")])
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0].greeting_outcome, None)
            self.assertIsNone(calls[0].greeting_name)
            self.assertTrue(calls[0].lookup_complete.is_set())
            self.assertEqual(
                client.post(
                    "/events", json=[event], headers={"authorization": "Bearer event-grid"}
                ).status_code,
                200,
            )
            self.assertEqual(lookup.calls, ["+12045550100"])

    def test_invalid_or_contradictory_acs_caller_is_never_looked_up(self):
        lookup = FakeCallerLookup()
        acs = FakeCallControl()
        app = create_app(
            GatewaySettings(
                "https://gateway.example",
                "/subscriptions/test/acs",
                "28:orgid:target",
                log_caller_id=True,
            ),
            FakeAuthorizer("Bearer event-grid"),
            FakeAuthorizer("Bearer acs"),
            acs,
            relay,
            now=lambda: self.now,
            caller_lookup=lookup,
        )
        event = {
            **self.event,
            "data": {
                **self.event["data"],
                "from": {
                    "kind": "phoneNumber",
                    "phoneNumber": {"value": "+12045550100"},
                    "rawId": "4:+12045550101",
                },
            },
        }
        with self.assertLogs("surecall.gateway", level="DEBUG") as logs, TestClient(app) as client:
            self.assertEqual(
                client.post(
                    "/events", json=[event], headers={"authorization": "Bearer event-grid"}
                ).status_code,
                200,
            )
            self.assertEqual(lookup.calls, [])
        output = "\n".join(logs.output)
        self.assertIn("phone_valid=False phone_e164=True", output)
        self.assertIn("raw_id_matches=False", output)
        self.assertIn("outcome=invalid", output)
        self.assertNotIn("+12045550100", output)
        self.assertNotIn("+12045550101", output)

    def test_debug_caller_id_requires_explicit_opt_in(self):
        lookup = FakeCallerLookup()
        app = create_app(
            GatewaySettings(
                "https://gateway.example",
                "/subscriptions/test/acs",
                "28:orgid:target",
                log_caller_id=True,
            ),
            FakeAuthorizer("Bearer event-grid"),
            FakeAuthorizer("Bearer acs"),
            FakeCallControl(),
            relay,
            now=lambda: self.now,
            caller_lookup=lookup,
        )
        event = {
            **self.event,
            "data": {
                **self.event["data"],
                "from": {
                    "kind": "phoneNumber",
                    "rawId": "4:+12045550100",
                    "phoneNumber": {"value": "+12045550100"},
                },
            },
        }
        with self.assertLogs("surecall.gateway", level="DEBUG") as logs, TestClient(app) as client:
            response = client.post(
                "/events", json=[event], headers={"authorization": "Bearer event-grid"}
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn("phone=+12045550100", "\n".join(logs.output))

    def test_debug_lookup_logs_outcome_without_caller_data(self):
        lookup = FakeCallerLookup()
        app = create_app(
            GatewaySettings(
                "https://gateway.example", "/subscriptions/test/acs", "28:orgid:target"
            ),
            FakeAuthorizer("Bearer event-grid"),
            FakeAuthorizer("Bearer acs"),
            FakeCallControl(),
            relay,
            now=lambda: self.now,
            caller_lookup=lookup,
        )
        event = {
            **self.event,
            "data": {
                **self.event["data"],
                "from": {
                    "kind": "phoneNumber",
                    "rawId": "4:+12045550100",
                    "phoneNumber": {"value": "+12045550100"},
                },
            },
        }
        with self.assertLogs("surecall.gateway", level="DEBUG") as logs, TestClient(app) as client:
            response = client.post(
                "/events", json=[event], headers={"authorization": "Bearer event-grid"}
            )
        self.assertEqual(response.status_code, 200)
        output = "\n".join(logs.output)
        self.assertIn("kind=phoneNumber phone_valid=True", output)
        self.assertIn("outcome=matched", output)
        self.assertNotIn("+12045550100", output)
        self.assertNotIn("Demo Caller", output)
        self.assertNotIn("opaque", output)

    def test_lookup_timeout_is_stored_as_unavailable(self):
        lookup = FakeCallerLookup(TimeoutError())
        acs = FakeCallControl()
        observed = []

        async def capture_state(websocket, call):
            observed.append(call.greeting_outcome)
            await websocket.receive_text()

        app = create_app(
            GatewaySettings(
                "https://gateway.example", "/subscriptions/test/acs", "28:orgid:target"
            ),
            FakeAuthorizer("Bearer event-grid"),
            FakeAuthorizer("Bearer acs"),
            acs,
            capture_state,
            now=lambda: self.now,
            caller_lookup=lookup,
        )
        event = {
            **self.event,
            "data": {
                **self.event["data"],
                "from": {
                    "kind": "phoneNumber",
                    "phoneNumber": {"value": "+12045550100"},
                },
            },
        }
        with TestClient(app) as client:
            response = client.post(
                "/events", json=[event], headers={"authorization": "Bearer event-grid"}
            )
            self.assertEqual(response.status_code, 200)
            media_path = urlsplit(acs.answers[0][2]).path
            with client.websocket_connect(
                media_path,
                headers={"authorization": "Bearer acs", "x-ms-call-connection-id": "connection-1"},
            ) as websocket:
                websocket.send_text("finish")
        self.assertEqual(observed, ["unavailable"])


if __name__ == "__main__":
    unittest.main()

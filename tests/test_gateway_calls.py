import asyncio
import unittest

from surecall_gateway.calls import Admission, CallRegistry


class CallRegistryTests(unittest.IsolatedAsyncioTestCase):
    async def test_duplicate_delivery_and_context_do_not_answer_twice(self):
        registry = CallRegistry(max_calls=2)
        admission, call = await registry.admit("event-1", "incoming-context")
        self.assertEqual(admission, Admission.ACCEPTED)
        self.assertIsNotNone(call)
        self.assertEqual((await registry.admit("event-1", "other-context"))[0], Admission.DUPLICATE)
        self.assertEqual(
            (await registry.admit("event-2", "incoming-context"))[0], Admission.DUPLICATE
        )
        assert call is not None
        self.assertTrue(await registry.close(call))
        self.assertEqual(
            (await registry.admit("event-1", "incoming-context"))[0], Admission.DUPLICATE
        )

    async def test_callbacks_wait_for_answer_and_must_match_connection(self):
        registry = CallRegistry(max_calls=1)
        _, call = await registry.admit("event", "context")
        assert call is not None
        waiting = asyncio.create_task(registry.match(call.handle, "connection", timeout=1))
        await asyncio.sleep(0)
        self.assertTrue(await registry.bind_answer(call, "connection"))
        self.assertIs(await waiting, call)
        self.assertIsNone(await registry.match(call.handle, "wrong", timeout=1))
        self.assertIsNone(await registry.match("wrong", "connection", timeout=1))
        self.assertTrue(await registry.attach_media(call))
        self.assertFalse(await registry.attach_media(call))
        self.assertTrue(await registry.close(call))
        self.assertIsNone(await registry.match(call.handle, "connection", timeout=1))

    async def test_capacity_and_history_expiry(self):
        now = [0.0]
        registry = CallRegistry(
            max_calls=1, max_history=1, history_seconds=10, clock=lambda: now[0]
        )
        _, call = await registry.admit("event", "context")
        assert call is not None
        self.assertEqual((await registry.admit("other", "other"))[0], Admission.BUSY)
        now[0] = 20
        self.assertEqual((await registry.admit("event", "context"))[0], Admission.DUPLICATE)
        await registry.close(call)
        self.assertEqual((await registry.admit("other", "other"))[0], Admission.BUSY)
        now[0] = 31
        self.assertEqual((await registry.admit("other", "other"))[0], Admission.ACCEPTED)

    async def test_closed_call_unblocks_waiting_callback(self):
        registry = CallRegistry(max_calls=1)
        _, call = await registry.admit("event", "context")
        assert call is not None
        waiting = asyncio.create_task(registry.match(call.handle, "connection", timeout=1))
        await asyncio.sleep(0)
        await registry.close(call)
        self.assertIsNone(await waiting)

    async def test_lookup_is_single_per_call_stale_safe_and_cleared_on_close(self):
        registry = CallRegistry(max_calls=1)
        _, call = await registry.admit("event", "context")
        assert call is not None
        self.assertTrue(await registry.begin_lookup(call))
        self.assertFalse(await registry.begin_lookup(call))
        self.assertTrue(
            await registry.complete_lookup(
                call, "matched", "Demo Caller", trusted_caller_phone="+12045550100"
            )
        )
        self.assertEqual(call.greeting_name, "Demo Caller")
        self.assertEqual(call.trusted_caller_phone, "+12045550100")
        self.assertNotIn("+12045550100", repr(call))
        self.assertTrue(call.lookup_complete.is_set())
        self.assertFalse(await registry.complete_lookup(call, "matched", "Late Caller"))
        self.assertEqual(call.greeting_name, "Demo Caller")
        self.assertTrue(await registry.close(call))
        self.assertIsNone(call.greeting_name)
        self.assertIsNone(call.greeting_outcome)
        self.assertIsNone(call.trusted_caller_phone)
        self.assertFalse(await registry.complete_lookup(call, "matched", "Stale Caller"))

    async def test_lookup_rejects_bad_outcomes_and_unvalidated_names(self):
        registry = CallRegistry(max_calls=1)
        _, call = await registry.admit("event", "context")
        assert call is not None
        self.assertTrue(await registry.begin_lookup(call))
        for outcome, name in (
            ("matched", None),
            ("matched", "  "),
            ("not_found", "Unexpected Name"),
            ("other", None),
        ):
            with self.subTest(outcome=outcome, name=name), self.assertRaises(ValueError):
                await registry.complete_lookup(call, outcome, name)
        self.assertFalse(call.lookup_complete.is_set())

    async def test_trusted_phone_requires_a_matched_valid_provider_caller(self):
        registry = CallRegistry(max_calls=1)
        _, call = await registry.admit("event", "context")
        assert call is not None
        self.assertTrue(await registry.begin_lookup(call))
        for outcome, name, phone in (
            ("matched", "Demo Caller", "not-a-phone"),
            ("not_found", None, "+12045550100"),
        ):
            with self.subTest(outcome=outcome), self.assertRaises(ValueError):
                await registry.complete_lookup(call, outcome, name, trusted_caller_phone=phone)
        self.assertIsNone(call.trusted_caller_phone)

    async def test_trusted_phones_are_isolated_between_calls(self):
        registry = CallRegistry(max_calls=2)
        _, first = await registry.admit("event-1", "context-1")
        _, second = await registry.admit("event-2", "context-2")
        assert first is not None and second is not None
        for call, phone in ((first, "+12045550100"), (second, "+12045550200")):
            await registry.begin_lookup(call)
            await registry.complete_lookup(
                call, "matched", "Demo Caller", trusted_caller_phone=phone
            )
        await registry.close(first)
        self.assertIsNone(first.trusted_caller_phone)
        self.assertEqual(second.trusted_caller_phone, "+12045550200")


if __name__ == "__main__":
    unittest.main()

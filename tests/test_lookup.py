import unittest

from surecall_backend.backend.lookup import (
    Caller,
    InMemoryLookup,
    LookupStatus,
    UnavailableLookup,
    WorkOrder,
)


class LookupTests(unittest.TestCase):
    def test_peer_open_order_semantics_without_mutation(self) -> None:
        source = {
            "WO-1": WorkOrder("WO-1", "OPEN", "Door fault"),
            "WO-2": WorkOrder("WO-2", "anulado", "Canceled"),
        }
        lookup = InMemoryLookup(source)
        source.clear()
        found = lookup.get_open_work_order("WO-1")
        self.assertEqual(found.outcome, LookupStatus.FOUND)
        self.assertEqual(found.order.status, "OPEN")
        self.assertEqual(lookup.get_open_work_order("WO-2").outcome, LookupStatus.NOT_FOUND)
        self.assertEqual(lookup.get_open_work_order("missing").outcome, LookupStatus.NOT_FOUND)
        self.assertFalse(hasattr(lookup, "create_work_order"))
        self.assertFalse(hasattr(lookup, "cancel_work_order"))

    def test_unavailable_is_not_not_found(self) -> None:
        self.assertEqual(UnavailableLookup().get_open_work_order("WO-1").outcome, "unavailable")
        with self.assertRaises(ValueError):
            InMemoryLookup({}).get_open_work_order("")

    def test_caller_history_normalizes_phone_and_filters_closed_orders(self) -> None:
        lookup = InMemoryLookup(
            {
                "WO-1": WorkOrder("WO-1", "OPEN", "Door fault"),
                "WO-2": WorkOrder("WO-2", "CERRADO", "Closed"),
            },
            (Caller("12045550100", "UNIT-1", ("WO-1", "WO-2", "missing")),),
        )
        history = lookup.get_caller_history("4:+1 204 555 0100")
        self.assertEqual(history.outcome, LookupStatus.FOUND)
        self.assertEqual(history.callers[0].work_order_ids, ("WO-1",))
        self.assertEqual(lookup.get_caller_history("5559999").outcome, LookupStatus.NOT_FOUND)
        with self.assertRaises(ValueError):
            lookup.get_caller_history("no digits")

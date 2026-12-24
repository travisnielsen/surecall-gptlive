import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from surecall_backend.backend.lookup import (
    Caller,
    HistoryResult,
    InMemoryLookup,
    LookupResult,
    LookupStatus,
    WorkOrder,
)
from surecall_backend.backend.policy import (
    EvidenceStatus,
    ExperimentPolicy,
    HazardDirective,
    SafetyState,
)
from surecall_backend.backend.session import (
    AgentSession,
    LookupCancelled,
    LookupOutcome,
    PendingLookup,
    RoutineBlocked,
)


def get_order(session: AgentSession, wo_id: str, *, request: PendingLookup | None = None):
    received: list[LookupOutcome] = []
    session.publish_open_work_order(wo_id, received.append, request=request)
    return received[0]


def get_history(session: AgentSession, phone: str, *, request: PendingLookup | None = None):
    received: list[LookupOutcome] = []
    session.publish_caller_history(phone, received.append, request=request)
    return received[0]


class BackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = ExperimentPolicy()
        self.policy.start_call("demo-a")
        self.policy.start_call("demo-b")
        lookup = InMemoryLookup({"TEST-1": WorkOrder("TEST-1", "OPEN", "Door fault")})
        self.session = AgentSession(self.policy, lookup, "demo-a")
        self.other_session = AgentSession(self.policy, lookup, "demo-b")

    def test_detected_hazard_interrupts_routine_work_on_one_call(self) -> None:
        received: list[LookupOutcome] = []
        self.session.invoke("get_open_work_order", {"wo_id": "TEST-1"}, received.append)
        result = received[0]
        self.assertEqual(result.outcome, LookupStatus.FOUND)
        self.assertEqual(
            self.session.invoke("report_hazard", {}), HazardDirective.REQUEST_HUMAN_HANDOFF
        )
        self.assertIsInstance(get_order(self.session, "TEST-1"), RoutineBlocked)
        self.assertEqual(get_order(self.other_session, "TEST-1").outcome, LookupStatus.FOUND)

    def test_hazard_during_lookup_blocks_the_completed_routine_result(self) -> None:
        policy = self.policy

        class InterruptedLookup:
            def get_open_work_order(self, wo_id):
                result = InMemoryLookup({wo_id: WorkOrder(wo_id, "OPEN", "Fault")})
                policy.report_hazard("demo-a")
                return result.get_open_work_order(wo_id)

            def get_caller_history(self, caller_phone):
                return InMemoryLookup({}).get_caller_history(caller_phone)

        session = AgentSession(policy, InterruptedLookup(), "demo-a")
        self.assertIsInstance(get_order(session, "TEST-1"), RoutineBlocked)

    def test_tool_surface_does_not_accept_writes_or_forged_evidence(self) -> None:
        for name in ("create_work_order", "CreateCallback", "cancel_work_order", "record_safety"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.session.invoke(name, {"issue_handle": "fake", "safe": True, "confirmed": True})
        with self.assertRaises(ValueError):
            self.session.invoke("get_open_work_order", {"wo_id": "TEST-1", "safe": True})
        with self.assertRaisesRegex(ValueError, "requires a local result receiver"):
            self.session.invoke("get_open_work_order", {"wo_id": "TEST-1"})

    def test_lookup_timeout_does_not_return_a_fabricated_order(self) -> None:
        class TimeoutLookup:
            def get_open_work_order(self, wo_id):
                raise TimeoutError(wo_id)

            def get_caller_history(self, caller_phone):
                raise TimeoutError(caller_phone)

        session = AgentSession(self.policy, TimeoutLookup(), "demo-a")
        with self.assertRaises(TimeoutError):
            get_order(session, "TEST-1")

    def test_hazard_during_failed_lookup_stays_latched(self) -> None:
        policy = self.policy

        class FailingLookup:
            def get_open_work_order(self, wo_id):
                policy.report_hazard("demo-a")
                raise TimeoutError(wo_id)

            def get_caller_history(self, caller_phone):
                raise TimeoutError(caller_phone)

        session = AgentSession(policy, FailingLookup(), "demo-a")
        with self.assertRaises(TimeoutError):
            get_order(session, "TEST-1")
        result = get_history(session, "+1 204 555 0100")
        self.assertEqual(result, RoutineBlocked(HazardDirective.REQUEST_HUMAN_HANDOFF))

    def test_hazard_during_concurrent_lookup_withholds_result(self) -> None:
        started = Event()
        release = Event()

        class WaitingLookup(InMemoryLookup):
            def get_open_work_order(self, wo_id: str) -> LookupResult:
                started.set()
                if not release.wait(timeout=5):
                    raise TimeoutError("test did not release lookup")
                return super().get_open_work_order(wo_id)

        session = AgentSession(
            self.policy,
            WaitingLookup({"TEST-1": WorkOrder("TEST-1", "OPEN", "Door fault")}),
            "demo-a",
        )
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(get_order, session, "TEST-1")
            try:
                self.assertTrue(started.wait(timeout=5), "lookup did not start")
                self.assertEqual(session.report_hazard(), HazardDirective.REQUEST_HUMAN_HANDOFF)
            finally:
                release.set()
            self.assertIsInstance(pending.result(timeout=5), RoutineBlocked)

    def test_hazard_during_caller_history_withholds_result(self) -> None:
        started = Event()
        release = Event()

        class WaitingHistory(InMemoryLookup):
            def get_caller_history(self, caller_phone: str) -> HistoryResult:
                started.set()
                if not release.wait(timeout=5):
                    raise TimeoutError("test did not release lookup")
                return super().get_caller_history(caller_phone)

        lookup = WaitingHistory({}, (Caller("12045550100", "TEST-UNIT", ()),))
        session = AgentSession(self.policy, lookup, "demo-a")
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(get_history, session, "+1 204 555 0100")
            try:
                self.assertTrue(started.wait(timeout=5), "history lookup did not start")
                self.assertEqual(session.report_hazard(), HazardDirective.REQUEST_HUMAN_HANDOFF)
            finally:
                release.set()
            self.assertIsInstance(pending.result(timeout=5), RoutineBlocked)

    def test_hazard_after_provider_completion_before_publication_withholds_result(self) -> None:
        for hazard_path in ("report", "safety"):
            with self.subTest(hazard_path=hazard_path):
                ready = Event()
                release = Event()

                class PausedPolicy(ExperimentPolicy):
                    def __init__(self, ready_event, release_event):
                        super().__init__()
                        self.ready = ready_event
                        self.release = release_event

                    def publish_routine(self, call_id, receive, result):
                        self.ready.set()
                        if not self.release.wait(timeout=5):
                            raise TimeoutError("test did not release publication")
                        return super().publish_routine(call_id, receive, result)

                policy = PausedPolicy(ready, release)
                policy.start_call("demo-a")
                issue = policy.update_issue("demo-a", "issue-1", "Door fault")
                lookup = InMemoryLookup({"TEST-1": WorkOrder("TEST-1", "OPEN", "Door fault")})
                session = AgentSession(policy, lookup, "demo-a")
                received: list[LookupOutcome] = []
                with ThreadPoolExecutor(max_workers=1) as executor:
                    pending = executor.submit(
                        session.publish_open_work_order, "TEST-1", received.append
                    )
                    try:
                        self.assertTrue(ready.wait(timeout=5), "publication was not reached")
                        if hazard_path == "report":
                            session.report_hazard()
                        else:
                            policy.record_safety(
                                "demo-a",
                                "issue-1",
                                issue_revision=issue.revision,
                                safety=SafetyState.HAZARD,
                                evidence=EvidenceStatus.HEARD_AND_ANSWERED,
                            )
                    finally:
                        release.set()
                    pending.result(timeout=5)
                self.assertEqual(len(received), 1)
                self.assertIsInstance(received[0], RoutineBlocked)

    def test_published_result_precedes_hazard_and_later_work_is_blocked(self) -> None:
        received: list[LookupOutcome] = []
        self.session.publish_open_work_order("TEST-1", received.append)
        published = received.pop()
        self.assertEqual(published.outcome, LookupStatus.FOUND)
        self.assertEqual(self.session.report_hazard(), HazardDirective.REQUEST_HUMAN_HANDOFF)
        self.session.publish_open_work_order("TEST-1", received.append)
        self.assertIsInstance(received.pop(), RoutineBlocked)

    def test_receiver_failure_is_propagated_without_blocking_hazard(self) -> None:
        def fail(_result: LookupOutcome) -> None:
            raise RuntimeError("consumer failed")

        with self.assertRaisesRegex(RuntimeError, "consumer failed"):
            self.session.publish_open_work_order("TEST-1", fail)
        self.assertEqual(self.session.report_hazard(), HazardDirective.REQUEST_HUMAN_HANDOFF)

    def test_explicit_cancellation_discards_pending_results(self) -> None:
        for operation in ("order", "history"):
            with self.subTest(operation=operation):
                started = Event()
                release = Event()

                class WaitingLookup(InMemoryLookup):
                    def __init__(
                        self, kind: str, started_event: Event, release_event: Event
                    ) -> None:
                        super().__init__({"TEST-1": WorkOrder("TEST-1", "OPEN", "Door fault")})
                        self.operation = kind
                        self.started = started_event
                        self.release = release_event

                    def get_open_work_order(self, wo_id: str) -> LookupResult:
                        if self.operation == "order":
                            self.started.set()
                            if not self.release.wait(timeout=5):
                                raise TimeoutError("test did not release lookup")
                        return super().get_open_work_order(wo_id)

                    def get_caller_history(self, caller_phone: str) -> HistoryResult:
                        if self.operation == "history":
                            self.started.set()
                            if not self.release.wait(timeout=5):
                                raise TimeoutError("test did not release lookup")
                        return super().get_caller_history(caller_phone)

                session = AgentSession(
                    self.policy, WaitingLookup(operation, started, release), "demo-a"
                )
                request = PendingLookup()
                self.assertFalse(request.cancel())
                with ThreadPoolExecutor(max_workers=1) as executor:
                    if operation == "order":
                        future = executor.submit(get_order, session, "TEST-1", request=request)
                    else:
                        future = executor.submit(
                            get_history, session, "+1 204 555 0100", request=request
                        )
                    try:
                        self.assertTrue(started.wait(timeout=5))
                        self.assertEqual(
                            get_order(self.other_session, "TEST-1").outcome,
                            LookupStatus.FOUND,
                        )
                        self.assertTrue(request.cancel())
                    finally:
                        release.set()
                    self.assertIsInstance(future.result(timeout=5), LookupCancelled)
                self.assertFalse(request.cancel())
                self.assertEqual(get_order(self.session, "TEST-1").outcome, LookupStatus.FOUND)

    def test_pending_lookup_without_cancellation_returns_result_and_token_cannot_be_reused(
        self,
    ) -> None:
        request = PendingLookup()
        result = get_order(self.session, "TEST-1", request=request)
        self.assertEqual(result.outcome, LookupStatus.FOUND)
        self.assertFalse(request.cancel())
        with self.assertRaises(ValueError):
            get_order(self.session, "TEST-1", request=request)

    def test_hazard_takes_precedence_over_lookup_cancellation(self) -> None:
        started = Event()
        release = Event()

        class WaitingLookup(InMemoryLookup):
            def get_open_work_order(self, wo_id: str) -> LookupResult:
                started.set()
                if not release.wait(timeout=5):
                    raise TimeoutError("test did not release lookup")
                return super().get_open_work_order(wo_id)

        session = AgentSession(self.policy, WaitingLookup({}), "demo-a")
        request = PendingLookup()
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(get_order, session, "TEST-1", request=request)
            try:
                self.assertTrue(started.wait(timeout=5))
                self.assertTrue(request.cancel())
                session.report_hazard()
            finally:
                release.set()
            self.assertIsInstance(future.result(timeout=5), RoutineBlocked)

    def test_cancelled_lookup_failure_is_still_reported(self) -> None:
        started = Event()
        release = Event()

        class FailingLookup(InMemoryLookup):
            def get_open_work_order(self, wo_id: str) -> LookupResult:
                started.set()
                if not release.wait(timeout=5):
                    raise TimeoutError("test did not release lookup")
                raise TimeoutError("demo provider failure")

        session = AgentSession(self.policy, FailingLookup({}), "demo-a")
        request = PendingLookup()
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(get_order, session, "TEST-1", request=request)
            try:
                self.assertTrue(started.wait(timeout=5))
                self.assertTrue(request.cancel())
            finally:
                release.set()
            with self.assertRaisesRegex(TimeoutError, "demo provider failure"):
                future.result(timeout=5)
        self.assertFalse(request.cancel())

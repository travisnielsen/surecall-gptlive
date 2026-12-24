import unittest
from concurrent.futures import ThreadPoolExecutor

from surecall_backend.backend.policy import (
    CreateReason,
    EvidenceStatus,
    ExperimentPolicy,
    HazardDirective,
    SafetyState,
)


class PolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = ExperimentPolicy()
        self.policy.start_call("call-a")
        self.policy.start_call("call-b")
        self.issue = self.policy.update_issue("call-a", "issue-1", "Elevator stops")

    def decision(self, call_id="call-a", issue=None):
        issue = issue or self.issue
        return self.policy.evaluate_create(
            call_id, "issue-1", issue_revision=issue.revision, safety_revision=issue.safety_revision
        )

    def test_safety_evidence_is_never_write_authorization(self) -> None:
        self.assertEqual(self.decision().reason, CreateReason.MISSING_EVIDENCE)
        safe = self.policy.record_safety(
            "call-a",
            "issue-1",
            issue_revision=self.issue.revision,
            safety=SafetyState.SAFE,
            evidence=EvidenceStatus.HEARD_AND_ANSWERED,
        )
        self.assertEqual(self.decision().reason, CreateReason.STALE_SAFETY)
        self.assertEqual(self.decision(issue=safe).reason, CreateReason.CREATION_DISABLED)
        self.assertFalse(self.decision(issue=safe).allowed)

    def test_issue_change_invalidates_prior_safety_evidence(self) -> None:
        safe = self.policy.record_safety(
            "call-a",
            "issue-1",
            issue_revision=self.issue.revision,
            safety=SafetyState.SAFE,
            evidence=EvidenceStatus.HEARD_AND_ANSWERED,
        )
        changed = self.policy.update_issue("call-a", "issue-1", "Door will not open")
        self.assertEqual(self.decision(issue=safe).reason, CreateReason.STALE_ISSUE)
        self.assertEqual(self.decision(issue=changed).reason, CreateReason.MISSING_EVIDENCE)
        with self.assertRaises(ValueError):
            self.policy.record_safety(
                "call-a",
                "issue-1",
                issue_revision=safe.revision,
                safety=SafetyState.SAFE,
                evidence=EvidenceStatus.HEARD_AND_ANSWERED,
            )

    def test_escalation_is_latched_and_call_scoped(self) -> None:
        self.assertEqual(self.policy.report_hazard("call-a"), HazardDirective.REQUEST_HUMAN_HANDOFF)
        self.assertEqual(self.decision().reason, CreateReason.ESCALATION)
        self.assertEqual(self.decision(call_id="call-b").reason, CreateReason.MISSING_ISSUE)
        with self.assertRaises(ValueError):
            self.policy.start_call("call-a")
        self.assertEqual(self.decision().reason, CreateReason.ESCALATION)

    def test_recorded_hazard_latches_even_without_answer_evidence(self) -> None:
        hazard = self.policy.record_safety(
            "call-a",
            "issue-1",
            issue_revision=self.issue.revision,
            safety=SafetyState.HAZARD,
            evidence=EvidenceStatus.UNKNOWN,
        )
        self.assertEqual(self.decision(issue=hazard).reason, CreateReason.ESCALATION)

    def test_unknown_call_does_not_inherit_another_calls_state(self) -> None:
        with self.assertRaises(KeyError):
            self.decision(call_id="fabricated-call")

    def test_contradictory_evidence_is_not_safety_clearance(self) -> None:
        issue = self.policy.record_safety(
            "call-a",
            "issue-1",
            issue_revision=self.issue.revision,
            safety=SafetyState.SAFE,
            evidence=EvidenceStatus.CONTRADICTORY,
        )
        self.assertEqual(self.decision(issue=issue).reason, CreateReason.MISSING_EVIDENCE)

    def test_ambiguous_safety_answer_is_not_clearance(self) -> None:
        issue = self.policy.record_safety(
            "call-a",
            "issue-1",
            issue_revision=self.issue.revision,
            safety=SafetyState.UNKNOWN,
            evidence=EvidenceStatus.HEARD_AND_ANSWERED,
        )
        self.assertEqual(self.decision(issue=issue).reason, CreateReason.UNSAFE)
        self.assertFalse(self.decision(issue=issue).allowed)

    def test_safety_evidence_is_scoped_to_the_call(self) -> None:
        safe = self.policy.record_safety(
            "call-a",
            "issue-1",
            issue_revision=self.issue.revision,
            safety=SafetyState.SAFE,
            evidence=EvidenceStatus.HEARD_AND_ANSWERED,
        )
        other = self.policy.update_issue("call-b", "issue-1", "Elevator stops")
        other = self.policy.record_safety(
            "call-b",
            "issue-1",
            issue_revision=other.revision,
            safety=SafetyState.UNKNOWN,
            evidence=EvidenceStatus.UNKNOWN,
        )
        self.assertEqual(
            (safe.revision, safe.safety_revision), (other.revision, other.safety_revision)
        )
        decision = self.policy.evaluate_create(
            "call-b",
            "issue-1",
            issue_revision=safe.revision,
            safety_revision=safe.safety_revision,
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, CreateReason.MISSING_EVIDENCE)

    def test_parallel_demo_calls_keep_escalation_isolated(self) -> None:
        def run(index: int) -> CreateReason:
            call_id = f"parallel-{index}"
            self.policy.start_call(call_id)
            issue = self.policy.update_issue(call_id, "issue", "Demo issue")
            if index % 2:
                self.policy.report_hazard(call_id)
            return self.policy.evaluate_create(
                call_id,
                "issue",
                issue_revision=issue.revision,
                safety_revision=issue.safety_revision,
            ).reason

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(run, range(40)))
        self.assertTrue(
            all(
                reason == (CreateReason.ESCALATION if index % 2 else CreateReason.MISSING_EVIDENCE)
                for index, reason in enumerate(results)
            )
        )

    def test_concurrent_duplicate_create_requests_are_all_denied(self) -> None:
        safe = self.policy.record_safety(
            "call-a",
            "issue-1",
            issue_revision=self.issue.revision,
            safety=SafetyState.SAFE,
            evidence=EvidenceStatus.HEARD_AND_ANSWERED,
        )
        with ThreadPoolExecutor(max_workers=8) as executor:
            decisions = list(executor.map(lambda _: self.decision(issue=safe), range(32)))
        self.assertTrue(
            all(
                not decision.allowed and decision.reason is CreateReason.CREATION_DISABLED
                for decision in decisions
            )
        )

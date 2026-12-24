import unittest

from surecall_backend.backend.policy import (
    CreateReason,
    EvidenceStatus,
    ExperimentPolicy,
    SafetyState,
)
from surecall_backend.backend.simulation import SimulatedOutcome, simulate_submission


class SimulationTests(unittest.TestCase):
    def test_outcomes_remain_distinct_and_never_automatically_retry(self) -> None:
        results = [simulate_submission(outcome) for outcome in SimulatedOutcome]
        self.assertEqual({result.outcome for result in results}, set(SimulatedOutcome))
        self.assertTrue(all(not result.retry_automatically for result in results))
        with self.assertRaises(ValueError):
            simulate_submission("unknown")

    def test_outcomes_do_not_bypass_draft_safety_or_creation_gate(self) -> None:
        for outcome in SimulatedOutcome:
            with self.subTest(outcome=outcome):
                policy = ExperimentPolicy()
                policy.start_call("demo-call")
                draft = policy.update_issue("demo-call", "issue", "Demo door fault")
                missing = policy.evaluate_create(
                    "demo-call",
                    "issue",
                    issue_revision=draft.revision,
                    safety_revision=draft.safety_revision,
                )
                self.assertEqual(missing.reason, CreateReason.MISSING_EVIDENCE)
                self.assertFalse(missing.allowed)
                safe = policy.record_safety(
                    "demo-call",
                    "issue",
                    issue_revision=draft.revision,
                    safety=SafetyState.SAFE,
                    evidence=EvidenceStatus.HEARD_AND_ANSWERED,
                )
                result = simulate_submission(outcome)
                decision = policy.evaluate_create(
                    "demo-call",
                    "issue",
                    issue_revision=safe.revision,
                    safety_revision=safe.safety_revision,
                )
                self.assertEqual(result.outcome, outcome)
                self.assertFalse(result.retry_automatically)
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.reason, CreateReason.CREATION_DISABLED)

import unittest

from gateway.intake import DuplicateResult, IntakeDraft


class IntakeDraftTests(unittest.TestCase):
    def setUp(self):
        self.draft = IntakeDraft()
        self.revision = self.draft.update_description("Elevator light broken")

    def clear_safety(self):
        self.draft.question_observed(self.revision, sequence=3)
        self.draft.answer_safety(self.revision, sequence=4, no_danger=True)

    def test_safety_requires_question_and_later_answer(self):
        with self.assertRaises(ValueError):
            self.draft.answer_safety(self.revision, sequence=2, no_danger=True)
        self.draft.question_observed(self.revision, sequence=3)
        with self.assertRaises(ValueError):
            self.draft.answer_safety(self.revision, sequence=3, no_danger=True)
        self.assertFalse(self.draft.snapshot.safety_cleared)
        self.draft.answer_safety(self.revision, sequence=4, no_danger=True)
        self.assertTrue(self.draft.snapshot.safety_cleared)
        with self.assertRaises(ValueError):
            self.draft.question_observed(self.revision, sequence=4)
        self.assertTrue(self.draft.snapshot.safety_cleared)

    def test_creation_needs_all_local_gates_and_either_sms_choice(self):
        for choice in (True, False):
            with self.subTest(choice=choice):
                draft = IntakeDraft()
                rev = draft.update_description("Broken light")
                draft.question_observed(rev, sequence=1)
                draft.answer_safety(rev, sequence=2, no_danger=True)
                with self.assertRaises(ValueError):
                    draft.review_observed(rev, sequence=3)
                draft.record_duplicate(rev, DuplicateResult.CLEAR)
                draft.review_observed(rev, sequence=3)
                with self.assertRaises(ValueError):
                    draft.approve(rev, sequence=3)
                draft.approve(rev, sequence=4)
                self.assertFalse(draft.locally_ready(rev))
                with self.assertRaises(ValueError):
                    draft.choose_text_updates(rev, sequence=5, accept=choice)
                draft.text_offer_observed(rev, sequence=5)
                draft.choose_text_updates(rev, sequence=6, accept=choice)
                self.assertTrue(draft.locally_ready(rev))

    def test_correction_invalidates_all_issue_gates(self):
        self.clear_safety()
        self.draft.record_duplicate(self.revision, DuplicateResult.CLEAR)
        self.draft.review_observed(self.revision, sequence=5)
        self.draft.approve(self.revision, sequence=6)
        self.draft.text_offer_observed(self.revision, sequence=7)
        self.draft.choose_text_updates(self.revision, sequence=8, accept=False)
        new = self.draft.update_description("Light and door broken")
        self.assertFalse(self.draft.locally_ready(new))
        with self.assertRaises(ValueError):
            self.draft.approve(self.revision, sequence=9)
        self.assertIsNone(self.draft.snapshot.safety_question_sequence)
        self.assertEqual(self.draft.snapshot.duplicate, DuplicateResult.UNKNOWN)
        self.assertIsNone(self.draft.snapshot.text_updates)

    def test_replayed_events_do_not_reset_or_replace_current_choice(self):
        self.clear_safety()
        self.draft.record_duplicate(self.revision, DuplicateResult.CLEAR)
        self.draft.review_observed(self.revision, sequence=5)
        self.draft.approve(self.revision, sequence=6)
        self.draft.text_offer_observed(self.revision, sequence=7)
        self.draft.choose_text_updates(self.revision, sequence=8, accept=False)
        self.draft.question_observed(self.revision, sequence=3)
        self.draft.answer_safety(self.revision, sequence=4, no_danger=True)
        self.draft.review_observed(self.revision, sequence=5)
        self.draft.approve(self.revision, sequence=6)
        self.draft.text_offer_observed(self.revision, sequence=7)
        self.draft.choose_text_updates(self.revision, sequence=8, accept=False)
        self.assertTrue(self.draft.locally_ready(self.revision))
        with self.assertRaises(ValueError):
            self.draft.choose_text_updates(self.revision, sequence=8, accept=True)
        self.assertFalse(self.draft.snapshot.text_updates)

    def test_preserving_safety_keeps_provenance_but_invalidates_other_gates(self):
        self.clear_safety()
        self.draft.record_duplicate(self.revision, DuplicateResult.CLEAR)
        self.draft.review_observed(self.revision, sequence=5)
        self.draft.approve(self.revision, sequence=6)
        self.draft.update_description("Elevator light does not come on", preserve_safety=True)
        snapshot = self.draft.snapshot
        self.assertTrue(snapshot.safety_cleared)
        self.assertEqual(snapshot.safety_question_sequence, 3)
        self.assertEqual(snapshot.safety_answer_sequence, 4)
        self.assertFalse(snapshot.approved)
        self.assertEqual(snapshot.duplicate, DuplicateResult.UNKNOWN)

    def test_preserving_safety_cannot_create_clearance(self):
        with self.assertRaisesRegex(ValueError, "no prior safety clearance"):
            self.draft.update_description("Light does not come on", preserve_safety=True)
        self.assertFalse(self.draft.snapshot.safety_cleared)
        self.assertEqual(self.draft.snapshot.issue_revision, self.revision)

    def test_hazard_latches_and_blocks_later_actions(self):
        self.clear_safety()
        self.draft.report_hazard()
        self.assertFalse(self.draft.locally_ready(self.revision))
        with self.assertRaises(ValueError):
            self.draft.update_description("New issue")
        with self.assertRaises(ValueError):
            self.draft.record_duplicate(self.revision, DuplicateResult.CLEAR)

    def test_hazard_from_stale_issue_latches_without_waiting_for_question(self):
        self.draft.update_description("Other fault")
        self.draft.answer_safety(self.revision, sequence=0, no_danger=False)
        self.assertTrue(self.draft.snapshot.escalated)
        self.assertFalse(self.draft.locally_ready(self.revision + 1))

    def test_ambiguous_or_duplicate_check_never_permits_approval(self):
        self.clear_safety()
        for result in (DuplicateResult.UNKNOWN, DuplicateResult.DUPLICATE):
            self.draft.record_duplicate(self.revision, result)
            with self.assertRaises(ValueError):
                self.draft.review_observed(self.revision, sequence=5)

    def test_new_question_or_duplicate_invalidates_old_approval(self):
        self.clear_safety()
        self.draft.record_duplicate(self.revision, DuplicateResult.CLEAR)
        self.draft.review_observed(self.revision, sequence=5)
        self.draft.approve(self.revision, sequence=6)
        self.draft.text_offer_observed(self.revision, sequence=7)
        self.draft.choose_text_updates(self.revision, sequence=8, accept=True)
        self.draft.question_observed(self.revision, sequence=9)
        self.assertFalse(self.draft.locally_ready(self.revision))
        self.draft.answer_safety(self.revision, sequence=10, no_danger=True)
        self.assertFalse(self.draft.locally_ready(self.revision))
        self.draft.review_observed(self.revision, sequence=11)
        self.draft.approve(self.revision, sequence=12)
        self.draft.record_duplicate(self.revision, DuplicateResult.UNKNOWN)
        self.assertFalse(self.draft.snapshot.approved)
        self.assertFalse(self.draft.locally_ready(self.revision))

    def test_out_of_order_reask_or_review_cannot_reset_later_events(self):
        self.clear_safety()
        self.draft.record_duplicate(self.revision, DuplicateResult.CLEAR)
        self.draft.review_observed(self.revision, sequence=5)
        self.draft.approve(self.revision, sequence=6)
        self.draft.text_offer_observed(self.revision, sequence=7)
        self.draft.choose_text_updates(self.revision, sequence=8, accept=True)
        with self.assertRaises(ValueError):
            self.draft.question_observed(self.revision, sequence=7)
        with self.assertRaises(ValueError):
            self.draft.review_observed(self.revision, sequence=7)
        self.assertTrue(self.draft.locally_ready(self.revision))

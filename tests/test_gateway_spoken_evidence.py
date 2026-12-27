import unittest

from surecall_gateway.spoken_evidence import (
    SAFETY_QUESTION,
    TRANSFER_ANNOUNCEMENT,
    SafetyQuestionEvidence,
    TransferAnnouncementEvidence,
    answer_follows_question,
)
from surecall_gateway.transcript import TranscriptAssembler


class SafetyQuestionEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tracker = SafetyQuestionEvidence("call-1")
        self.tracker.arm(3, after_ms=1000)

    def feed(self, event):
        return self.tracker.feed({"type": "session.output_transcript.delta", **event})

    def test_fragmented_question_and_later_answer_have_ordered_provenance(self):
        self.assertIsNone(
            self.feed(
                {
                    "event_id": "output-1",
                    "delta": "Before we continue, is anyone trapped, hurt, ",
                    "start_ms": 1200,
                    "end_ms": 2000,
                }
            )
        )
        question = self.feed(
            {
                "event_id": "output-2",
                "delta": "or otherwise in immediate danger?",
                "start_ms": 2000,
                "end_ms": 3000,
            }
        )
        self.assertIsNotNone(question)
        self.assertEqual(question.event_ids, ("output-1", "output-2"))
        self.assertIsNone(
            self.feed(
                {
                    "event_id": "output-3",
                    "delta": " Please tell me.",
                    "start_ms": 3000,
                    "end_ms": 3100,
                }
            )
        )
        answer = TranscriptAssembler()
        answer.feed({"event_id": "input-1", "delta": "No", "start_ms": 3100, "end_ms": 3200})
        candidate = answer.flush()
        self.assertTrue(answer_follows_question(question, candidate, 3))
        self.assertFalse(answer_follows_question(question, candidate, 4))

    def test_prior_or_interrupted_question_and_barge_in_do_not_clear_gate(self):
        self.assertIsNone(
            self.feed(
                {
                    "delta": SAFETY_QUESTION,
                    "start_ms": 900,
                    "end_ms": 1900,
                }
            )
        )
        self.tracker.arm(3, after_ms=2000)
        question = self.feed(
            {
                "delta": SAFETY_QUESTION,
                "start_ms": 2100,
                "end_ms": 3000,
            }
        )
        self.assertIsNotNone(question)
        answer = TranscriptAssembler()
        answer.feed({"delta": "No", "start_ms": 2800, "end_ms": 3200})
        self.assertFalse(answer_follows_question(question, answer.flush(), 3))
        self.tracker.arm(4, after_ms=3500)
        self.assertIsNone(
            self.feed(
                {
                    "delta": "Before we continue, is anyone trapped, hurt, ",
                    "start_ms": 3600,
                    "end_ms": 4000,
                }
            )
        )
        self.assertIsNone(
            self.feed(
                {
                    "delta": "or otherwise in immediate danger?",
                    "start_ms": 3900,
                    "end_ms": 4200,
                }
            )
        )

    def test_acknowledgement_without_output_and_uncertain_answer_are_not_evidence(self):
        with self.assertRaises(ValueError):
            self.tracker.feed({"type": "session.input_transcript.delta", "delta": SAFETY_QUESTION})
        self.assertIsNone(
            self.feed(
                {
                    "delta": "Is anyone in danger?",
                    "start_ms": 1200,
                    "end_ms": 1600,
                }
            )
        )
        question = self.feed(
            {
                "delta": SAFETY_QUESTION,
                "start_ms": 4000,
                "end_ms": 5000,
            }
        )
        self.assertIsNotNone(question)
        answer = TranscriptAssembler()
        answer.feed({"delta": "No", "start_ms": 5100, "end_ms": 5200})
        candidates = answer.feed({"delta": "Maybe", "start_ms": 5150, "end_ms": 5300})
        self.assertFalse(answer_follows_question(question, candidates[0], 3))

    def test_prefaced_quotation_is_not_question_evidence(self):
        self.assertIsNone(
            self.feed(
                {
                    "delta": f"I should not ask: {SAFETY_QUESTION}",
                    "start_ms": 1200,
                    "end_ms": 2000,
                }
            )
        )


class TransferAnnouncementEvidenceTests(unittest.TestCase):
    def test_fragmented_announcement_must_follow_acknowledgement(self):
        tracker = TransferAnnouncementEvidence()
        tracker.arm(after_ms=1000)
        self.assertFalse(
            tracker.feed(
                {
                    "type": "session.output_transcript.delta",
                    "delta": TRANSFER_ANNOUNCEMENT,
                    "start_ms": 900,
                    "end_ms": 1000,
                }
            )
        )
        tracker.arm(after_ms=1000)
        self.assertFalse(
            tracker.feed(
                {
                    "type": "session.output_transcript.delta",
                    "delta": "I am going to transfer ",
                    "start_ms": 1100,
                    "end_ms": 1200,
                }
            )
        )
        self.assertTrue(
            tracker.feed(
                {
                    "type": "session.output_transcript.delta",
                    "delta": "you to a live agent.",
                    "start_ms": 1200,
                    "end_ms": 1300,
                }
            )
        )
        self.assertFalse(
            tracker.feed(
                {
                    "type": "session.output_transcript.delta",
                    "delta": TRANSFER_ANNOUNCEMENT,
                    "start_ms": 1400,
                    "end_ms": 1500,
                }
            )
        )

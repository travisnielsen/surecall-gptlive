import unittest

from gateway.spoken_evidence import (
    NORMAL_GOODBYE,
    TRANSFER_ANNOUNCEMENT,
    TRANSFER_FAILURE,
    TerminalPromptEvidence,
    TransferAnnouncementEvidence,
)


def output(text, start_ms, end_ms):
    return {
        "type": "session.output_transcript.delta", "delta": text,
        "start_ms": start_ms, "end_ms": end_ms,
    }


class TransferAnnouncementEvidenceTests(unittest.TestCase):
    def test_fragmented_announcement_must_follow_acknowledgement(self):
        tracker = TransferAnnouncementEvidence()
        tracker.arm(after_ms=1000)
        self.assertFalse(tracker.feed(output(TRANSFER_ANNOUNCEMENT, 900, 1000)))
        tracker.arm(after_ms=1000)
        self.assertFalse(tracker.feed(output("I am going to transfer ", 1100, 1200)))
        self.assertTrue(tracker.feed(output("you to a live agent.", 1200, 1300)))
        self.assertFalse(tracker.feed(output(TRANSFER_ANNOUNCEMENT, 1400, 1500)))

    def test_announcement_may_follow_a_lead_in_but_not_a_preface(self):
        lowered = TRANSFER_ANNOUNCEMENT[0].lower() + TRANSFER_ANNOUNCEMENT[1:]
        for text, expected in (
            ("Thanks, I understand. " + TRANSFER_ANNOUNCEMENT, True),
            ("For that request, " + lowered, True),
            ("I should not say: " + TRANSFER_ANNOUNCEMENT, False),
        ):
            with self.subTest(text=text):
                tracker = TransferAnnouncementEvidence()
                tracker.arm(after_ms=1000)
                self.assertEqual(tracker.feed(output(text, 1100, 2000)) is not None, expected)


class TerminalPromptEvidenceTests(unittest.TestCase):
    def tracker(self, prompt=NORMAL_GOODBYE):
        tracker = TerminalPromptEvidence(prompt)
        tracker.arm(after_ms=1000)
        return tracker

    def test_normal_goodbye_accepts_normalized_word_similarity_at_eighty_percent(self):
        for text in (
            "THANK YOU FOR CALLING CONTOSO HAVE A NICE DAY",
            "Thank you for calling Contosso. Have a nice day.",
            "Thank you for calling Contoso. Have a great day.",
            "Thank you for calling Contoso. Have nice day.",
            "Thank you for calling Contoso. Have a very really great day.",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.tracker().feed(output(text, 1100, 2000)), 2000)

    def test_normal_goodbye_rejects_below_threshold_and_unrelated_speech(self):
        for text in (
            "Thank you for calling Contoso. Have a very really truly great day.",
            "Your work order is scheduled for the next business day.",
            "Have a nice day.",
        ):
            with self.subTest(text=text):
                self.assertIsNone(self.tracker().feed(output(text, 1100, 2000)))

    def test_fragmented_variant_waits_for_final_word_and_emits_once(self):
        tracker = self.tracker()
        self.assertIsNone(tracker.feed(output(
            "Thank you for calling Contoso. Have a great", 1100, 1900,
        )))
        self.assertEqual(tracker.feed(output(" day.", 1900, 2000)), 2000)
        self.assertIsNone(tracker.feed(output(" Goodbye.", 2000, 2100)))

    def test_relaxed_goodbye_preserves_timing_and_overlap_guards(self):
        tracker = self.tracker()
        self.assertIsNone(tracker.feed(output(
            "Thank you for calling Contoso. Have a great day.", 900, 1000,
        )))
        tracker.arm(after_ms=1000)
        self.assertIsNone(tracker.feed(output(
            "Thank you for calling Contoso. Have a great", 1100, 1900,
        )))
        self.assertIsNone(tracker.feed(output(" day.", 1800, 2000)))

    def test_other_prompts_remain_exact(self):
        tracker = self.tracker(TRANSFER_FAILURE)
        self.assertIsNone(tracker.feed(output(TRANSFER_FAILURE.upper(), 1100, 2000)))
        transfer = TransferAnnouncementEvidence()
        transfer.arm(after_ms=1000)
        self.assertFalse(transfer.feed(output(TRANSFER_ANNOUNCEMENT.upper(), 1100, 2000)))

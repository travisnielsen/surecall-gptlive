import unittest
from dataclasses import replace

from surecall_gateway.transcript import (
    ConversationEntry,
    ConversationTranscript,
    TranscriptAssembler,
    TranscriptError,
)


class SyntheticCompletedTurnAssembler(TranscriptAssembler):
    """Model a hypothetical trusted completion, not a GPT-Live event contract."""

    def feed(self, event):
        candidates = super().feed(event)
        if event.get("boundary_trusted") is True:
            final = self.flush()
            if final is not None:
                return candidates[:-1] + (replace(final, boundary_inferred=False),)
        return candidates


def delta(text, start, end, event_id=None):
    event = {"delta": text, "start_ms": start, "end_ms": end}
    if event_id is not None:
        event["event_id"] = event_id
    return event


class TranscriptAssemblerTests(unittest.TestCase):
    def test_conversation_replaces_partial_speech_and_fails_explicitly_on_size_overflow(self):
        history = ConversationTranscript()
        entry = ConversationEntry("caller", "turn-1", ("a",), "100", 1, 0, 0, 0, 100)
        history.retain(entry)
        history.retain(replace(entry, text="100 Main in Chicago", event_ids=("a", "b"), end_ms=200))
        self.assertEqual(len(history.snapshot()), 1)
        self.assertEqual(history.snapshot()[0].text, "100 Main in Chicago")
        history.retain(replace(entry, turn_id="turn-2", text="x" * 16384))
        with self.assertRaisesRegex(TranscriptError, "context limit"):
            history.snapshot()
        history.retain(entry)
        with self.assertRaises(TranscriptError):
            history.snapshot()
        history.clear()
        self.assertEqual(history.snapshot(), ())

    def test_partial_and_final_snapshots_preserve_multiple_facts(self):
        assembler = TranscriptAssembler()
        first = assembler.feed(delta("100 Main Street. ", 0, 100, "a"))
        second = assembler.feed(delta("The elevator light is broken.", 100, 200, "b"))
        self.assertFalse(first[0].final)
        self.assertEqual(second[0].text, "100 Main Street. The elevator light is broken.")
        self.assertEqual(second[0].event_ids, ("a", "b"))
        final = assembler.flush()
        self.assertIsNotNone(final)
        self.assertTrue(final.final)
        self.assertTrue(final.boundary_inferred)
        self.assertFalse(first[0].boundary_inferred)
        self.assertEqual(final.turn_id, first[0].turn_id)
        self.assertFalse(final.uncertain)
        self.assertIsNone(assembler.flush())

    def test_replays_do_not_create_more_turns(self):
        assembler = TranscriptAssembler()
        item = delta("Need help.", 0, 100, "a")
        assembler.feed(item)
        self.assertEqual(assembler.feed(item), ())
        self.assertEqual(assembler.feed(delta("Need help.", 0, 100)), ())
        self.assertEqual(assembler.feed(delta("Need help.", 0, 100, "alias")), ())
        with self.assertRaises(TranscriptError):
            assembler.feed(delta("Different", 100, 200, "alias"))
        self.assertEqual(assembler.flush().event_ids, ("a",))

    def test_overlap_preserves_both_fragments_as_uncertain_candidates(self):
        assembler = TranscriptAssembler()
        assembler.feed(delta("The elevator", 0, 100))
        candidates = assembler.feed(delta("is smoking", 80, 200))
        self.assertEqual([item.text for item in candidates], ["The elevator", "is smoking"])
        self.assertTrue(all(item.uncertain for item in candidates))
        self.assertTrue(candidates[0].final)
        self.assertFalse(candidates[1].final)
        self.assertTrue(assembler.flush().uncertain)

    def test_overlap_after_idle_flush_is_uncertain_when_enabled(self):
        assembler = TranscriptAssembler(detect_late_overlap=True)
        assembler.feed(delta("Nobody is hurt", 0, 100))
        self.assertFalse(assembler.flush().uncertain)
        continuation = assembler.feed(delta("but there is smoke", 80, 200))[0]
        self.assertTrue(continuation.uncertain)
        self.assertEqual(continuation.overlaps_turn_ids, ("turn-1",))
        self.assertTrue(assembler.flush().uncertain)
        self.assertFalse(assembler.feed(delta("next", 201, 300))[0].uncertain)

    def test_late_overlap_with_finalized_turn_while_another_turn_is_active(self):
        assembler = TranscriptAssembler(detect_late_overlap=True)
        assembler.feed(delta("Nobody is hurt", 0, 100))
        assembler.flush()
        assembler.feed(delta("another utterance", 2000, 2100))
        late = assembler.feed(delta("but there is smoke", 80, 120))[-1]
        self.assertTrue(late.uncertain)
        self.assertEqual(late.overlaps_turn_ids, ("turn-1",))

    def test_late_fragment_can_overlap_multiple_finalized_turns(self):
        assembler = TranscriptAssembler(detect_late_overlap=True)
        assembler.feed(delta("first", 0, 100))
        assembler.flush()
        assembler.feed(delta("second", 100, 200))
        assembler.flush()
        late = assembler.feed(delta("continuation", 90, 120))[0]
        self.assertEqual(late.overlaps_turn_ids, ("turn-1", "turn-2"))
        self.assertTrue(late.uncertain)

    def test_gap_finishes_one_candidate_before_next(self):
        assembler = TranscriptAssembler(gap_ms=100)
        assembler.feed(delta("First", 0, 100))
        candidates = assembler.feed(delta("Second", 250, 300))
        self.assertEqual(
            [(item.text, item.final) for item in candidates],
            [
                ("First", True),
                ("Second", False),
            ],
        )
        self.assertNotEqual(candidates[0].turn_id, candidates[1].turn_id)

    def test_invalid_reused_and_over_limit_events_fail_explicitly(self):
        assembler = TranscriptAssembler(max_events=2, max_chars=8)
        assembler.feed(delta("a", 0, 1, "id"))
        with self.assertRaises(TranscriptError):
            assembler.feed(delta("b", 1, 2, "id"))
        assembler.feed(delta("b", 1, 2, "id2"))
        with self.assertRaises(TranscriptError):
            assembler.feed(delta("c", 2, 3))
        with self.assertRaises(TranscriptError):
            TranscriptAssembler().feed(delta("x", True, 2))
        assembler = TranscriptAssembler(max_chars=2)
        assembler.feed(delta("ab", 0, 1))
        with self.assertRaises(TranscriptError):
            assembler.feed(delta("c", 1, 2))

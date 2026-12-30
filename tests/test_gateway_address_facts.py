import unittest

from gateway.address_facts import collect_address
from gateway.call_observer import CallerObservation
from gateway.observation_fence import ObservationRevision
from gateway.observation_state import ObservedTurn
from tests.test_gateway_call_observer import observation


def turn(turn_id, start, end, **facts):
    return ObservedTurn(
        turn_id,
        (f"event-{turn_id}",),
        False,
        False,
        CallerObservation.model_validate(observation(issue_description=None, **facts)),
        ObservationRevision(1, 0, 0),
        None,
        start,
        end,
    )


def provided(value):
    return {"state": "provided", "value": value, "evidence": value}


def denied(value):
    return {"state": "negated", "value": value, "evidence": f"not {value}"}


class AddressFactsTests(unittest.TestCase):
    def test_multi_fact_turn_can_supply_two_components(self):
        candidate = collect_address(
            (turn("a", 0, 10, street_number=[provided("100")], city=[provided("Chicago")]),)
        )
        self.assertTrue(candidate.ready)
        self.assertEqual((candidate.street_number, candidate.city), ("100", "Chicago"))
        self.assertEqual(candidate.source_turns, ("a",))

    def test_unresolved_third_component_blocks_two_other_components(self):
        candidate = collect_address(
            (
                turn("a", 0, 10, street_number=[provided("100")], street_name=[provided("Wacker")]),
                turn("b", 20, 30, city=[provided("Chicago"), provided("Evanston")]),
            )
        )
        self.assertFalse(candidate.ready)
        self.assertEqual(candidate.unresolved, frozenset({"city"}))

    def test_explicit_correction_resolves_prior_conflict(self):
        initial = turn("a", 0, 10, street_number=[provided("100")], city=[provided("Chicago")])
        conflict = turn("b", 20, 30, street_number=[provided("200")])
        clarification = turn("c", 40, 50, street_number=[denied("100"), provided("200")])
        self.assertFalse(collect_address((initial, conflict)).ready)
        candidate = collect_address((initial, conflict, clarification))
        self.assertTrue(candidate.ready)
        self.assertEqual(candidate.street_number, "200")
        self.assertEqual(candidate.source_turns, ("a", "b", "c"))

    def test_negated_third_component_cannot_be_ignored(self):
        candidate = collect_address(
            (
                turn("a", 0, 10, street_number=[provided("100")], street_name=[provided("Wacker")]),
                turn("b", 20, 30, city=[denied("Chicago")]),
            )
        )
        self.assertFalse(candidate.ready)
        self.assertIn("city", candidate.unresolved)

    def test_uncertain_turns_are_not_used_as_a_verified_candidate(self):
        first = turn("a", 0, 10, street_number=[provided("100")])
        uncertain = turn(
            "c", 20, 30, city=[{"state": "uncertain", "value": None, "evidence": "not sure"}]
        )
        self.assertFalse(collect_address((first, uncertain)).ready)

    def test_invalid_component_is_rejected(self):
        candidate = turn("a", 0, 10, street_number=[provided("1" * 21)])
        with self.assertRaises(ValueError):
            collect_address((candidate,))


if __name__ == "__main__":
    unittest.main()

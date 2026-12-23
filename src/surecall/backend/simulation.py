from dataclasses import dataclass
from enum import StrEnum


class SimulatedOutcome(StrEnum):
    SUCCESS = "success"
    FAILURE = "failure"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class SimulatedSubmission:
    outcome: SimulatedOutcome
    retry_automatically: bool = False


def simulate_submission(outcome: SimulatedOutcome) -> SimulatedSubmission:
    """Return a simulated outcome; no provider call or work-order write occurs."""
    if not isinstance(outcome, SimulatedOutcome):
        raise ValueError("invalid simulated outcome")
    return SimulatedSubmission(outcome)

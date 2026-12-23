"""Create a conservative inventory using demo catalog identifiers."""

from __future__ import annotations

import argparse
import csv
import re
from html.parser import HTMLParser
from pathlib import Path

EXCLUDED = {"NW-TC9011", "NW-TC9015"}
MAPPING_VERSION = "4"

CONDITION_TOPICS = {
    "call": r"\b(call|caller|conversation)\b",
    "address": r"\b(address|building|location)\b",
    "work-order": r"\b(work[\s-]?order|order|status)\b",
    "lookup": r"\b(lookup|search|database|provider)\b",
    "safety": r"\b(safety|safe|hazard|emergency|injury|trapped)\b",
    "handoff": r"\b(handoff|transfer|human|agent)\b",
    "language": r"\b(language|english|portuguese)\b",
    "keypad": r"\b(keypad|dtmf)\b",
}

HAZARD_EVIDENCE = (
    "Injected hazard only: tests/test_backend.py::"
    "BackendTests.test_hazard_during_concurrent_lookup_withholds_result; "
    "speech recognition, workflow stage and transfer not tested."
)
LOCAL_ANALOGUES = {
    "AV-TC9001": HAZARD_EVIDENCE,
    "IC-TC9006": (
        "Pending lookup analogue only: tests/test_backend.py::"
        "BackendTests.test_explicit_cancellation_discards_pending_results; no voice tested."
    ),
    "IC-TC9007": (
        "Injected timeout only: tests/test_backend.py::"
        "BackendTests.test_lookup_timeout_does_not_return_a_fabricated_order; no voice tested."
    ),
    "IC-TC9008": (
        "Demo unavailable outcome only: tests/test_lookup.py::"
        "LookupTests.test_unavailable_is_not_not_found; no voice tested."
    ),
    "WS-TC9016": (
        "Demo lookup analogue only: tests/test_lookup.py::"
        "LookupTests.test_peer_open_order_semantics_without_mutation; no spoken status tested."
    ),
    "WS-TC9020": (
        "Demo lookup analogue only: tests/test_lookup.py::"
        "LookupTests.test_peer_open_order_semantics_without_mutation; no spoken status tested."
    ),
    "WS-TC9018": (
        "Injected timeout only: tests/test_backend.py::"
        "BackendTests.test_lookup_timeout_does_not_return_a_fabricated_order; no voice tested."
    ),
    "WS-TC9019": (
        "Demo unavailable outcome only: tests/test_lookup.py::"
        "LookupTests.test_unavailable_is_not_not_found; no voice tested."
    ),
    "WS-TC9017": (
        "Pending lookup analogue only: tests/test_backend.py::"
        "BackendTests.test_explicit_cancellation_discards_pending_results; no voice tested."
    ),
    "NW-TC9009": (
        "Injected draft and safety state only: tests/test_simulation.py::"
        "SimulationTests.test_outcomes_do_not_bypass_draft_safety_or_creation_gate; "
        "no intake speech tested."
    ),
    "NW-TC9010": (
        "Injected draft and safety state only: tests/test_simulation.py::"
        "SimulationTests.test_outcomes_do_not_bypass_draft_safety_or_creation_gate; "
        "no intake speech tested."
    ),
    "NW-TC9012": (
        "Demo outcome after injected draft and safety state: tests/test_simulation.py::"
        "SimulationTests.test_outcomes_do_not_bypass_draft_safety_or_creation_gate; "
        "no order created or confirmation spoken."
    ),
    "NW-TC9013": (
        "Demo outcome after injected draft and safety state: tests/test_simulation.py::"
        "SimulationTests.test_outcomes_do_not_bypass_draft_safety_or_creation_gate; "
        "no provider or spoken response tested."
    ),
    "NW-TC9014": (
        "Demo unknown outcome after draft and safety: tests/test_simulation.py::"
        "SimulationTests.test_outcomes_do_not_bypass_draft_safety_or_creation_gate; "
        "no provider timeout or spoken response tested."
    ),
}


def is_emergency_series(series: str) -> bool:
    category, separator, label = series.casefold().partition(" - ")
    return bool(
        separator
        and category.endswith("-emergency")
        and label == f"{category.removesuffix('-emergency')} emergency reports"
    )


def component_evidence(case_id: str, series: str, catalog_status: str) -> tuple[str, str]:
    if catalog_status == "excluded":
        return "excluded", "Catalog exclusion; no execution."
    evidence = LOCAL_ANALOGUES.get(case_id, "")
    if is_emergency_series(series):
        evidence = HAZARD_EVIDENCE
    if catalog_status == "on_hold":
        return "blocked", evidence or "Catalog hold; no matching local analogue recorded."
    if evidence:
        return "simulated-only", evidence
    return "blocked", "No case-specific local analogue recorded."


def required_evidence(case_id: str, series: str, catalog_status: str) -> str:
    if catalog_status == "excluded":
        return "Not applicable; catalog exclusion."
    prefix = "Resolve catalog hold; " if catalog_status == "on_hold" else ""
    if is_emergency_series(series) or case_id == "AV-TC9001":
        return prefix + "Authorized voice recognition, call-stage behavior and actual handoff."
    if case_id.startswith("WS-"):
        return prefix + "Authorized voice execution with verified lookup and failure handling."
    if case_id.startswith("NW-"):
        return prefix + "Authorized voice intake and, where applicable, safety and persistence."
    if case_id.startswith("AV-"):
        return prefix + "Authorized voice execution and address-validation evidence."
    if case_id.startswith("IC-"):
        return prefix + "Authorized voice intake and any case-specific lookup or handoff evidence."
    return prefix + "Catalog inputs and authorized end-to-end voice/phone execution."


def describe_conditions(value: str) -> tuple[str, str]:
    """Keep safe topic hints, not potentially identifying source text."""
    normalized = " ".join(value.split())
    if not normalized:
        return "empty", "None recorded in the source Conditions field."
    topics = [
        name for name, pattern in CONDITION_TOPICS.items() if re.search(pattern, normalized, re.I)
    ]
    if normalized.casefold() == "call connected":
        return "recorded", "Call connected."
    return "recorded", ", ".join(topics) if topics else "Other; consult the source."


class CatalogParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.holds: dict[str, str] = {}
        self.cases: list[tuple[str, list[str]]] = []
        self.section: str | None = None
        self.section_depth = 0
        self.hold_id: str | None = None
        self.hold_text: list[str] | None = None
        self.case_id: str | None = None
        self.cells: list[str] = []
        self.cell: list[str] | None = None
        self.last_case_id: str | None = None
        self.detail_case_id: str | None = None
        self.detail_label: list[str] | None = None
        self.label = ""
        self.condition_text: list[str] | None = None
        self.conditions: dict[str, tuple[str, str]] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_dict = dict(attrs)
        if tag == "section":
            if self.section is not None:
                self.section_depth += 1
            elif attrs_dict.get("id") in {"coverage-summary", "panel-cases"}:
                self.section = attrs_dict["id"]
                self.section_depth = 1
        if self.section == "coverage-summary":
            if tag == "li":
                self.hold_id, self.hold_text = None, []
            elif tag == "a" and self.hold_text is not None:
                href = attrs_dict.get("href") or ""
                if href.startswith("#"):
                    self.hold_id = href[1:]
        elif self.section == "panel-cases":
            if tag == "tr" and attrs_dict.get("id"):
                self.case_id, self.cells = attrs_dict["id"], []
            elif tag == "tr" and "detail" in (attrs_dict.get("class") or "").split():
                if self.last_case_id is None:
                    raise ValueError("case detail is missing its preceding case")
                self.detail_case_id = self.last_case_id
            elif tag == "button" and attrs_dict.get("data-close-details"):
                if attrs_dict["data-close-details"] != self.detail_case_id:
                    raise ValueError("case detail does not match its preceding case")
            elif tag == "td" and self.case_id is not None:
                self.cell = []
            elif tag == "dt" and self.detail_case_id is not None:
                self.detail_label = []
            elif tag == "dd" and self.detail_case_id is not None and self.label == "Conditions":
                self.condition_text = []

    def handle_data(self, data: str) -> None:
        if self.hold_text is not None:
            self.hold_text.append(data)
        if self.cell is not None:
            self.cell.append(data)
        if self.detail_label is not None:
            self.detail_label.append(data)
        if self.condition_text is not None:
            self.condition_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self.section == "coverage-summary" and tag == "li" and self.hold_text is not None:
            if not self.hold_id:
                raise ValueError("coverage hold is missing its case ID")
            self.holds[self.hold_id] = " ".join(" ".join(self.hold_text).split())
            self.hold_id, self.hold_text = None, None
        elif self.section == "panel-cases":
            if tag == "td" and self.cell is not None:
                self.cells.append(" ".join(" ".join(self.cell).split()))
                self.cell = None
            elif tag == "tr" and self.case_id is not None:
                if len(self.cells) != 9:
                    raise ValueError(f"unexpected catalog row shape: {self.case_id}")
                self.cases.append((self.case_id, self.cells))
                self.last_case_id = self.case_id
                self.case_id = None
            elif tag == "dt" and self.detail_label is not None:
                self.label = " ".join(" ".join(self.detail_label).split())
                self.detail_label = None
            elif tag == "dd" and self.condition_text is not None:
                if self.detail_case_id is None or self.detail_case_id in self.conditions:
                    raise ValueError("missing or duplicate case conditions")
                self.conditions[self.detail_case_id] = describe_conditions(
                    " ".join(self.condition_text)
                )
                self.condition_text = None
                self.label = ""
            elif tag == "tr" and self.detail_case_id is not None:
                self.detail_case_id = None
        if tag == "section" and self.section is not None:
            self.section_depth -= 1
            if self.section_depth == 0:
                self.section = None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    catalog = CatalogParser()
    catalog.feed(args.catalog.read_text(encoding="utf-8"))
    ids = {case_id for case_id, _ in catalog.cases}
    if not ids or len(ids) != len(catalog.cases):
        raise ValueError("catalog case IDs are empty or duplicated")
    if not EXCLUDED <= ids or not catalog.holds.keys() <= ids:
        raise ValueError("catalog holds or exclusions do not match its case IDs")
    if catalog.conditions.keys() != ids:
        raise ValueError("catalog case Conditions fields are missing or mismatched")
    with args.output.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(
            [
                "mapping_version",
                "case_id",
                "name",
                "scope",
                "call_outcome",
                "series",
                "evaluation_scope",
                "open_items",
                "source_conditions_status",
                "source_condition_topics",
                "source_dependency_reference",
                "catalog_status",
                "experiment_status",
                "reason",
                "component_status",
                "component_evidence",
                "end_to_end_evidence_required",
            ]
        )
        for case_id, cells in catalog.cases:
            if case_id in EXCLUDED:
                catalog_status, status, reason = "excluded", "excluded", "Catalog exclusion."
            elif case_id in catalog.holds:
                catalog_status, status = "on_hold", "blocked"
                reason = "Catalog hold; resolve source issue before execution."
            else:
                catalog_status, status = "covered_in_design", "blocked"
                reason = "End-to-end scenario has not been run; platform evidence is unavailable."
            component_status, evidence = component_evidence(case_id, cells[5], catalog_status)
            conditions_status, condition_topics = catalog.conditions[case_id]
            dependency_reference = f"Original catalog: #{case_id}, Conditions"
            if catalog_status == "on_hold":
                dependency_reference += f"; coverage-summary hold #{case_id}"
            writer.writerow(
                [
                    MAPPING_VERSION,
                    case_id,
                    cells[1],
                    cells[2],
                    cells[3],
                    cells[5],
                    cells[6],
                    cells[8],
                    conditions_status,
                    condition_topics,
                    dependency_reference,
                    catalog_status,
                    status,
                    reason,
                    component_status,
                    evidence,
                    required_evidence(case_id, cells[5], catalog_status),
                ]
            )


if __name__ == "__main__":
    main()

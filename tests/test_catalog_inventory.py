import csv
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tools.catalog_inventory import (
    CatalogParser,
    component_evidence,
    describe_conditions,
    main,
    required_evidence,
)


class CatalogInventoryTests(unittest.TestCase):
    def test_extracts_case_and_hold_without_treating_detail_rows_as_cases(self) -> None:
        parser = CatalogParser()
        parser.feed(
            '<section id="coverage-summary"><ul><li><a href="#IC-TC9005">IC-TC9005</a>'
            " Deferred</li></ul></section>"
            '<section id="panel-cases"><table><tr id="IC-TC9005">'
            + "".join(f"<td>{value}</td>" for value in range(9))
            + '</tr><tr class="detail"><td>detail</td></tr></table></section>'
        )
        self.assertEqual(parser.cases[0][0], "IC-TC9005")
        self.assertEqual(len(parser.cases), 1)
        self.assertIn("Deferred", parser.holds["IC-TC9005"])

    def test_component_analogues_do_not_override_catalog_holds_or_exclusions(self) -> None:
        series = "demo-emergency - Demo Emergency Reports"
        status, evidence = component_evidence("IC-TC9003", series, "covered_in_design")
        self.assertEqual(status, "simulated-only")
        self.assertIn("speech recognition", evidence)
        self.assertEqual(component_evidence("IC-TC9003", series, "on_hold")[0], "blocked")
        self.assertEqual(component_evidence("NW-TC9011", "Standalone", "excluded")[0], "excluded")
        self.assertEqual(
            component_evidence("IC-TC9004", "demo-unclear-emergency", "covered_in_design")[
                0
            ],
            "blocked",
        )
        self.assertEqual(
            component_evidence(
                "IC-TC9004", "other - Unrelated Emergency Reports", "covered_in_design"
            )[0],
            "blocked",
        )
        self.assertIn(
            "Resolve catalog hold", required_evidence("WS-TC9018", "Standalone", "on_hold")
        )
        self.assertEqual(
            required_evidence("NW-TC9011", "Standalone", "excluded"),
            "Not applicable; catalog exclusion.",
        )

    def test_extracts_case_conditions_without_copying_source_details(self) -> None:
        parser = CatalogParser()
        cells = "".join(f"<td>{value}</td>" for value in range(9))
        parser.feed(
            '<section id="panel-cases"><table>'
            f'<tr id="IC-TC9002">{cells}</tr>'
            '<tr class="detail"><td><button data-close-details="IC-TC9002"></button>'
            "<dl><dt>Conditions</dt><dd><pre>Caller at 123 Private Lane; "
            "work order exists</pre></dd></dl></td></tr>"
            f'<tr id="IC-TC9003">{cells}</tr>'
            '<tr class="detail"><td><button data-close-details="IC-TC9003"></button>'
            "<dl><dt>Conditions</dt><dd>Call connected</dd></dl></td></tr>"
            "</table></section>"
        )
        self.assertEqual(parser.conditions["IC-TC9002"], ("recorded", "call, work-order"))
        self.assertEqual(parser.conditions["IC-TC9003"], ("recorded", "Call connected."))
        self.assertNotIn("Private", repr(parser.conditions))
        self.assertEqual(
            describe_conditions(""), ("empty", "None recorded in the source Conditions field.")
        )

    def test_rejects_mismatched_case_detail(self) -> None:
        parser = CatalogParser()
        cells = "".join(f"<td>{value}</td>" for value in range(9))
        with self.assertRaisesRegex(ValueError, "does not match"):
            parser.feed(
                f'<section id="panel-cases"><tr id="IC-TC9002">{cells}</tr>'
                '<tr class="detail"><td><button data-close-details="IC-TC9003"></button>'
            )

    def test_inventory_preserves_holds_and_omits_condition_details(self) -> None:
        cells = "".join(f"<td>{value}</td>" for value in range(9))
        cases = []
        for case_id in ("IC-TC9005", "NW-TC9011", "NW-TC9015"):
            cases.append(
                f'<tr id="{case_id}">{cells}</tr><tr class="detail"><td>'
                f'<button data-close-details="{case_id}"></button>'
                "<dl><dt>Conditions</dt><dd>Caller at 123 Private Lane</dd></dl>"
                "</td></tr>"
            )
        html = (
            '<section id="coverage-summary"><li><a href="#IC-TC9005">IC-TC9005</a>'
            " Deferred</li></section>"
            '<section id="panel-cases"><table>' + "".join(cases) + "</table></section>"
        )
        with TemporaryDirectory() as directory:
            source = Path(directory) / "catalog.html"
            output = Path(directory) / "inventory.csv"
            source.write_text(html, encoding="utf-8")
            with patch("sys.argv", ["catalog_inventory", str(source), str(output)]):
                main()
            generated = output.read_text(encoding="utf-8")
            with output.open(encoding="utf-8", newline="") as stream:
                rows = list(csv.DictReader(stream))
        self.assertNotIn("Private Lane", generated)
        self.assertEqual({row["mapping_version"] for row in rows}, {"4"})
        self.assertEqual(rows[0]["experiment_status"], "blocked")
        self.assertEqual(rows[0]["component_status"], "blocked")
        self.assertIn("coverage-summary", rows[0]["source_dependency_reference"])
        self.assertEqual([row["experiment_status"] for row in rows[1:]], ["excluded", "excluded"])

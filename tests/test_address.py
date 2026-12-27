import unittest

from surecall_backend.backend.address import Address, address_matches


class AddressMatchingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.stored = Address("12", "Main Street", "Montréal")

    def test_any_two_real_fields_match(self) -> None:
        for supplied in (
            Address("12", "Main St.", ""),
            Address("12", "", "Montreal"),
            Address("", "main street", "MONTREAL"),
        ):
            with self.subTest(supplied=supplied):
                self.assertTrue(address_matches(self.stored, supplied))

    def test_fewer_than_two_fields_or_missing_placeholders_do_not_match(self) -> None:
        self.assertFalse(address_matches(self.stored, Address("12", "Other Road", "Other City")))
        incomplete = Address("12", "missing-street_name", "missing-city")
        self.assertFalse(address_matches(incomplete, incomplete))
        incomplete = Address("12", "unknown", "N/A")
        self.assertFalse(address_matches(incomplete, incomplete))
        self.assertFalse(address_matches(Address(), Address()))

    def test_embedded_number_and_street_abbreviations(self) -> None:
        self.assertTrue(address_matches(self.stored, Address("", "12 Main St", "")))
        self.assertTrue(address_matches(self.stored, Address("12", "12 Main St", "")))
        self.assertTrue(
            address_matches(Address("7", "Saint Paul Street", ""), Address("7", "St Paul St", ""))
        )
        self.assertFalse(address_matches(self.stored, Address("99", "12 Main St", "wrong")))

    def test_conflicting_or_unverifiable_third_field_blocks_match(self) -> None:
        for supplied in (
            Address("99", "Main Street", "Montreal"),
            Address("12", "Other Road", "Montreal"),
            Address("12", "Main Street", "Other City"),
        ):
            with self.subTest(supplied=supplied):
                self.assertFalse(address_matches(self.stored, supplied))
        self.assertFalse(
            address_matches(Address("12", "Main Street", ""), Address("12", "Main Street", "Paris"))
        )


if __name__ == "__main__":
    unittest.main()

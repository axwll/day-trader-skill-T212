"""Scanner symbol -> Trading 212 ticker. Real rows from the demo instrument list (2026-12-03)."""
import unittest

import fake_api  # noqa: F401  (puts t212-bot on sys.path)
from instruments import Instruments


def row(ticker, short, ccy, typ="STOCK"):
    return dict(ticker=ticker, shortName=short, currencyCode=ccy, type=typ)


WELL = [
    row("WELL_CA_EQ", "WELL", "CAD"),
    row("HCN_US_EQ", "WELL", "USD"),          # Welltower, still under its old ticker
    row("WELLd1_EQ", "WELL", "EUR", "ETF"),
    row("WELLm_EQ", "WELL", "EUR", "ETF"),
    row("WELLl_EQ", "WELL", "USD", "ETF"),    # Harbor Health Care ETF on London, priced in USD
]


class ResolveTests(unittest.TestCase):
    def test_direct_us_ticker_wins(self):
        ins = Instruments([row("AAL_US_EQ", "AAL", "USD"), row("AALl_EQ", "AAL", "USD", "ETF")])
        self.assertEqual(ins.resolve("AAL"), "AAL_US_EQ")

    def test_well_resolves_to_welltower_not_the_london_etf(self):
        self.assertEqual(Instruments(WELL).resolve("WELL"), "HCN_US_EQ")

    def test_renamed_us_listing_found_by_short_name(self):
        ins = Instruments([row("FB_US_EQ", "META", "USD"), row("METAl_EQ", "META", "USD", "ETF")])
        self.assertEqual(ins.resolve("META"), "FB_US_EQ")

    def test_never_resolves_to_a_non_us_listing(self):
        # A US symbol Trading 212 does not offer must not map to a London ETF of the same name
        ins = Instruments([row("GOLDl_EQ", "GOLD", "USD", "ETF")])
        self.assertIsNone(ins.resolve("GOLD"))

    def test_two_us_listings_with_one_name_is_refused(self):
        ins = Instruments([row("ABC_US_EQ", "XYZ", "USD"), row("DEF_US_EQ", "XYZ", "USD")])
        self.assertIsNone(ins.resolve("XYZ"))

    def test_share_class_symbols(self):
        ins = Instruments([row("BRKB_US_EQ", "BRK.B", "USD")])
        self.assertEqual(ins.resolve("BRK-B"), "BRKB_US_EQ")


if __name__ == "__main__":
    unittest.main()

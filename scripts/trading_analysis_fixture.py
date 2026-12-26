"""Ten synthetic trades of one instrument and what the three behavior Metrics must say about them.

The expected values below were worked out by hand from Context TRADING_ANALYTICS.md; nothing here calls Compute or Go.
Times are written in Asia/Seoul, the source timezone the import declares. Every trade is one opening and one closing
fill with a 0.10 USDT fee each, and no two trades overlap, as the ONE_WAY position mode requires.
"""
from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
import io
from typing import NamedTuple

SEOUL = timezone(timedelta(hours=9))
FEE = Decimal("0.10")
UID = "883800000001"
# Not a secret: a fixed input of the allocation IDs, which order the published allocations. With this value the closing
# allocation of every re-entry (C, E and I) comes before its opening one, so a reader that relies on the order is caught.
IDENTITY_KEY = "integration-synthetic-identity-key-02"


class Trade(NamedTuple):
    direction: str
    quantity: int
    entry: int
    exit: int
    opened: str
    closed: str

    @property
    def closing_pnl(self):
        change = self.exit - self.entry if self.direction == "LONG" else self.entry - self.exit
        return Decimal(change * self.quantity)

    @property
    def net_pnl(self):
        return self.closing_pnl - 2 * FEE

    @property
    def notional(self):
        return Decimal(self.quantity * self.entry)


TRADES = {
    "A": Trade("LONG", 2, 100, 110, "2026-01-02 10:00:00", "2026-01-02 10:10:00"),
    "B": Trade("LONG", 4, 100, 95, "2026-01-02 10:20:00", "2026-01-02 10:40:00"),
    "C": Trade("LONG", 6, 100, 105, "2026-01-02 10:50:00", "2026-01-02 11:10:00"),
    "D": Trade("SHORT", 3, 100, 102, "2026-01-02 12:00:00", "2026-01-02 12:30:00"),
    "E": Trade("SHORT", 3, 100, 90, "2026-01-02 12:45:00", "2026-01-02 13:15:00"),
    "F": Trade("LONG", 5, 100, 98, "2026-01-02 14:00:00", "2026-01-02 14:50:00"),
    "G": Trade("LONG", 2, 100, 101, "2026-01-02 15:30:00", "2026-01-02 15:40:00"),
    "H": Trade("LONG", 8, 100, 99, "2026-01-02 16:00:00", "2026-01-02 16:30:00"),
    "I": Trade("LONG", 2, 100, 101, "2026-01-02 16:31:00", "2026-01-02 16:41:00"),
    # The next day, outside the analysis period.
    "J": Trade("LONG", 1, 100, 101, "2026-01-03 12:00:00", "2026-01-03 12:10:00"),
}
OUTSIDE = "J"
LOSSES = {"B", "D", "F", "H"}
PERIOD = {"startInclusive": "2026-01-02T00:00:00Z", "endExclusive": "2026-01-03T00:00:00Z"}
# The same instants as PERIOD, written with an offset.
PERIOD_WITH_OFFSET = {"startInclusive": "2026-01-02T09:00:00+09:00", "endExclusive": "2026-01-03T09:00:00+09:00"}
# Also covers J.
WIDER_PERIOD = {"startInclusive": "2026-01-02T00:00:00Z", "endExclusive": "2026-01-04T00:00:00Z"}

MINUTE = 60_000_000

# F has no entry in the 30 minutes after it: G opened 40 minutes later. C, E and I follow B, D and H.
REENTRY = {"eligibleLossCount": 4, "lossWithEntryCount": 3, "relatedEntryCount": 3, "sameSymbolCount": 3,
           "differentSymbolCount": 0, "entryWithinWindowRate": Fraction(3, 4),
           "elapsedTimeDistribution": {"count": 3, "minimum": Fraction(1 * MINUTE), "median": Fraction(10 * MINUTE),
                                       "maximum": Fraction(15 * MINUTE)}}
EXPOSURE = {"pairCount": 3, "increasedCount": 1, "equalCount": 1, "decreasedCount": 1,
            "medianNextEntryVsLossEpisodeRatio": Fraction(1)}
# Wins last 10, 20, 30, 10 and 10 minutes (A, C, E, G, I), losses 20, 30, 50 and 30 (B, D, F, H).
HOLDING = {"winCount": 5, "lossCount": 4, "breakevenCount": 0, "unavailableCount": 0,
           "medianDifferenceMicroseconds": Fraction(20 * MINUTE), "medianRatio": Fraction(3)}

# Only H has the three earlier trades of its instrument and direction a baseline needs: A, B, C, F and G, median 400.
PAIRS = {
    ("B", "C"): {"lossNotional": 400, "entryNotional": 600, "absoluteDelta": 200, "ratio": Fraction(3, 2),
                 "percentageDelta": Fraction(1, 2), "baselineEpisodeCount": 1, "baselineMedian": None,
                 "baselineRatio": None, "baselineDelta": None, "baselineReason": "INSUFFICIENT_PRIOR_BASELINE"},
    ("D", "E"): {"lossNotional": 300, "entryNotional": 300, "absoluteDelta": 0, "ratio": Fraction(1),
                 "percentageDelta": Fraction(0), "baselineEpisodeCount": 0, "baselineMedian": None,
                 "baselineRatio": None, "baselineDelta": None, "baselineReason": "INSUFFICIENT_PRIOR_BASELINE"},
    ("H", "I"): {"lossNotional": 800, "entryNotional": 200, "absoluteDelta": -600, "ratio": Fraction(1, 4),
                 "percentageDelta": Fraction(-3, 4), "baselineEpisodeCount": 5, "baselineMedian": Fraction(400),
                 "baselineRatio": Fraction(1, 2), "baselineDelta": Fraction(-200), "baselineReason": None},
}

# The least samples a Finding needs: met by the losses (4) and by both holding groups, missed by the three pairs.
FINDING_MINIMUMS = {"reentryEligibleLosses": 4, "exposurePairs": 4, "holdingWins": 5, "holdingLosses": 4}
METRIC_MINIMUMS = {"reentryEligibleLosses": 1, "exposurePairs": 2, "priorBaselineEpisodes": 3, "holdingWins": 2,
                   "holdingLosses": 2}


def instant(text):
    """The UTC instant of a source time."""
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=SEOUL).astimezone(timezone.utc)


def _csv(header, rows):
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\r\n")
    writer.writerow(header)
    writer.writerows(rows)
    return b"\xef\xbb\xbf" + stream.getvalue().encode("utf-8")


def import_files(symbol):
    """The two CSV files a user would upload, by artifact role."""
    fills, positions = [], []
    for number, trade in enumerate(TRADES.values()):
        sides = ("BUY", "SELL") if trade.direction == "LONG" else ("SELL", "BUY")
        legs = ((sides[0], trade.entry, trade.opened, "0"), (sides[1], trade.exit, trade.closed, f"{trade.closing_pnl:.2f}"))
        for leg, (side, price, at, realized) in enumerate(legs):
            identifier = 833800001000 + number * 2 + leg
            fills.append([UID, at, symbol, side, f"{price}.00", trade.quantity, f"{price * trade.quantity}.00",
                          f"{FEE}USDT", realized, str(side == "BUY").lower(), "false", identifier,
                          identifier + 10_000_000_000])
        positions.append([symbol, "Isolated", trade.direction.capitalize(), f"{trade.entry}.00", f"{trade.exit}.00",
                          trade.quantity, trade.quantity, f"{trade.closing_pnl:.2f}", trade.opened, trade.closed, "Closed"])
    return {
        "TRADE_HISTORY": _csv(["Uid", "Time", "Symbol", "Side", "Price", "Quantity", "Amount", "Fee", "Realized Profit",
                               "Buyer", "Maker", "Trade ID", "Order ID"], fills),
        "POSITION_HISTORY": _csv(["Symbol", "Margin Mode", "Position Side", "Entry Price", "Avg. Close Price",
                                  "Max Open Interest", "Closed Vol.", "Closing PNL", "Opened", "Closed", "Status"],
                                 positions),
    }


def exact(value):
    """A public rational or decimal as an exact number; None stays None."""
    if value is None:
        return None
    if isinstance(value, dict):
        return Fraction(int(value["numerator"]), int(value["denominator"]))
    return Fraction(value)


def differences(actual, expected):
    """The names of the expected values that a public object does not have."""
    wrong = []
    for name, value in expected.items():
        found = actual.get(name, "<absent>")
        if isinstance(value, dict):
            wrong += [f"{name}.{inner}" for inner in differences(found if isinstance(found, dict) else {}, value)]
        elif value is None or isinstance(value, str) or found in (None, "<absent>"):
            wrong += [] if found == value else [name]
        elif exact(found) != value:
            wrong.append(name)
    return wrong


def label_of(unit):
    """Which trade a public ReviewUnit is, from its opening time alone."""
    opened = datetime.fromisoformat(unit["openedAt"].replace("Z", "+00:00"))
    return next(label for label, trade in TRADES.items() if instant(trade.opened) == opened)


def unit_differences(unit):
    """What a public ReviewUnit says otherwise than the trade it is."""
    label = label_of(unit)
    trade = TRADES[label]
    closed = datetime.fromisoformat(unit["closedAt"].replace("Z", "+00:00"))
    checks = {
        "direction": unit["direction"] == trade.direction,
        "closedAt": closed == instant(trade.closed),
        "classification": unit["outcome"]["classification"] == ("LOSS" if label in LOSSES else "WIN"),
        "netTradingPnl": exact(unit["outcome"]["netTradingPnl"]["amount"]) == Fraction(trade.net_pnl),
        "initialQuantity": exact(unit["initialQuantity"]["value"]) == trade.quantity,
        "initialNotional": exact(unit["initialNotional"]["amount"]) == Fraction(trade.notional),
        "reconciliation": (unit["reconstructionStatus"], unit["reconciliationStatus"]) == ("COMPLETE", "EXACT"),
    }
    return [label + "." + name for name, ok in checks.items() if not ok]

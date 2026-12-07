"""
Tests for _resolve_wo_titles: bucket WO dicts and turn trade dicts
get the same resolved title.
"""

from comms.services import _resolve_wo_titles
from maintenance.sanitizers import contains_owner_phrasing


def _make_wo(wo_number, title, **extras):
    d = {"work_order_number": wo_number, "title": title}
    d.update(extras)
    return d


def _make_data(wo_dicts_by_bucket, trades=None):
    """Build a minimal data dict matching the generate pipeline shape."""
    data = {}
    for bucket, wo_list in wo_dicts_by_bucket.items():
        data[bucket] = [
            {"property_address": "123 Main", "work_orders": wo_list}
        ] if wo_list else []
    if trades is not None:
        data["turns"] = [
            {
                "unit_key": "1:1",
                "address": "123 Main",
                "unit_label": "Unit 1",
                "trades": trades,
            }
        ]
    return data


class TestResolveTurnTradeTitles:
    """Turn trade titles are resolved identically to bucket WO titles."""

    def test_owner_phrasing_trade_gets_generic_title(self):
        """A turn trade whose original title contains owner phrasing
        gets the generic title derived from the bucket WO dict."""
        wo = _make_wo(
            "101932",
            "The owner got a new stove. The old one needs hauling.",
            work_order_type="turn",
        )
        trade = {"work_order_number": "101932", "title": wo["title"],
                 "bucket": "scheduled", "count_suffix": "", "vendor_name": "",
                 "cost": None}
        data = _make_data(
            {"open": [], "scheduled": [wo], "completed": [], "cancelled": []},
            trades=[trade],
        )
        counts = _resolve_wo_titles(data, {}, contains_owner_phrasing)
        assert wo["title"] == "Unit turnover"
        assert trade["title"] == "Unit turnover"
        assert counts["owner_phrasing_replaced"] == 1

    def test_ai_title_propagated_to_trade(self):
        """When the AI returns a title, both the bucket WO and the trade
        get the AI title."""
        wo = _make_wo("200", "Original long boring title")
        trade = {"work_order_number": "200", "title": wo["title"],
                 "bucket": "open", "count_suffix": "", "vendor_name": "",
                 "cost": None}
        data = _make_data(
            {"open": [wo], "scheduled": [], "completed": [], "cancelled": []},
            trades=[trade],
        )
        ai_titles = {"200": "Fix kitchen faucet"}
        counts = _resolve_wo_titles(data, ai_titles, contains_owner_phrasing)
        assert wo["title"] == "Fix kitchen faucet"
        assert trade["title"] == "Fix kitchen faucet"
        assert counts["ai_title"] == 1

    def test_bucket_and_trade_titles_always_match(self):
        """After resolution, every trade title matches its bucket WO title."""
        wo_a = _make_wo("300", "The owner wants the door fixed.",
                        work_order_type="reactive")
        wo_b = _make_wo("301", "Patch drywall crack")
        trade_a = {"work_order_number": "300", "title": wo_a["title"],
                   "bucket": "open", "count_suffix": "", "vendor_name": "",
                   "cost": None}
        trade_b = {"work_order_number": "301", "title": wo_b["title"],
                   "bucket": "completed", "count_suffix": "", "vendor_name": "",
                   "cost": None}
        data = _make_data(
            {"open": [wo_a], "scheduled": [], "completed": [wo_b],
             "cancelled": []},
            trades=[trade_a, trade_b],
        )
        _resolve_wo_titles(data, {"301": "Drywall patch"}, contains_owner_phrasing)
        assert wo_a["title"] == trade_a["title"] == "Maintenance request"
        assert wo_b["title"] == trade_b["title"] == "Drywall patch"

    def test_zi_wo_title_unchanged_and_propagated(self):
        """Punch-list WOs keep their original title; trade gets same."""
        wo = _make_wo("400", "Inspection punch list", is_punch_list=True)
        trade = {"work_order_number": "400", "title": wo["title"],
                 "bucket": "completed", "count_suffix": " (5 items)",
                 "vendor_name": "", "cost": None}
        data = _make_data(
            {"open": [], "scheduled": [], "completed": [wo], "cancelled": []},
            trades=[trade],
        )
        counts = _resolve_wo_titles(data, {}, contains_owner_phrasing)
        assert wo["title"] == "Inspection punch list"
        assert trade["title"] == "Inspection punch list"
        assert counts["zi_kept"] == 1

    def test_long_ai_title_truncated_on_trade(self):
        """40-char hard cap applies to both bucket and trade titles."""
        wo = _make_wo("500", "Short original")
        long_title = "Replace the broken garbage disposal unit entirely"
        trade = {"work_order_number": "500", "title": wo["title"],
                 "bucket": "open", "count_suffix": "", "vendor_name": "",
                 "cost": None}
        data = _make_data(
            {"open": [wo], "scheduled": [], "completed": [], "cancelled": []},
            trades=[trade],
        )
        ai_titles = {"500": long_title}
        counts = _resolve_wo_titles(data, ai_titles, contains_owner_phrasing)
        assert len(wo["title"]) <= 40
        assert wo["title"] == trade["title"]
        assert counts["ai_title_truncated"] == 1

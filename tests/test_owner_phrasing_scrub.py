"""
Tests for owner-phrasing scrubbing and title fallback.
"""

import pytest

from maintenance.sanitizers import (
    contains_owner_phrasing,
    scrub_owner_phrasing,
    validate_no_third_person_owner,
)


class TestOwnerPhrasingScrub:
    """Owner phrasing is scrubbed from prompt inputs; title fallback works."""

    def test_scrub_the_owner_to_placeholder(self):
        result = scrub_owner_phrasing(
            "The owner got a new stove. The old one needs to be hauled."
        )
        assert result == (
            "[property owner] got a new stove."
            " The old one needs to be hauled."
        )
        validate_no_third_person_owner(result)

    def test_scrub_the_owners_possessive(self):
        result = scrub_owner_phrasing(
            "without the owner's separate approval"
        )
        assert result == "without [property owner]'s separate approval"
        validate_no_third_person_owner(result)

    def test_scrub_owner_has_been(self):
        result = scrub_owner_phrasing(
            "owner has been notified about the leak"
        )
        assert result == "[property owner was] notified about the leak"
        validate_no_third_person_owner(result)

    def test_scrub_informed_the_owner(self):
        result = scrub_owner_phrasing(
            "We informed the owner about the issue"
        )
        assert result == "We informed [property owner] about the issue"
        validate_no_third_person_owner(result)

    def test_scrub_no_vendor_assigned(self):
        result = scrub_owner_phrasing(
            "No vendor has been assigned to this work order"
        )
        assert result == "[no vendor assigned yet] to this work order"
        validate_no_third_person_owner(result)

    def test_scrub_all_four_patterns_pass_validator(self):
        """Every pattern the validator checks is neutralised by the scrub."""
        cases = [
            "the owner approved it",
            "owner has been informed",
            "informed the owner already",
            "no vendor has been assigned yet",
        ]
        for text in cases:
            scrubbed = scrub_owner_phrasing(text)
            validate_no_third_person_owner(scrubbed)  # must not raise

    def test_data_dict_unchanged_after_prompt_build(self):
        """_build_work_order_payload scrubs copies, not the original dict."""
        from comms.services import _build_work_order_payload

        original_desc = "The owner got a new stove."
        wo = {
            "work_order_number": "101932",
            "description": original_desc,
            "scope_of_work": "",
            "work_performed_note": "",
            "title": original_desc,
        }
        groups = [{"property_address": "123 Main", "show_unit": False, "work_orders": [wo]}]
        result = _build_work_order_payload(groups, "Scheduled", name_re=None, send_date=None)
        # The prompt text should contain the placeholder
        assert "[property owner]" in result
        # The original dict must be untouched
        assert wo["description"] == original_desc

    def test_title_fallback_replaces_owner_phrasing(self):
        """When no AI title and original contains owner phrasing, generic title is used."""
        from comms.services import _generic_wo_title

        wo_dict = {"work_order_type": "turn", "title": "The owner got a new stove."}
        assert contains_owner_phrasing(wo_dict["title"])
        assert _generic_wo_title(wo_dict) == "Unit turnover"

    def test_title_fallback_zi_category(self):
        """zi_category is preferred over work_order_type."""
        from comms.services import _generic_wo_title

        wo_dict = {"zi_category": "Appliance", "work_order_type": "preventative"}
        assert _generic_wo_title(wo_dict) == "Appliance repair"

    def test_title_fallback_universal_default(self):
        """Missing work_order_type and zi_category falls back to universal default."""
        from comms.services import _generic_wo_title

        wo_dict = {"title": "The owner needs a repair."}
        assert _generic_wo_title(wo_dict) == "Maintenance"

    def test_normal_title_unaffected(self):
        """A title without owner phrasing is not flagged."""
        assert not contains_owner_phrasing("Fix broken window")

    def test_scrub_empty_and_none(self):
        assert scrub_owner_phrasing("") == ""
        assert scrub_owner_phrasing(None) is None

    def test_contains_checks_all_patterns(self):
        """contains_owner_phrasing catches all validator patterns."""
        assert contains_owner_phrasing("the owner approved")
        assert contains_owner_phrasing("owner has been informed")
        assert contains_owner_phrasing("informed the owner")
        assert contains_owner_phrasing("no vendor has been assigned")
        assert not contains_owner_phrasing("the ownership group")

"""
Tests for the application hub models, sanitiser, score band, and rubric.
"""

import uuid

import pytest
from django.db import IntegrityError

from leasing.application_models import (
    ApplicationGroup,
    Applicant,
    ApplicationNote,
    NoteOrigin,
    Pet,
    ReferenceCheck,
    Scorecard,
    ScorecardLine,
    ScorecardSection,
    compute_score_band,
    sanitise_applicant_payload,
)
from leasing.scorecard_rubric import SCORECARD_RUBRIC


def _uid():
    return str(uuid.uuid4())


# ---------------------------------------------------------------------------
# ApplicationGroup
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestApplicationGroup:
    def test_create_minimal(self):
        grp = ApplicationGroup.objects.create(rentengine_group_id=_uid())
        assert grp.pk is not None
        assert grp.unit is None
        assert grp.rentengine_status == ""
        assert grp.stage == ""
        assert grp.household_score is None
        assert grp.score_band == ""
        assert grp.lowest_applicant_total is None
        assert grp.auto_denied is False
        assert grp.auto_deny_reason == ""
        assert grp.auto_deny_line_key == ""
        assert grp.decision == ""
        assert grp.lease_signed is False
        assert grp.raw_data == {}

    def test_unique_rentengine_group_id(self):
        gid = _uid()
        ApplicationGroup.objects.create(rentengine_group_id=gid)
        with pytest.raises(IntegrityError):
            ApplicationGroup.objects.create(rentengine_group_id=gid)

    def test_auto_deny_fields(self):
        grp = ApplicationGroup.objects.create(
            rentengine_group_id=_uid(),
            auto_denied=True,
            auto_deny_reason="Pets not disclosed or falsified",
            auto_deny_line_key="pets_undisclosed_falsified",
        )
        grp.refresh_from_db()
        assert grp.auto_denied is True
        assert grp.auto_deny_reason == "Pets not disclosed or falsified"
        assert grp.auto_deny_line_key == "pets_undisclosed_falsified"


# ---------------------------------------------------------------------------
# Applicant
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestApplicant:
    def test_create_linked(self):
        grp = ApplicationGroup.objects.create(rentengine_group_id=_uid())
        app = Applicant.objects.create(
            rentengine_application_id=_uid(),
            group=grp,
            first_name="Jane",
            last_name="Doe",
        )
        assert app.pk is not None
        assert app.group_id == grp.pk

    def test_unique_rentengine_application_id(self):
        grp = ApplicationGroup.objects.create(rentengine_group_id=_uid())
        aid = _uid()
        Applicant.objects.create(rentengine_application_id=aid, group=grp)
        with pytest.raises(IntegrityError):
            Applicant.objects.create(rentengine_application_id=aid, group=grp)


# ---------------------------------------------------------------------------
# Scorecard & ScorecardLine
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestScorecard:
    def _make_applicant(self):
        grp = ApplicationGroup.objects.create(rentengine_group_id=_uid())
        return Applicant.objects.create(
            rentengine_application_id=_uid(), group=grp,
        )

    def test_create_scorecard(self):
        applicant = self._make_applicant()
        sc = Scorecard.objects.create(applicant=applicant, total=85)
        assert sc.pk is not None
        assert sc.total == 85

    def test_scorecard_line_fields(self):
        applicant = self._make_applicant()
        sc = Scorecard.objects.create(applicant=applicant)
        line = ScorecardLine.objects.create(
            scorecard=sc,
            section=ScorecardSection.CREDIT,
            line_key="credit_700_plus",
            label="700+ score, no negative items",
            points=20,
            occurrences=1,
            score=20,
            is_auto_deny=False,
            is_banded=False,
        )
        assert line.points == 20
        assert line.occurrences == 1
        assert line.score == 20
        assert line.is_auto_deny is False
        assert line.is_banded is False

    def test_scorecard_line_per_occurrence(self):
        applicant = self._make_applicant()
        sc = Scorecard.objects.create(applicant=applicant)
        line = ScorecardLine.objects.create(
            scorecard=sc,
            section=ScorecardSection.LEGAL_HISTORY,
            line_key="other_misdemeanor_under_3yrs",
            label="Other misdemeanors <3 yrs",
            points=-5,
            occurrences=3,
            score=-15,
        )
        assert line.score == -15

    def test_scorecard_line_banded(self):
        applicant = self._make_applicant()
        sc = Scorecard.objects.create(applicant=applicant)
        line = ScorecardLine.objects.create(
            scorecard=sc,
            section=ScorecardSection.INCOME_EMPLOYMENT,
            line_key="rent_to_income",
            label="Rent-to-Income Ratio (2.5-3.5x)",
            points=0,
            is_banded=True,
            score=15,
        )
        assert line.is_banded is True
        assert line.points == 0
        assert line.score == 15

    def test_scorecard_line_auto_deny(self):
        applicant = self._make_applicant()
        sc = Scorecard.objects.create(applicant=applicant)
        line = ScorecardLine.objects.create(
            scorecard=sc,
            section=ScorecardSection.APPLICATION,
            line_key="false_misleading_info",
            label="False/misleading info",
            points=0,
            score=0,
            is_auto_deny=True,
        )
        assert line.is_auto_deny is True
        assert line.score == 0

    def test_unique_scorecard_line_key(self):
        applicant = self._make_applicant()
        sc = Scorecard.objects.create(applicant=applicant)
        ScorecardLine.objects.create(
            scorecard=sc,
            section=ScorecardSection.CREDIT,
            line_key="credit_700_plus",
            label="700+ score, no negative items",
        )
        with pytest.raises(IntegrityError):
            ScorecardLine.objects.create(
                scorecard=sc,
                section=ScorecardSection.CREDIT,
                line_key="credit_700_plus",
                label="duplicate",
            )


# ---------------------------------------------------------------------------
# ApplicationNote — nullable unique constraint
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestApplicationNote:
    def test_two_null_note_ids_coexist(self):
        grp = ApplicationGroup.objects.create(rentengine_group_id=_uid())
        n1 = ApplicationNote.objects.create(
            group=grp, body="a", rentengine_note_id=None,
            origin=NoteOrigin.DASHBOARD,
        )
        n2 = ApplicationNote.objects.create(
            group=grp, body="b", rentengine_note_id=None,
            origin=NoteOrigin.DASHBOARD,
        )
        assert n1.pk != n2.pk

    def test_duplicate_non_null_note_id_rejected(self):
        grp = ApplicationGroup.objects.create(rentengine_group_id=_uid())
        nid = _uid()
        ApplicationNote.objects.create(
            group=grp, body="a", rentengine_note_id=nid,
            origin=NoteOrigin.RENTENGINE,
        )
        with pytest.raises(IntegrityError):
            ApplicationNote.objects.create(
                group=grp, body="b", rentengine_note_id=nid,
                origin=NoteOrigin.RENTENGINE,
            )


# ---------------------------------------------------------------------------
# ReferenceCheck & Pet
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestReferenceCheckAndPet:
    def _make_applicant(self):
        grp = ApplicationGroup.objects.create(rentengine_group_id=_uid())
        return Applicant.objects.create(
            rentengine_application_id=_uid(), group=grp,
        )

    def test_create_reference_check(self):
        applicant = self._make_applicant()
        ref = ReferenceCheck.objects.create(
            applicant=applicant,
            kind="landlord",
            rentengine_status="Living with family",
            verdict="green",
        )
        assert ref.pk is not None
        assert ref.rentengine_status == "Living with family"

    def test_create_pet(self):
        applicant = self._make_applicant()
        pet = Pet.objects.create(
            applicant=applicant,
            name="Rex",
            pet_type="Dog",
            breed="Labrador",
            weight=65.0,
            is_esa=True,
            has_esa_documentation=True,
            fido_score=3,
        )
        assert pet.pk is not None
        assert pet.is_esa is True
        assert pet.has_esa_documentation is True
        assert pet.fido_score == 3


# ---------------------------------------------------------------------------
# sanitise_applicant_payload
# ---------------------------------------------------------------------------


class TestSanitiseApplicantPayload:
    def test_strips_pii(self):
        raw = {
            "id": "abc-123",
            "first_name": "Jane",
            "last_name": "Doe",
            "role": "primary",
            "status": "Submitted",
            "progress": "Complete",
            "screening": {"credit_status": "Complete"},
            "ssn": "123-45-6789",
            "dob": "1990-01-15",
            "date_of_birth": "1990-01-15",
            "social_security_number": "123456789",
            "income_details": [{"source": "employment"}],
            "personal_details": {"ssn": "123-45-6789"},
            "address_history": [{"street": "123 Main"}],
        }
        clean = sanitise_applicant_payload(raw)
        assert set(clean.keys()) == {
            "id", "first_name", "last_name", "role",
            "status", "progress", "screening",
        }
        assert "ssn" not in clean
        assert "dob" not in clean
        assert "date_of_birth" not in clean
        assert "social_security_number" not in clean
        assert "income_details" not in clean
        assert "personal_details" not in clean
        assert "address_history" not in clean

    def test_empty_dict(self):
        assert sanitise_applicant_payload({}) == {}

    def test_non_dict(self):
        assert sanitise_applicant_payload("not a dict") == {}
        assert sanitise_applicant_payload(None) == {}
        assert sanitise_applicant_payload(42) == {}


# ---------------------------------------------------------------------------
# compute_score_band
# ---------------------------------------------------------------------------


class TestComputeScoreBand:
    def test_platinum(self):
        assert compute_score_band(101) == "Platinum"
        assert compute_score_band(120) == "Platinum"

    def test_strong(self):
        assert compute_score_band(100) == "Strong"
        assert compute_score_band(91) == "Strong"

    def test_borderline(self):
        assert compute_score_band(90.5) == "Borderline"
        assert compute_score_band(90) == "Borderline"
        assert compute_score_band(81) == "Borderline"

    def test_high_risk(self):
        assert compute_score_band(80) == "High Risk"
        assert compute_score_band(70) == "High Risk"

    def test_reject(self):
        assert compute_score_band(69.9) == "Reject"
        assert compute_score_band(0) == "Reject"

    def test_none(self):
        assert compute_score_band(None) == ""


# ---------------------------------------------------------------------------
# Rubric constant integrity
# ---------------------------------------------------------------------------


class TestScorecardRubric:
    def test_no_duplicate_line_keys(self):
        keys = [entry[1] for entry in SCORECARD_RUBRIC]
        assert len(keys) == len(set(keys)), f"Duplicate line_keys: {[k for k in keys if keys.count(k) > 1]}"

    def test_all_sections_valid(self):
        valid = {c.value for c in ScorecardSection}
        for entry in SCORECARD_RUBRIC:
            assert entry[0] in valid, f"Invalid section: {entry[0]}"

    def test_exactly_two_auto_deny(self):
        auto_deny = [e for e in SCORECARD_RUBRIC if e[4] is True]
        assert len(auto_deny) == 2
        keys = {e[1] for e in auto_deny}
        assert keys == {"pets_undisclosed_falsified", "false_misleading_info"}

    def test_exactly_one_per_occurrence(self):
        per_occ = [e for e in SCORECARD_RUBRIC if e[5] is True]
        assert len(per_occ) == 1
        assert per_occ[0][1] == "other_misdemeanor_under_3yrs"

    def test_exactly_one_banded(self):
        banded = [e for e in SCORECARD_RUBRIC if e[6] is True]
        assert len(banded) == 1
        assert banded[0][1] == "rent_to_income"

    def test_banded_entries_have_zero_points(self):
        banded = [e for e in SCORECARD_RUBRIC if e[6] is True]
        for entry in banded:
            assert entry[3] == 0, (
                f"Banded entry {entry[1]} has points={entry[3]}, expected 0"
            )

    def test_tuple_length(self):
        for entry in SCORECARD_RUBRIC:
            assert len(entry) == 7, f"Entry {entry[1]} has {len(entry)} elements, expected 7"

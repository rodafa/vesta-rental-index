"""
Application hub models — ApplicationGroup, Applicant, Scorecard,
ScorecardLine, ReferenceCheck, Pet, ApplicationNote.

Imported into leasing/models.py by explicit named imports so Django's
migration autodetector sees them in the leasing app.
"""

from decimal import Decimal

from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models


# ── Payload sanitisation ────────────────────────────────────────────────

_APPLICANT_PAYLOAD_ALLOWLIST = frozenset({
    "id",
    "first_name",
    "last_name",
    "role",
    "status",
    "progress",
    "screening",
})


def sanitise_applicant_payload(payload: dict) -> dict:
    """Return a copy of *payload* containing only allowlisted keys.

    The sync service MUST call this before writing to Applicant.raw_data.
    Keys like ssn, dob, date_of_birth, social_security_number, income_details,
    address_history, and personal_details are stripped — they must never be
    stored.
    """
    if not isinstance(payload, dict):
        return {}
    return {k: v for k, v in payload.items() if k in _APPLICANT_PAYLOAD_ALLOWLIST}


# ── Choices ─────────────────────────────────────────────────────────────


class RentEngineGroupStatus(models.TextChoices):
    INCOMPLETE = "Incomplete", "Incomplete"
    PARTIALLY_SUBMITTED = "Partially Submitted", "Partially Submitted"
    SUBMITTED = "Submitted", "Submitted"
    AWAITING_ADDITIONAL_INFO = "Awaiting Additional Info", "Awaiting Additional Info"
    CONDITIONAL_APPROVAL = "Conditional Approval", "Conditional Approval"
    APPROVED = "Approved", "Approved"
    REJECTED = "Rejected", "Rejected"
    PAYMENT_PENDING = "Payment Pending", "Payment Pending"
    PAID_INCOMPLETE = "Paid - Incomplete", "Paid - Incomplete"
    ARCHIVED = "Archived", "Archived"
    REFUNDED = "Refunded", "Refunded"
    MOVED_IN = "Moved In", "Moved In"


class VestaStage(models.TextChoices):
    APPLICATION_PROCESS = "application_process", "Application Process"
    VOUCHER_APPLICATIONS = "voucher_applications", "Voucher Applications"
    PENDING_OWNER_APPROVAL = "pending_owner_approval", "Pending Owner Approval"
    LEASE_TERM_VERIFICATION = "lease_term_verification", "Lease Term Verification"
    SEND_LEASE = "send_lease", "Send Lease"
    LEASE_SIGNED = "lease_signed", "Lease Signed"
    ON_HOLD = "on_hold", "On Hold"
    INCOMPLETE = "incomplete", "Incomplete"
    APPLICATION_DENIED = "application_denied", "Application Denied"
    PROPERTY_NO_LONGER_AVAILABLE = "property_no_longer_available", "Property No Longer Available"
    APPLICANT_WITHDREW = "applicant_withdrew", "Applicant Withdrew"


class WaitingOn(models.TextChoices):
    LANDLORD_REFERENCE = "landlord_reference", "Landlord Reference"
    EMPLOYER_REFERENCE = "employer_reference", "Employer Reference"
    APPLICANT = "applicant", "Applicant"
    OWNER = "owner", "Owner"
    CRIMINAL_REPORT = "criminal_report", "Criminal Report"
    VOUCHER_INSPECTION = "voucher_inspection", "Voucher Inspection"
    HAP_CONTRACT = "hap_contract", "HAP Contract"
    TENANT_ACCEPT = "tenant_accept", "Tenant Accept"
    SIGNATURE = "signature", "Signature"
    VESTA_DECISION = "vesta_decision", "Vesta Decision"


class Decision(models.TextChoices):
    APPROVED = "approved", "Approved"
    CONDITIONAL = "conditional", "Conditional Approval"
    DENIED = "denied", "Denied"


class ScorecardSection(models.TextChoices):
    INCOME_EMPLOYMENT = "income_employment", "Income & Employment"
    PETS_ESA = "pets_esa", "Pets & ESA"
    CREDIT = "credit", "Credit"
    RENTAL_HISTORY = "rental_history", "Rental History"
    LEGAL_HISTORY = "legal_history", "Legal History"
    APPLICATION = "application", "Application"
    COSIGNER = "cosigner", "Cosigner"


class FillSource(models.TextChoices):
    AUTO = "auto", "Auto"
    TYPED = "typed", "Typed"


class ReferenceKind(models.TextChoices):
    LANDLORD = "landlord", "Landlord"
    EMPLOYER = "employer", "Employer"


class ReferenceVerdict(models.TextChoices):
    GREEN = "green", "Green"
    AMBER = "amber", "Amber"
    RED = "red", "Red"
    UNSET = "unset", "Unset"


class NoteOrigin(models.TextChoices):
    DASHBOARD = "dashboard", "Dashboard"
    RENTENGINE = "rentengine", "RentEngine"


# ── Score band thresholds ───────────────────────────────────────────────

SCORE_BANDS = [
    (101, "Platinum"),
    (91, "Strong"),
    (81, "Borderline"),
    (70, "High Risk"),
]
SCORE_BAND_DEFAULT = "Reject"


def compute_score_band(household_score) -> str:
    """Return the score band label for a household_score value.

    Compares with >= against the unrounded value. 90.5 is Borderline.
    Returns 'Reject' for scores below 70, or '' for None.
    """
    if household_score is None:
        return ""
    val = Decimal(str(household_score))
    for threshold, label in SCORE_BANDS:
        if val >= threshold:
            return label
    return SCORE_BAND_DEFAULT


# ── Models ──────────────────────────────────────────────────────────────


class ApplicationGroup(models.Model):
    """One household applying to one unit. Source of truth: RentEngine group."""

    rentengine_group_id = models.CharField(
        max_length=36, unique=True, db_index=True,
        help_text="UUID string from RentEngine rental_application_groups.",
    )
    unit = models.ForeignKey(
        "core.Unit",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="application_groups",
    )

    # RentEngine's status — always overwritten from the API
    rentengine_status = models.CharField(
        max_length=30,
        choices=RentEngineGroupStatus.choices,
        blank=True,
        default="",
        db_index=True,
    )

    # Vesta's own stage — set by dashboard users, never by RentEngine sync
    stage = models.CharField(
        max_length=40,
        choices=VestaStage.choices,
        blank=True,
        default="",
        db_index=True,
    )
    stage_changed_at = models.DateTimeField(
        null=True, blank=True,
        help_text="Set on every stage transition. days_in_stage = now - this.",
    )

    waiting_on = models.CharField(
        max_length=20,
        choices=WaitingOn.choices,
        blank=True,
        default="",
    )

    submitted_at = models.DateTimeField(null=True, blank=True)
    move_in_date = models.DateField(null=True, blank=True)

    # Stored scores — recomputed by a service function when scorecard
    # totals or applicant membership changes.
    household_score = models.DecimalField(
        max_digits=5, decimal_places=1,
        null=True, blank=True,
        help_text=(
            "Average of all applicants' Scorecard.total values. "
            "Recomputed, not hand-edited."
        ),
    )
    score_band = models.CharField(
        max_length=20, blank=True, default="",
        help_text=(
            "Derived from household_score: 101+ Platinum, 91-100 Strong, "
            "81-90 Borderline, 70-80 High Risk, below 70 Reject."
        ),
    )
    lowest_applicant_total = models.IntegerField(
        null=True, blank=True,
        help_text=(
            "Minimum Scorecard.total across all applicants in the group. "
            "Surfaces a weak applicant behind a strong co-applicant."
        ),
    )

    # Auto-deny — any single applicant tripping a trigger denies the
    # whole household regardless of score.
    auto_denied = models.BooleanField(
        default=False,
        help_text="True when any applicant trips an auto-deny trigger.",
    )
    auto_deny_reason = models.CharField(
        max_length=200, blank=True, default="",
        help_text="Human-readable reason, e.g. 'Pets not disclosed or falsified'.",
    )
    auto_deny_line_key = models.CharField(
        max_length=60, blank=True, default="",
        help_text="The scorecard line_key that triggered auto-deny, if from the rubric.",
    )

    # Decision
    decision = models.CharField(
        max_length=20,
        choices=Decision.choices,
        blank=True,
        default="",
    )
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    override_reason = models.TextField(
        blank=True, default="",
        help_text="Required when the decision overrides the scorecard recommendation.",
    )

    # Lease
    lease_signed = models.BooleanField(default=False)
    lease_signed_at = models.DateTimeField(null=True, blank=True)

    raw_data = models.JSONField(
        default=dict, blank=True, encoder=DjangoJSONEncoder,
        help_text=(
            "Group-list entry from listRentalApplicationGroups. "
            "Contains no PII — only group_id, unit_id, status, "
            "submitted_at, move_in_date, applicants[{id, status, "
            "progress, screening{}}]."
        ),
    )
    source_created_at = models.DateTimeField(null=True, blank=True)
    source_updated_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-submitted_at"]
        indexes = [
            models.Index(
                fields=["unit", "rentengine_status"],
                name="ix_appgrp_unit_restatus",
            ),
            models.Index(
                fields=["stage", "stage_changed_at"],
                name="ix_appgrp_stage_changed",
            ),
            models.Index(
                fields=["household_score"],
                name="ix_appgrp_household_score",
            ),
        ]

    def __str__(self):
        return f"AppGroup {self.rentengine_group_id} ({self.rentengine_status})"


class Applicant(models.Model):
    """One person in an ApplicationGroup."""

    rentengine_application_id = models.CharField(
        max_length=36, unique=True, db_index=True,
        help_text="UUID string from RentEngine rental_applications.",
    )
    group = models.ForeignKey(
        ApplicationGroup,
        on_delete=models.CASCADE,
        related_name="applicants",
    )

    first_name = models.CharField(max_length=100, blank=True, default="")
    last_name = models.CharField(max_length=100, blank=True, default="")
    email = models.CharField(max_length=254, blank=True, default="")
    phone = models.CharField(max_length=100, blank=True, default="")
    role = models.CharField(
        max_length=50, blank=True, default="",
        help_text="e.g. primary, co-applicant, occupant, guarantor.",
    )
    status = models.CharField(max_length=50, blank=True, default="")
    progress = models.CharField(max_length=50, blank=True, default="")

    # Credit score — typed by a human, never from the API.
    credit_score = models.IntegerField(
        null=True, blank=True,
        help_text="Typed in by staff. RentEngine returns null / 'Click to reveal'.",
    )
    credit_score_entered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    credit_score_entered_at = models.DateTimeField(null=True, blank=True)

    # Screening statuses from RentEngine
    credit_status = models.CharField(max_length=50, blank=True, default="")
    credit_status_updated_at = models.DateTimeField(null=True, blank=True)
    criminal_status = models.CharField(max_length=50, blank=True, default="")
    criminal_status_updated_at = models.DateTimeField(null=True, blank=True)
    eviction_status = models.CharField(max_length=50, blank=True, default="")
    eviction_status_updated_at = models.DateTimeField(null=True, blank=True)

    raw_data = models.JSONField(
        default=dict, blank=True, encoder=DjangoJSONEncoder,
        help_text=(
            "Applicant entry from the group-list response (id, status, "
            "progress, screening{}). NEVER the full getRentalApplication "
            "response — that contains SSN and DOB which must not be stored. "
            "Use sanitise_applicant_payload() before writing."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["group", "pk"]
        indexes = [
            models.Index(
                fields=["group", "credit_score"],
                name="ix_applicant_grp_credit",
            ),
        ]

    def __str__(self):
        name = f"{self.first_name} {self.last_name}".strip() or self.rentengine_application_id
        return f"Applicant {name}"


class Scorecard(models.Model):
    """Scoring summary for one Applicant. One per applicant."""

    applicant = models.OneToOneField(
        Applicant,
        on_delete=models.CASCADE,
        related_name="scorecard",
    )
    total = models.IntegerField(
        default=0,
        help_text="Sum of all ScorecardLine.score values. Recomputed on line changes.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Scorecard for {self.applicant} (total={self.total})"


class ScorecardLine(models.Model):
    """One rubric line on a Scorecard. Provenance is permanent."""

    scorecard = models.ForeignKey(
        Scorecard,
        on_delete=models.CASCADE,
        related_name="lines",
    )
    section = models.CharField(
        max_length=30,
        choices=ScorecardSection.choices,
        db_index=True,
    )
    line_key = models.CharField(
        max_length=60,
        help_text="Stable machine key from SCORECARD_RUBRIC.",
    )
    label = models.CharField(max_length=200)
    base_value = models.CharField(
        max_length=100, blank=True, default="",
        help_text="Rubric display text, e.g. '700+ score, no negative items'.",
    )
    points = models.IntegerField(
        default=0,
        help_text=(
            "Fixed rubric points for this line. 0 for AUTO-DENY and "
            "banded lines. For per-occurrence lines, this is the per-unit value."
        ),
    )
    occurrences = models.IntegerField(
        default=1,
        help_text=(
            "Number of occurrences. 1 for most lines. >1 only for "
            "per-occurrence lines like other_misdemeanor_under_3yrs."
        ),
    )
    score = models.IntegerField(
        default=0,
        help_text=(
            "Awarded points. For normal lines: points x occurrences. "
            "For banded lines: looked up from RENT_TO_INCOME_BANDS. "
            "0 when line does not apply or is AUTO-DENY."
        ),
    )
    is_auto_deny = models.BooleanField(
        default=False,
        help_text="True for AUTO-DENY lines (score is always 0; triggers group denial).",
    )
    is_banded = models.BooleanField(
        default=False,
        help_text=(
            "True for banded lines (e.g. rent_to_income). "
            "Score is looked up from RENT_TO_INCOME_BANDS, not points x occurrences."
        ),
    )
    fill_source = models.CharField(
        max_length=10,
        choices=FillSource.choices,
        default=FillSource.TYPED,
    )
    source_ref = models.CharField(
        max_length=200, blank=True, default="",
        help_text=(
            "Which RentEngine field produced an auto value, "
            "e.g. 'summary.rows[verified_income].household.multiple'."
        ),
    )
    is_overridden = models.BooleanField(default=False)
    overridden_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    overridden_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["scorecard", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["scorecard", "line_key"],
                name="uniq_scorecard_line_key",
            ),
        ]

    def __str__(self):
        return f"{self.line_key}={self.score} ({self.fill_source})"


class ReferenceCheck(models.Model):
    """Landlord or employer reference for one Applicant."""

    applicant = models.ForeignKey(
        Applicant,
        on_delete=models.CASCADE,
        related_name="reference_checks",
    )
    kind = models.CharField(max_length=10, choices=ReferenceKind.choices)

    rentengine_status = models.CharField(
        max_length=30, blank=True, default="",
        help_text=(
            "From RentEngine summary: 'Complete', 'Incomplete', "
            "'Living with family', or blank."
        ),
    )
    verdict = models.CharField(
        max_length=10,
        choices=ReferenceVerdict.choices,
        default=ReferenceVerdict.UNSET,
        help_text="Vesta's judgment — separate from RentEngine status.",
    )
    checked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    checked_at = models.DateTimeField(null=True, blank=True)
    note = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["applicant", "kind"]

    def __str__(self):
        return f"{self.kind} ref for {self.applicant} ({self.verdict})"


class Pet(models.Model):
    """Pet belonging to an Applicant."""

    applicant = models.ForeignKey(
        Applicant,
        on_delete=models.CASCADE,
        related_name="pets",
    )
    name = models.CharField(max_length=100, blank=True, default="")
    pet_type = models.CharField(
        max_length=50, blank=True, default="",
        help_text="e.g. Dog, Cat.",
    )
    breed = models.CharField(max_length=100, blank=True, default="")
    weight = models.DecimalField(
        max_digits=6, decimal_places=1, null=True, blank=True,
        help_text="Weight in pounds.",
    )
    is_esa = models.BooleanField(
        default=False,
        help_text="From getRentalApplication -> pets[].isESA.",
    )
    has_esa_documentation = models.BooleanField(
        default=False,
        help_text="From getRentalApplication -> pets[].hasEsaDocumentation.",
    )
    fido_score = models.IntegerField(
        null=True, blank=True,
        help_text="Typed in by staff. PetScreening is a separate system.",
    )

    class Meta:
        ordering = ["applicant", "pk"]

    def __str__(self):
        label = self.name or self.pet_type or f"Pet #{self.pk}"
        return f"{label} ({self.applicant})"


class ApplicationNote(models.Model):
    """
    Two-way note on an ApplicationGroup.
    Dashboard-authored notes sync TO RentEngine.
    RentEngine-originated notes sync FROM RentEngine.
    Dashboard wins on conflict (same rentengine_note_id, different body).
    """

    group = models.ForeignKey(
        ApplicationGroup,
        on_delete=models.CASCADE,
        related_name="notes",
    )
    body = models.TextField()
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="Null for notes that originated in RentEngine.",
    )
    rentengine_note_id = models.CharField(
        max_length=36, null=True, blank=True,
        help_text="RentEngine note ID. Null for dashboard notes not yet synced.",
    )
    origin = models.CharField(
        max_length=15,
        choices=NoteOrigin.choices,
        default=NoteOrigin.DASHBOARD,
    )
    synced_at = models.DateTimeField(
        null=True, blank=True,
        help_text="Last successful sync with RentEngine.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(
        null=True, blank=True,
        help_text="Soft-delete. Null means active.",
    )

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["rentengine_note_id"],
                condition=models.Q(rentengine_note_id__isnull=False),
                name="uniq_re_note_id_when_set",
            ),
        ]
        indexes = [
            models.Index(
                fields=["group", "deleted_at"],
                name="ix_appnote_group_active",
            ),
        ]

    def __str__(self):
        origin_label = "RE" if self.origin == NoteOrigin.RENTENGINE else "dash"
        return f"Note on {self.group_id} ({origin_label})"

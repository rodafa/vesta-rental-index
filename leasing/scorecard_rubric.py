"""
Scorecard rubric — single source of truth.

Transcribed verbatim from the live December 2026 workbook.
Do not add, drop, rename or adjust point values.

Each entry:
    (section, line_key, label, points, is_auto_deny, is_per_occurrence, is_banded)

Section maxima (corrected): income_employment 30, pets_esa 10, credit 30,
rental_history 20, legal_history 10, application 17. Total 117.

rent_to_income is banded off VERIFIED income (points=0, is_banded=True):
    3.5x+ = 20, 3.0x to <3.5x = 15, 2.5x to <3.0x = 10, <2.5x = 0 (flagged).
    Lower bound inclusive.  RENT_TO_INCOME_BANDS is the only source of its value.

other_misdemeanor_under_3yrs is -5 PER OCCURRENCE (is_per_occurrence=True).
All other lines are awarded once.

AUTO-DENY lines (is_auto_deny=True) award 0 points and set the auto_denied
flag on the group.

The five auto-deny triggers (not all from the rubric):
1. false_misleading_info (rubric line)
2. pets_undisclosed_falsified (rubric line)
3. Eviction < 3 years (service-level rule, not a rubric AUTO-DENY line)
4. Violent felony (service-level rule, not a rubric line)
5. No co-signer when required (service-level rule, not a rubric line)
Triggers 3-5 are enforced by the scoring service, not by rubric metadata.
"""

SCORECARD_RUBRIC: list[tuple[str, str, str, int, bool, bool, bool]] = [
    # (section, line_key, label, points, is_auto_deny, is_per_occurrence, is_banded)

    # -- Income & Employment (max 30) ------------------------------------------
    ("income_employment", "rent_to_income",          "Rent-to-Income Ratio (2.5-3.5x)",                  0, False, False, True),
    ("income_employment", "employment_verified_6mo",  "Verified employment (6+ months)",                  5, False, False, False),
    ("income_employment", "three_month_savings",      "Three month savings in bank",                      5, False, False, False),
    ("income_employment", "section_8_vouchers",       "Section 8 / or Vouchers",                          0, False, False, False),

    # -- Pets & ESA (max 10) ----------------------------------------------------
    ("pets_esa", "no_pets_or_documented_esa",  "No pets or verified ESA with approved documentation", 10, False, False, False),
    ("pets_esa", "pets_low_risk_green",        "Pet(s) screened low risk score (green)",               8, False, False, False),
    ("pets_esa", "pets_medium_risk_yellow",    "Pet(s) screened with medium risk (yellow)",            5, False, False, False),
    ("pets_esa", "pets_high_risk_red",         "Pet(s) screened with high risk (red)",                -5, False, False, False),
    ("pets_esa", "pets_undisclosed_falsified", "Pet(s) not disclosed or falsified",                    0, True,  False, False),

    # -- Credit (max 30) --------------------------------------------------------
    ("credit", "credit_700_plus",               "700+ score, no negative items",                      20, False, False, False),
    ("credit", "credit_640_699",                "640-699 with minor negatives",                       15, False, False, False),
    ("credit", "credit_580_639",                "580-639 with no recent defaults",                    10, False, False, False),
    ("credit", "no_bankruptcy_foreclosure",     "No Bankruptcy/Foreclosure",                           5, False, False, False),
    ("credit", "bankruptcy_over_3yrs",          "Bankruptcy/Foreclosure >3 yrs",                       5, False, False, False),
    ("credit", "bankruptcy_under_3yrs",         "Bankruptcy/Foreclosure <3 yrs",                      -5, False, False, False),
    ("credit", "active_chargeoffs_collections", "Active charge-offs/collections",                    -10, False, False, False),
    ("credit", "dti_under_36",                  "DTI under 36%",                                       5, False, False, False),
    ("credit", "dti_36_to_50",                  "DTI 36-50%",                                          0, False, False, False),
    ("credit", "dti_over_50",                   "DTI over 50%",                                       -5, False, False, False),

    # -- Rental History (max 20) ------------------------------------------------
    ("rental_history", "positive_landlord_ref",  "Positive landlord ref & on-time rent",               10, False, False, False),
    ("rental_history", "would_rent_again",       "Would rent to applicant again",                       5, False, False, False),
    ("rental_history", "no_complaints_damage",   "No complaints/damage",                                5, False, False, False),
    ("rental_history", "eviction_over_3yrs",     "Eviction >3 yrs",                                   -5, False, False, False),
    ("rental_history", "eviction_under_3yrs",    "Eviction <3 yrs",                                  -15, False, False, False),
    ("rental_history", "owes_landlord_money",    "Owes landlord money",                               -25, False, False, False),

    # -- Legal History (max 10) -------------------------------------------------
    ("legal_history", "no_felonies_5yrs",              "No felonies in last 5 years",                  10, False, False, False),
    ("legal_history", "white_collar_felony_over_5yrs", "White-collar/non-violent felony >5 yrs",        5, False, False, False),
    ("legal_history", "drug_misdemeanor_under_3yrs",   "Drug misdemeanor <3 yrs",                     -10, False, False, False),
    ("legal_history", "other_misdemeanor_under_3yrs",  "Other misdemeanors <3 yrs",                    -5, False, True,  False),
    ("legal_history", "settled_small_claims",          "Settled small claims <3 yrs",                   -5, False, False, False),
    ("legal_history", "open_unpaid_small_claims",      "Open/unpaid small claims",                     -10, False, False, False),
    ("legal_history", "settled_landlord_tenant",       "Settled landlord-tenant court",                 -5, False, False, False),
    ("legal_history", "unpaid_landlord_judgment",      "Unpaid landlord-tenant judgment",              -25, False, False, False),

    # -- Application (max 17) ---------------------------------------------------
    ("application", "completed_application",   "Completed application",                                5, False, False, False),
    ("application", "verified_documents",      "Verified documents",                                   5, False, False, False),
    ("application", "good_communication",      "Good communication",                                   5, False, False, False),
    ("application", "on_time_to_appointment",  "On-time to appointment",                               2, False, False, False),
    ("application", "false_misleading_info",   "False/misleading info",                                0, True,  False, False),

    # -- Cosigner ---------------------------------------------------------------
    ("cosigner", "cosigner_strong",   "Strong co-signer",                                            15, False, False, False),
    ("cosigner", "cosigner_moderate", "Moderate co-signer",                                          10, False, False, False),
    ("cosigner", "cosigner_weak",     "Weak co-signer",                                               5, False, False, False),
]

# Banding table for rent_to_income. Lower bound is inclusive.
# Checked top-down: first match wins.
RENT_TO_INCOME_BANDS: list[tuple[float, int]] = [
    (3.5, 20),
    (3.0, 15),
    (2.5, 10),
]
RENT_TO_INCOME_BELOW_MINIMUM = 0  # score when ratio < 2.5; also flagged

"""
Pure date-resolution helpers for work order facts.

No Django imports, no DB access. Operates on plain dicts from the
maintenance selectors enriched with Mason status-change dates.
"""


def completed_event_date(fact):
    """Return the best completion date for a work order fact dict.

    Priority chain:
    1. sc_work_done_date  (Mason status_changed → work_done)
    2. visit_logdate      (on-site visit completion)
    3. local_date_closed  (Rentvine date_closed)
    4. completed_date     (selector-computed effective date)

    Returns "YYYY-MM-DD" string or None.
    """
    return (
        fact.get("sc_work_done_date")
        or fact.get("visit_logdate")
        or fact.get("local_date_closed")
        or fact.get("completed_date")
    )


def cancelled_event_date(fact):
    """Return the best cancellation date for a work order fact dict.

    Priority chain:
    1. sc_cancelled_date  (Mason status_changed → cancelled)
    2. local_date_closed  (Rentvine date_closed)
    3. cancelled_date     (selector-computed effective date)

    Returns "YYYY-MM-DD" string or None.
    """
    return (
        fact.get("sc_cancelled_date")
        or fact.get("local_date_closed")
        or fact.get("cancelled_date")
    )

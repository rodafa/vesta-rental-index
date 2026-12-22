"""
Shared test infrastructure: Mason sweep mock.
"""
from unittest.mock import patch

import pytest


# ---------------------------------------------------------------------------
# Mason sweep mock — blocks all live Mason API calls
# ---------------------------------------------------------------------------

MASON_SWEEP_EMPTY = {
    "work_orders": [],
    "visits_index": {},
    "activity_index": {},
    "estimates_index": {},
    "scheduling_index": {},
    "rentvine_lookup": {},
    "join_failures": [],
}


@pytest.fixture(autouse=True)
def _mock_mason_sweep(request):
    """
    Autouse fixture: patches fetch_mason_work_order_sweep at its
    definition site so every deferred import in comms/services.py
    picks up the mock.

    Default: returns an empty-but-valid sweep dict (mason available).
    Mark a test with @pytest.mark.mason_unavailable to make the sweep
    raise, simulating Mason API failure.
    """
    target = "integrations.mason.services.fetch_mason_work_order_sweep"

    if "mason_unavailable" in request.keywords:
        with patch(target, side_effect=ConnectionError("Mason unavailable (test mock)")):
            yield
    else:
        with patch(target, return_value=dict(MASON_SWEEP_EMPTY)):
            yield

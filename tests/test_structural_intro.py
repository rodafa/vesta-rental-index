"""Tests for _build_structural_intro rewrite."""
from django.test import TestCase

from comms.services import _build_structural_intro


class BuildStructuralIntroTests(TestCase):
    """Cover the weekly maintenance email intro sentence construction."""

    # (a) 1 open, 2 scheduled, 3 completed
    def test_all_three_buckets(self):
        result = _build_structural_intro(open_n=1, sched_n=2, comp_n=3, canc_n=0)
        self.assertEqual(
            result,
            "Here's what happened at your properties last week. "
            "Three jobs were completed, two are scheduled, and one is still open.",
        )

    # (b) 0 open, 0 scheduled, 2 completed
    def test_completed_only(self):
        result = _build_structural_intro(open_n=0, sched_n=0, comp_n=2, canc_n=0)
        self.assertEqual(
            result,
            "Here's what happened at your properties last week. "
            "Two jobs were completed.",
        )

    # (c) 1 open, 0 scheduled, 0 completed — first part, keeps "job"
    def test_open_only(self):
        result = _build_structural_intro(open_n=1, sched_n=0, comp_n=0, canc_n=0)
        self.assertEqual(
            result,
            "Here's what happened at your properties last week. "
            "One job is still open.",
        )

    # (d) 12 open, 1 scheduled, 0 completed — digits for >10, "job" on first part only
    def test_digits_above_ten(self):
        result = _build_structural_intro(open_n=12, sched_n=1, comp_n=0, canc_n=0)
        self.assertEqual(
            result,
            "Here's what happened at your properties last week. "
            "One job is scheduled, and 12 are still open.",
        )

    # Singular completed
    def test_singular_completed(self):
        result = _build_structural_intro(open_n=0, sched_n=0, comp_n=1, canc_n=0)
        self.assertEqual(
            result,
            "Here's what happened at your properties last week. "
            "One job was completed.",
        )

    # Singular scheduled as first part — keeps "job"
    def test_singular_scheduled(self):
        result = _build_structural_intro(open_n=0, sched_n=1, comp_n=0, canc_n=0)
        self.assertEqual(
            result,
            "Here's what happened at your properties last week. "
            "One job is scheduled.",
        )

    # Plural scheduled as first part — keeps "jobs"
    def test_plural_scheduled_first(self):
        result = _build_structural_intro(open_n=0, sched_n=3, comp_n=0, canc_n=0)
        self.assertEqual(
            result,
            "Here's what happened at your properties last week. "
            "Three jobs are scheduled.",
        )

    # Plural open as first part — keeps "jobs"
    def test_plural_open_first(self):
        result = _build_structural_intro(open_n=5, sched_n=0, comp_n=0, canc_n=0)
        self.assertEqual(
            result,
            "Here's what happened at your properties last week. "
            "Five jobs are still open.",
        )

    # Cancelled-only → no-activity sentence
    def test_cancelled_only_no_activity(self):
        result = _build_structural_intro(open_n=0, sched_n=0, comp_n=0, canc_n=5)
        self.assertEqual(
            result,
            "No maintenance activity at your properties last week.",
        )

    # Cancelled mixed with other buckets → cancelled ignored
    def test_cancelled_ignored_when_mixed(self):
        result = _build_structural_intro(open_n=0, sched_n=0, comp_n=3, canc_n=2)
        self.assertEqual(
            result,
            "Here's what happened at your properties last week. "
            "Three jobs were completed.",
        )

    # Two buckets (completed + open) — "job" on first only
    def test_two_buckets_completed_and_open(self):
        result = _build_structural_intro(open_n=2, sched_n=0, comp_n=4, canc_n=0)
        self.assertEqual(
            result,
            "Here's what happened at your properties last week. "
            "Four jobs were completed, and two are still open.",
        )

    # All zeros (dead-letter guard) → no-activity sentence
    def test_all_zeros_no_activity(self):
        result = _build_structural_intro(open_n=0, sched_n=0, comp_n=0, canc_n=0)
        self.assertEqual(
            result,
            "No maintenance activity at your properties last week.",
        )

"""URL patterns for the leasing-notes API.

The -api suffix on detail/approve avoids a reverse() collision with the
old server-rendered routes in leasing/dashboard_urls.py, which the old
templates still reverse. Those names are not reversed anywhere, so the
suffix is cosmetic only.
"""

from django.urls import path

from leasing import api

urlpatterns = [
    path("generate", api.generate_leasing_notes_api, name="leasing-notes-generate"),
    path("progress", api.leasing_generation_progress, name="leasing-notes-progress"),
    path("approve-all", api.approve_all_leasing_notes, name="leasing-notes-approve-all"),
    path("unapprove-all", api.unapprove_all_leasing_notes, name="leasing-notes-unapprove-all"),
    path("delete-all", api.delete_all_leasing_notes, name="leasing-notes-delete-all"),
    path("<int:note_id>", api.leasing_note_detail, name="leasing-notes-detail-api"),
    path("<int:note_id>/approve", api.approve_leasing_note, name="leasing-notes-approve-api"),
    path("<int:note_id>/unapprove", api.unapprove_leasing_note, name="leasing-notes-unapprove"),
    path("<int:note_id>/prior-weeks", api.prior_weeks, name="leasing-notes-prior-weeks"),
    path("<int:note_id>/unit-notes", api.unit_notes, name="leasing-notes-unit-notes"),
]

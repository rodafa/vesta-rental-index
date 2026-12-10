"""URL patterns for per-UnitNote mutation endpoints."""

from django.urls import path

from leasing import api

urlpatterns = [
    path("<int:note_id>/pin", api.unit_note_pin_api, name="leasing-unit-note-pin"),
    path("<int:note_id>/toggle-include", api.unit_note_toggle_include_api, name="leasing-unit-note-toggle-include"),
    path("<int:note_id>/archive", api.unit_note_archive_api, name="leasing-unit-note-archive"),
]

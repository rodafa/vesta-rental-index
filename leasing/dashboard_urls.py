from django.urls import path

from leasing import dashboard_views

urlpatterns = [
    path(
        "",
        dashboard_views.leasing_notes_list,
        name="leasing-notes-list",
    ),
    path(
        "<int:note_id>/",
        dashboard_views.leasing_note_detail_or_edit,
        name="leasing-notes-detail",
    ),
    path(
        "<int:note_id>/approve/",
        dashboard_views.leasing_note_approve,
        name="leasing-notes-approve",
    ),
    path(
        "assemble/",
        dashboard_views.leasing_notes_assemble,
        name="leasing-notes-assemble",
    ),
    path(
        "drafts/",
        dashboard_views.leasing_drafts_list,
        name="leasing-drafts-list",
    ),
    path(
        "drafts/<int:draft_id>/test-send/",
        dashboard_views.leasing_draft_test_send,
        name="leasing-draft-test-send",
    ),
    path(
        "drafts/send/",
        dashboard_views.leasing_drafts_send,
        name="leasing-drafts-send",
    ),
    # Unit notes
    path(
        "unit-notes/add/",
        dashboard_views.unit_note_add,
        name="unit-note-add",
    ),
    path(
        "unit-notes/<int:note_id>/pin/",
        dashboard_views.unit_note_pin,
        name="unit-note-pin",
    ),
    path(
        "unit-notes/<int:note_id>/toggle-include/",
        dashboard_views.unit_note_toggle_include,
        name="unit-note-toggle-include",
    ),
    path(
        "unit-notes/<int:note_id>/archive/",
        dashboard_views.unit_note_archive,
        name="unit-note-archive",
    ),
]

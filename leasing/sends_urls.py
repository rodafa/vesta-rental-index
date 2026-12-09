"""URL patterns for the leasing-grain send API."""

from django.urls import path

from leasing import api

urlpatterns = [
    path("recipients", api.list_leasing_recipients, name="leasing-sends-recipients"),
    path("recipients/<path:email>/preview", api.preview_leasing_recipient, name="leasing-sends-preview"),
    path("recipients/<path:email>/send", api.send_leasing_recipient, name="leasing-sends-send"),
    path("recipients/<path:email>/test-send", api.test_send_leasing_recipient, name="leasing-sends-test-send"),
    path("send-all", api.send_all_leasing_ready, name="leasing-sends-send-all"),
]

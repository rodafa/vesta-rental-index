"""
Tests for the required_keys gate in _call_anthropic().
"""

from unittest.mock import patch, MagicMock

import pytest

from comms.services import _call_anthropic


def _fake_response(text, stop_reason="end_turn"):
    resp = MagicMock()
    resp.stop_reason = stop_reason
    block = MagicMock()
    block.text = text
    resp.content = [block]
    return resp


class TestCallAnthropicRequiredKeysGate:
    """Gate in _call_anthropic rejects responses missing required keys."""

    @patch("comms.services.anthropic.Anthropic")
    def test_default_required_keys_rejects_missing_intro(self, mock_cls):
        mock_cls.return_value.messages.create.return_value = _fake_response(
            '{"wo_summaries": {"101": "text"}}'
        )
        result, reason = _call_anthropic("guide", "prompt")
        assert result is None
        assert reason == "missing_keys"

    @patch("comms.services.anthropic.Anthropic")
    def test_custom_required_keys_accepts_without_intro(self, mock_cls):
        mock_cls.return_value.messages.create.return_value = _fake_response(
            '{"wo_summaries": {"101": "text"}, "wo_titles": {"101": "Fix"}}'
        )
        result, reason = _call_anthropic(
            "guide", "prompt", required_keys=("wo_summaries",),
        )
        assert result is not None
        assert reason is None
        assert result["wo_summaries"] == {"101": "text"}

    @patch("comms.services.anthropic.Anthropic")
    def test_custom_required_keys_rejects_missing_key(self, mock_cls):
        mock_cls.return_value.messages.create.return_value = _fake_response(
            '{"wo_titles": {"101": "Fix"}}'
        )
        result, reason = _call_anthropic(
            "guide", "prompt", required_keys=("wo_summaries",),
        )
        assert result is None
        assert reason == "missing_keys"

    @patch("comms.services.anthropic.Anthropic")
    def test_missing_key_names_in_log(self, mock_cls):
        mock_cls.return_value.messages.create.return_value = _fake_response(
            '{"wo_titles": {"101": "Fix"}}'
        )
        with patch("comms.services.logger") as mock_logger:
            _call_anthropic(
                "guide", "prompt", required_keys=("wo_summaries",),
            )
            mock_logger.warning.assert_called_once()
            call_kwargs = mock_logger.warning.call_args
            extra = call_kwargs[1]["extra"] if "extra" in call_kwargs[1] else call_kwargs.kwargs["extra"]
            assert extra["reason"] == "missing_keys"
            assert "wo_summaries" in extra["missing_keys"]
            assert "wo_titles" in extra["present_keys"]

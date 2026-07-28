"""Tests for TelegramPlatform._merge_caption caption deduplication logic."""

import pytest

from gateway.platforms.telegram import TelegramAdapter

merge = TelegramAdapter._merge_caption


class TestMergeCaptionBasic:
    def test_no_existing_text(self):
        assert merge(None, "Hello") == "Hello"

    def test_empty_existing_text(self):
        assert merge("", "Hello") == "Hello"

class TestMergeCaptionSubstringBug:
    """These are the exact scenarios that the old substring check got wrong."""

    def test_shorter_caption_not_dropped_when_substring(self):
        # Bug: "Meeting" in "Meeting agenda" → True → caption was silently lost
        result = merge("Meeting agenda", "Meeting")
        assert result == "Meeting agenda\n\nMeeting"

class TestMergeCaptionMultipleItems:
    def test_three_unique_captions_all_present(self):
        text = merge(None, "A")
        text = merge(text, "B")
        text = merge(text, "C")
        assert text == "A\n\nB\n\nC"

    def test_duplicate_in_middle_dropped(self):
        text = merge(None, "A")
        text = merge(text, "B")
        text = merge(text, "A")  # duplicate
        assert text == "A\n\nB"

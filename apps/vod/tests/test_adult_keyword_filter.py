"""Unit tests for opt-in adult keyword auto-flagging helpers."""

import os
import unittest
from unittest.mock import patch

from apps.m3u.utils import (
    auto_flag_adult_keywords_enabled,
    is_adult_keyword_match,
)


class AdultKeywordFilterTests(unittest.TestCase):
    def test_matches_explicit_adult_keywords(self):
        positives = [
            "After Porn Ends 2 - 2017",
            "From Straight A's to XXX - 2017",
            "OnlyFans: Selling Sexy - 2021",
            "Dirty Erotica Collection",
            "Playboy TV Special",
            "Brazzers Exclusive",
            "Hentai Anthology",
            "NSFW Late Night",
        ]
        for title in positives:
            with self.subTest(title=title):
                self.assertTrue(is_adult_keyword_match(title))

    def test_excludes_mainstream_and_safe_titles(self):
        negatives = [
            "xXx - 2002",
            "xXx: Return of Xander Cage - 2017",
            "Zack and Miri Make a Porno - 2008",
            "The Penthouse - 2021",
            "Pop Adult",
            "Adult Swim",
            "Toy Story",
            "",
            None,
        ]
        for title in negatives:
            with self.subTest(title=title):
                self.assertFalse(is_adult_keyword_match(title))

    def test_auto_flag_env_toggle_defaults_off(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(auto_flag_adult_keywords_enabled())
        for val in ("0", "false", "no", "off", ""):
            with patch.dict(os.environ, {"DISPATCHARR_AUTO_FLAG_ADULT_KEYWORDS": val}):
                self.assertFalse(auto_flag_adult_keywords_enabled())
        for val in ("1", "true", "TRUE", "yes", "on", " ON "):
            with patch.dict(os.environ, {"DISPATCHARR_AUTO_FLAG_ADULT_KEYWORDS": val}):
                self.assertTrue(auto_flag_adult_keywords_enabled())


if __name__ == "__main__":
    unittest.main()

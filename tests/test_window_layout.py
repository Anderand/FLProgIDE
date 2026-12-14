"""Tests for pure window layout validation helpers."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "editor"))
import window_layout


class ParseGeometryTests(unittest.TestCase):
    def test_parse_geometry_with_signed_offsets(self):
        self.assertEqual(
            window_layout.parse_geometry("1200x800-10+20"),
            (1200, 800, True, 10, False, 20),
        )
        self.assertEqual(
            window_layout.parse_geometry("1200x800-0-0"),
            (1200, 800, True, 0, True, 0),
        )

    def test_parse_rejects_malformed_or_nonpositive_sizes(self):
        for value in (
            None, 1200, "", "1200x800", "1200X800+0+0",
            "0x800+0+0", "1200x0+0+0", "1200x800+0", "1200x800+0+0tail",
        ):
            with self.subTest(value=value):
                self.assertIsNone(window_layout.parse_geometry(value))


class ValidateGeometryTests(unittest.TestCase):
    def test_accepts_normalizes_geometry_inside_screen(self):
        self.assertEqual(
            window_layout.validate_window_geometry(
                "01200x0800+0+0", 1600, 1000
            ),
            "1200x800+0+0",
        )

    def test_negative_offsets_use_right_and_bottom_edges(self):
        self.assertEqual(
            window_layout.validate_window_geometry(
                "1200x800-10-20", 1600, 1000
            ),
            "1200x800-10-20",
        )
        self.assertIsNone(
            window_layout.validate_window_geometry(
                "1200x800-500-20", 1600, 1000
            )
        )

    def test_rejects_offscreen_and_too_small_windows(self):
        for value in ("1200x800+500+0", "1200x800+0+250", "1000x800+0+0",
                      "1200x600+0+0"):
            with self.subTest(value=value):
                self.assertIsNone(
                    window_layout.validate_window_geometry(value, 1600, 1000)
                )

    def test_screen_must_fit_minimum_window_size(self):
        self.assertIsNone(
            window_layout.validate_window_geometry("1200x800+0+0", 1199, 1000)
        )
        self.assertIsNone(
            window_layout.validate_window_geometry("1200x800+0+0", 1600, 799)
        )

    def test_rejects_bool_screen_dimensions(self):
        self.assertIsNone(
            window_layout.validate_window_geometry("1200x800+0+0", True, 1000)
        )


class ValidateLayoutTests(unittest.TestCase):
    def test_filters_clamps_and_does_not_mutate(self):
        source = {
            "geometry": "1200x800-10-20",
            "sidebar_width": 900,
            "sidebar_visible": True,
            "output_height": 40,
            "output_visible": False,
            "unknown": "discard",
        }
        result = window_layout.validate_window_layout(source, 1600, 1000)
        self.assertEqual(result, {
            "geometry": "1200x800-10-20",
            "sidebar_width": 700,
            "sidebar_visible": True,
            "output_height": 120,
            "output_visible": False,
        })
        self.assertEqual(source["sidebar_width"], 900)

    def test_applies_screen_aware_ranges(self):
        result = window_layout.validate_window_layout(
            {"sidebar_width": 400, "output_height": 1000}, 900, 500
        )
        self.assertEqual(result, {"sidebar_width": 250, "output_height": 250})

    def test_clamps_integer_values_at_both_ends(self):
        result = window_layout.validate_window_layout(
            {
                "sidebar_width": -20,
                "output_height": -1,
                "window_width": -50,
                "window_height": 2000,
            },
            1600,
            1000,
        )
        self.assertEqual(result, {
            "sidebar_width": 170,
            "output_height": 120,
            "window_width": 1050,
            "window_height": 900,
        })

    def test_window_size_respects_screen_limits_and_minimums(self):
        result = window_layout.validate_window_layout(
            {"window_width": 3000, "window_height": 900}, 1200, 800
        )
        self.assertEqual(result, {"window_width": 1120, "window_height": 700})

        too_small = window_layout.validate_window_layout(
            {"window_width": 1100, "window_height": 700}, 1129, 779
        )
        self.assertEqual(too_small, {})

    def test_window_size_rejects_bool_and_non_integer_types(self):
        result = window_layout.validate_window_layout(
            {"window_width": True, "window_height": 680.0}, 1600, 1000
        )
        self.assertEqual(result, {})

    def test_omits_sidebar_when_screen_cannot_support_minimum(self):
        self.assertEqual(
            window_layout.validate_window_layout({"sidebar_width": 400}, 800, 700),
            {},
        )

    def test_omits_hostile_types_and_bool_as_integer(self):
        result = window_layout.validate_window_layout({
            "geometry": ["1200x800+0+0"],
            "sidebar_width": True,
            "output_height": False,
            "output_visible": 1,
            "sidebar_visible": 0,
            "other": 123,
        }, 1600, 1000)
        self.assertEqual(result, {})

    def test_invalid_layout_and_screen_values_are_safe(self):
        for mapping in (None, [], "geometry"):
            with self.subTest(mapping=mapping):
                self.assertEqual(
                    window_layout.validate_window_layout(mapping, 1600, 1000), {}
                )
        self.assertEqual(
            window_layout.validate_window_layout({"sidebar_width": 400}, True, 1000),
            {},
        )


if __name__ == "__main__":
    unittest.main()

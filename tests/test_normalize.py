"""Normalization regressions for nullable optional scraper fields; no network calls."""

import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pipeline import normalize, refresh


OPTIONAL_TEXT_FIELDS = (
    "property_type", "unit_type", "area", "photo_url", "availability_summary",
    "tagline", "subtitle", "description", "amenities", "lease_dates",
    "utility_fees", "brochure_url",
)


def listing(**overrides):
    return {
        "company": "Green Street Realty", "address": "123 Main St, Champaign",
        "url": "https://example.com/listing", "availability": "Available now",
        "unit_type": "2 Bedroom", "beds": "2", "baths": "1",
        **overrides,
    }


class NormalizeTests(unittest.TestCase):
    def test_null_optional_text_matches_missing_fields(self):
        for field in OPTIONAL_TEXT_FIELDS:
            with self.subTest(field=field):
                missing = listing()
                missing.pop(field, None)
                self.assertEqual(normalize.normalize({**missing, field: None}),
                                 normalize.normalize(missing))

    def test_optional_text_is_trimmed(self):
        for field in OPTIONAL_TEXT_FIELDS:
            with self.subTest(field=field):
                output_field = "tagline" if field == "subtitle" else field
                result = normalize.normalize(listing(**{field: "  Example  "}))
                self.assertEqual(result[output_field], "Example")

    def test_null_property_type_preserves_unit_type_inference(self):
        for unit_type, expected in (("2 Bedroom", ""), ("5 Bedroom", "House"),
                                    ("3 Bedroom House", "House"),
                                    ("2 Bedroom Townhouse", "Townhouse")):
            with self.subTest(unit_type=unit_type):
                result = normalize.normalize(listing(unit_type=unit_type, property_type=None))
                self.assertEqual(result["property_type"], expected)

    def test_null_tagline_falls_back_to_subtitle(self):
        result = normalize.normalize(listing(tagline=None, subtitle="  Subtitle  "))
        self.assertEqual(result["tagline"], "Subtitle")

    def test_optional_non_string_values_are_rejected(self):
        for field in OPTIONAL_TEXT_FIELDS:
            for value in (0, False, [], {}):
                with self.subTest(field=field, value=value):
                    with self.assertRaisesRegex(ValueError, field):
                        normalize.normalize(listing(**{field: value}))

    def test_required_source_fields_still_reject_null(self):
        for field in ("company", "address", "url", "availability"):
            with self.subTest(field=field):
                with self.assertRaises(refresh.ValidationError):
                    refresh.validate_source([listing(**{field: None})],
                                            "Green Street Realty", 0, 0.5)

    def test_normalization_writes_snapshot_with_null_optional_fields(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            data, snapshots = root / "data", root / "snapshots"
            data.mkdir()
            snapshots.mkdir()
            record = listing(**dict.fromkeys(OPTIONAL_TEXT_FIELDS))
            (data / "green_street_raw.json").write_text(json.dumps([record]))
            refresh.validate_source([record], "Green Street Realty", 0, 0.5)
            with patch.object(normalize, "DATA_DIR", data), patch.object(
                normalize, "SNAPSHOTS_DIR", snapshots
            ), contextlib.redirect_stdout(io.StringIO()):
                normalize.main()
            date = (snapshots / "latest.txt").read_text().strip()
            with contextlib.closing(sqlite3.connect(snapshots / f"listings_{date}.db")) as conn:
                self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(conn.execute(
                    "SELECT company, property_type, unit_type, description FROM listings"
                ).fetchall(), [("Green Street Realty", "", "", "")])


if __name__ == "__main__":
    unittest.main()

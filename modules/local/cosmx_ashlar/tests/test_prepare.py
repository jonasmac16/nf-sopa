"""Unit tests for CosMx Ashlar input discovery.

Run with the SpatialHub container:
    apptainer exec <image> python -m unittest discover -s modules/local/cosmx_ashlar/tests -v
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd
import tifffile

sys.path.insert(0, str(Path(__file__).parent.parent))

from prepare import discover_inputs, parse_channel_indices, read_all_fovs  # noqa: E402


class PrepareTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)

    def tearDown(self):
        self.temporary_directory.cleanup()

    def _write_fov(self, path: Path, value: int = 1):
        description = (
            '{"BiologicalTarget": "PanCK", "ChannelId": "0", '
            '"BiologicalTarget": "DNA", "ChannelId": "1", "ChannelOrder": "01",}'
        )
        image = np.full((2, 8, 8), value, dtype=np.uint16)
        tifffile.imwrite(path, image, description=description)

    def _dataset(self, compressed: bool = False) -> Path:
        data_dir = self.root / "raw"
        morphology = data_dir / "Morphology2D"
        morphology.mkdir(parents=True)
        self._write_fov(morphology / "sample_F00001.TIF", 1)
        self._write_fov(morphology / "sample_F00002.TIF", 2)
        suffix = ".csv.gz" if compressed else ".csv"
        pd.DataFrame({"FOV": [2, 1], "x_global_px": [8, 0], "y_global_px": [8, 0]}).to_csv(
            data_dir / f"sample_fov_positions_file{suffix}", index=False
        )
        pd.DataFrame({"cell_ID": [1]}).to_csv(data_dir / f"sample_tx_file{suffix}", index=False)
        return data_dir

    def test_discovers_all_fovs_in_source_order_and_channels(self):
        inputs = discover_inputs(self._dataset())
        self.assertEqual(inputs.fovs, [2, 1])
        self.assertEqual(inputs.channel_names, ["PanCK", "DNA"])
        self.assertTrue(str(inputs.morphology_prefix).endswith("Morphology2D/sample_F"))
        self.assertEqual(inputs.transcript_csv.name, "sample_tx_file.csv")

    def test_supports_gzip_and_output_channel_subset(self):
        inputs = discover_inputs(self._dataset(compressed=True), "1")
        self.assertEqual(inputs.fovs, [2, 1])
        self.assertEqual(inputs.channel_names, ["DNA"])

    def test_rejects_duplicate_fovs(self):
        data_dir = self._dataset()
        fov_csv = data_dir / "sample_fov_positions_file.csv"
        pd.DataFrame(
            {"FOV": [1, 1], "x_global_px": [0, 8], "y_global_px": [0, 0]}
        ).to_csv(fov_csv, index=False)
        with self.assertRaisesRegex(ValueError, "duplicate FOV"):
            read_all_fovs(fov_csv)

    def test_rejects_ambiguous_transcript_files(self):
        data_dir = self._dataset()
        pd.DataFrame({"cell_ID": [1]}).to_csv(data_dir / "sample_tx_file.csv.gz", index=False)
        with self.assertRaisesRegex(ValueError, "Expected exactly one"):
            discover_inputs(data_dir)

    def test_rejects_missing_fov_image(self):
        data_dir = self._dataset()
        (data_dir / "Morphology2D/sample_F00002.TIF").unlink()
        with self.assertRaisesRegex(FileNotFoundError, "FOVs \\[2\\]"):
            discover_inputs(data_dir)

    def test_rejects_invalid_channel_lists(self):
        for value in ["", "1,,2", "-1", "1,1", "a"]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_channel_indices(value)
        self.assertEqual(parse_channel_indices("0, 2"), [0, 2])
        self.assertIsNone(parse_channel_indices(None))


if __name__ == "__main__":
    unittest.main()

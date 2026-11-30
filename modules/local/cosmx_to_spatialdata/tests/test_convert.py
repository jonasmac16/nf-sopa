"""Unit tests for SpatialHub-to-Sopa SpatialData normalization.

Run with the SpatialHub container:
    apptainer exec <image> python -m unittest discover -s modules/local/cosmx_to_spatialdata/tests -v
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd
import spatialdata
from spatialdata import SpatialData
from spatialdata.models import Image2DModel, PointsModel
from spatialdata.transformations import Scale, get_transformation

sys.path.insert(0, str(Path(__file__).parent.parent))

from convert import normalize_sdata, read_max_cell_id  # noqa: E402


class ConvertTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)

    def tearDown(self):
        self.temporary_directory.cleanup()

    def _write_inputs(self) -> tuple[Path, Path]:
        main = pd.DataFrame(
            {
                "FOV": [1, 2, 2],
                "cell_ID": [5, 0, 7],
                "target": ["GeneA", "NegativeControl", "GeneB"],
                "x": [100.0, 200.0, 300.0],
                "y": [400.0, 500.0, 600.0],
                "z": [0.0, 0.0, 0.0],
                "preserved": ["a", "b", "c"],
            }
        )
        ctrl = pd.DataFrame(
            {
                "fov": [1],
                "cell_ID": [2],
                "target": ["NegativeControl"],
                "x": [20.0],
                "y": [40.0],
                "z": [1.0],
            }
        )
        sdata = SpatialData(
            images={"image": Image2DModel.parse(np.zeros((1, 10, 10), dtype=np.uint16), c_coords=["DNA"])},
            points={
                "main": PointsModel.parse(main, feature_key="target"),
                "ctrl": PointsModel.parse(ctrl, feature_key="target"),
            },
        )
        zarr_path = self.root / "sample.zarr"
        sdata.write(zarr_path)

        raw_path = self.root / "raw_tx.csv.gz"
        pd.DataFrame({"cell_ID": [5, 0, 7, 50]}).to_csv(raw_path, index=False)
        return zarr_path, raw_path

    def test_normalizes_ids_attributes_and_coordinate_units(self):
        zarr_path, raw_path = self._write_inputs()
        self.assertEqual(read_max_cell_id(raw_path), 50)

        normalize_sdata(zarr_path, raw_path, 0.5)
        result = spatialdata.read_zarr(zarr_path)

        self.assertEqual(result.attrs["cell_segmentation_image"], "image")
        self.assertEqual(result.attrs["transcripts_dataframe"], "main")
        self.assertEqual(list(result.attrs["transcript_to_cell_assignment"]), ["global_cell_id", 0])

        main = result.points["main"].compute()
        np.testing.assert_allclose(main["x"], [50.0, 100.0, 150.0])
        np.testing.assert_allclose(main["y"], [200.0, 250.0, 300.0])
        np.testing.assert_array_equal(main["global_cell_id"], [56, 0, 109])
        self.assertEqual(main["preserved"].tolist(), ["a", "b", "c"])
        self.assertEqual(len(main), 3)

        ctrl = result.points["ctrl"].compute()
        np.testing.assert_allclose(ctrl[["x", "y", "z"]], [[10.0, 20.0, 1.0]])
        self.assertEqual(ctrl["global_cell_id"].tolist(), [53])

        for key in ["main", "ctrl"]:
            points = result.points[key]
            self.assertEqual(points.attrs["spatialdata_attrs"]["feature_key"], "target")
            transformation = get_transformation(points, "global")
            self.assertIsInstance(transformation, Scale)
            np.testing.assert_allclose(transformation.scale[:2], [2.0, 2.0])
            np.testing.assert_allclose(
                points.compute()[["x", "y"]].to_numpy() * np.asarray(transformation.scale[:2]),
                {"main": [[100.0, 400.0], [200.0, 500.0], [300.0, 600.0]], "ctrl": [[20.0, 40.0]]}[key],
            )

    def test_missing_raw_cell_id_is_rejected(self):
        raw_path = self.root / "bad.csv"
        pd.DataFrame({"not_cell_id": [1]}).to_csv(raw_path, index=False)
        with self.assertRaises(ValueError):
            read_max_cell_id(raw_path)


if __name__ == "__main__":
    unittest.main()

"""Persistence contract tests for the SpatialData transformation executor.

These tests execute ``transform.run_stage`` with a background-correction
operation, reopen the written Zarr store, and assert the persisted contract on
the reopened object (manifest-only assertions are not sufficient).

Run from the repository root with the module environment activated, e.g.:

    pytest modules/local/spatialdata_transform/tests -v
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import dask.array as da
import numpy as np
import spatialdata
import xarray as xr
from scipy import ndimage
from skimage.restoration import rolling_ball
from spatialdata import SpatialData
from spatialdata.models import Image2DModel
from spatialdata.transformations import Scale, get_transformation

# Allow importing the executor and operation modules directly.
sys.path.insert(0, str(Path(__file__).parent.parent))

from transform import run_stage  # noqa: E402


RADIUS = 6
PRE_SMOOTH_SIGMA = 1.2
CHANNELS = ["DAPI", "CK", "CD3"]


def _image_array(height: int = 48, width: int = 40) -> np.ndarray:
    """Deterministic uint16 image with a gradient, blobs, impulses, and a dark pixel."""
    yy, xx = np.mgrid[0:height, 0:width]
    image = 150.0 + 60.0 * np.sin(yy / 6.0) + 45.0 * np.cos(xx / 4.0)
    for cy, cx, amplitude in [(12, 15, 900.0), (30, 8, 1300.0), (25, 28, 1000.0)]:
        image += amplitude * np.exp(-(((yy - cy) ** 2) + ((xx - cx) ** 2)) / 6.0)
    rng = np.random.default_rng(11)
    image[rng.integers(1, height - 1, 15), rng.integers(1, width - 1, 15)] += 4000.0
    image += 1500.0 * np.exp(-(((yy - 7) ** 2) + ((xx - 7) ** 2)) / 2.0)
    image[5, 5] = 2.0
    channels = [np.clip(image, 0, 65535).astype(np.uint16)]
    for index in range(1, len(CHANNELS)):
        channels.append(
            (np.clip(np.roll(channels[0], index * 3, axis=(0, 1)) + 100 * index, 0, 65535)).astype(np.uint16)
        )
    return np.stack(channels)


def _expected_corrected(channel: np.ndarray) -> np.ndarray:
    working = channel.astype(np.float64)
    estimate = ndimage.gaussian_filter(working, sigma=PRE_SMOOTH_SIGMA)
    corrected = working - rolling_ball(estimate, radius=RADIUS)
    return np.clip(corrected, 0, 65535).astype(np.uint16)


def _write_toy_sdata(path: Path) -> np.ndarray:
    arr = _image_array()
    dataarray = xr.DataArray(da.from_array(arr, chunks=(1, 24, 20)), dims=["c", "y", "x"])
    image = Image2DModel.parse(
        dataarray,
        c_coords=CHANNELS,
        scale_factors=[2, 2],
        transformations={"global": Scale([0.5, 0.5], axes=["x", "y"])},
    )
    sdata = SpatialData(images={"image": image})
    sdata.write(str(path))
    return arr


def test_run_stage_persists_background_correction(tmp_path):
    arr = _write_toy_sdata(tmp_path / "sample.zarr")
    sdata_path = str(tmp_path / "sample.zarr")

    operations = [
        {
            "name": "background_correction",
            "args": {
                "image_key": "image",
                "output_image_key": "background_corrected",
                "channels": ["DAPI", "CK"],
                "method": "rolling_ball",
                "radius": RADIUS,
                "pre_smooth_sigma": PRE_SMOOTH_SIGMA,
            },
        }
    ]
    meta = {"sample": "sample", "technology": "toy_dataset"}
    manifest_path = str(tmp_path / "manifest.json")
    run_stage(sdata_path, "before_image_segmentation", operations, meta, manifest_path)

    # Reopen the persisted store and verify the full contract on disk.
    reopened = spatialdata.read_zarr(sdata_path)

    # Source image and all its full-resolution channels remain unchanged.
    source = reopened.images["image"]
    assert list(source.keys()) == ["scale0", "scale1", "scale2"]
    np.testing.assert_array_equal(source["scale0"]["image"].compute().values, arr)
    assert list(source["scale0"]["image"].coords["c"].values) == CHANNELS

    # The corrected image exists with corrected selected channels and an
    # unchanged unselected full-resolution channel.
    corrected = reopened.images["background_corrected"]
    assert list(corrected.keys()) == ["scale0", "scale1", "scale2"]
    assert [
        (corrected[name]["image"].sizes["y"], corrected[name]["image"].sizes["x"])
        for name in corrected.keys()
    ] == [(48, 40), (24, 20), (12, 10)]

    fullres = corrected["scale0"]["image"].compute()
    assert fullres.dtype == np.uint16
    assert list(fullres.coords["c"].values) == CHANNELS
    np.testing.assert_array_equal(fullres.sel(c="DAPI").values, _expected_corrected(arr[0]))
    np.testing.assert_array_equal(fullres.sel(c="CK").values, _expected_corrected(arr[1]))
    np.testing.assert_array_equal(fullres.sel(c="CD3").values, arr[2])

    # The new image is registered as the cell segmentation image.
    assert reopened.attrs.get("cell_segmentation_image") == "background_corrected"

    # Transformations survive the write/reopen roundtrip.
    assert get_transformation(corrected, get_all=True) == get_transformation(source, get_all=True)

    # Lower levels are regenerated from the corrected full resolution, not
    # copied from source lower levels (coarsen-mean, trimmed on the right).
    expected_fullres = xr.DataArray(
        da.from_array(
            np.stack([_expected_corrected(arr[0]), _expected_corrected(arr[1]), arr[2]])
        ),
        dims=["c", "y", "x"],
        coords={"c": CHANNELS},
    )
    expected_scale1 = (
        expected_fullres.coarsen({"y": 2, "x": 2}, boundary="trim", side="right")
        .mean()
        .astype(np.uint16)
    )
    np.testing.assert_array_equal(
        corrected["scale1"]["image"].compute().values, expected_scale1.compute().values
    )

    # No smoothed intermediate or in-place background-corrected source image
    # was produced: only the two expected image elements exist.
    assert set(reopened.images.keys()) == {"image", "background_corrected"}

    # The manifest records the operation with its arguments and report.
    manifest = json.loads(Path(manifest_path).read_text())
    assert manifest["stage"] == "before_image_segmentation"
    assert manifest["sample"] == "sample"
    assert len(manifest["operations"]) == 1
    operation = manifest["operations"][0]
    assert operation["name"] == "background_correction"
    assert operation["args"]["output_image_key"] == "background_corrected"
    report = operation["report"]
    assert report["output_image_key"] == "background_corrected"
    assert report["channels"] == ["DAPI", "CK"]
    assert report["method"] == "rolling_ball"
    assert report["method_args"] == {"radius": RADIUS}
    assert report["pre_smooth_sigma"] == PRE_SMOOTH_SIGMA
    assert report["fullres_scale"] == "scale0"
    assert report["scale_factors"] == [2, 2]
    assert report["input_dtype"] == "uint16"
    assert report["output_dtype"] == "uint16"
    assert set(report["after_stats"]) == {"DAPI", "CK"}
    assert report["after_stats"]["DAPI"] != report["before_stats"]["DAPI"]
    assert manifest["before_summary"]["images"] == ["image"]
    assert manifest["after_summary"]["images"] == ["background_corrected", "image"]

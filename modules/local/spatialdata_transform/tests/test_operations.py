"""Numerical/unit tests for the SpatialData transformation operations.

Run from the repository root with the module environment activated, e.g.:

    pytest modules/local/spatialdata_transform/tests -v
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import dask.array as da
import numpy as np
import pandas as pd
import pytest
import xarray as xr
from dask.base import is_dask_collection
from geopandas import GeoDataFrame
from scipy import ndimage
from shapely.geometry import Polygon
from skimage.morphology import disk, square, white_tophat
from skimage.restoration import rolling_ball
from spatialdata import SpatialData
from spatialdata.models import Image2DModel, PointsModel, ShapesModel
from spatialdata.transformations import Identity, Scale, get_transformation

# Allow importing the operation module without treating the whole repo as a package.
sys.path.insert(0, str(Path(__file__).parent.parent))

import operations  # noqa: E402
from operations import (  # noqa: E402
    BackgroundCorrectionOperation,
    FilterCellsOperation,
    MergeChannelsOperation,
    OperationError,
    _background_correct_channel,
    _is_multiscale_image,
    _validated_pyramid,
)


# ---- shared fixtures and helpers -------------------------------------------


DARK_PIXEL = (5, 5)


def _deterministic_array(height: int, width: int) -> np.ndarray:
    """Build a deterministic uint16 image with scientifically relevant features.

    The image contains a smooth background gradient, fluorescent Gaussian
    structures (some crossing common chunk seams), impulse (salt) noise, and a
    deliberately dark pixel adjacent to brighter pixels so that rolling-ball
    background estimates exceed the pixel value there.
    """
    yy, xx = np.mgrid[0:height, 0:width]
    image = 150.0 + 60.0 * np.sin(yy / 6.0) + 45.0 * np.cos(xx / 4.0)

    # Fluorescent structures; several centers sit on/cross 16-pixel chunk seams.
    for cy, cx, amplitude in [
        (12, 15, 900.0),
        (30, 8, 1300.0),
        (25, 38, 1000.0),
        (16, 32, 1100.0),
        (32, 16, 800.0),
    ]:
        image += amplitude * np.exp(-(((yy - cy) ** 2) + ((xx - cx) ** 2)) / 6.0)

    # Impulse (salt) noise.
    rng = np.random.default_rng(11)
    salt_rows = rng.integers(1, height - 1, 25)
    salt_cols = rng.integers(1, width - 1, 25)
    image[salt_rows, salt_cols] += 4000.0

    # A bright structure around the dark pixel: the rolling ball cannot dip
    # into a single dark pixel, so its background there exceeds the pixel value.
    dark_y, dark_x = DARK_PIXEL
    image += 1500.0 * np.exp(
        -(((yy - (dark_y + 2)) ** 2) + ((xx - (dark_x + 2)) ** 2)) / 2.0
    )
    image[dark_y, dark_x] = 2.0

    return np.clip(image, 0.0, 65535.0).astype(np.uint16)


def _multi_channel_array(height: int, width: int, channels: list[str]) -> np.ndarray:
    """Deterministic multi-channel image; every channel is distinct."""
    base = _deterministic_array(height, width)
    arrays = [base]
    for index in range(1, len(channels)):
        shifted = np.roll(base, index * 3, axis=(0, 1))
        arrays.append(shifted + 100 * index)
    return np.stack(arrays).astype(np.uint16)


def _expected_corrected(
    arr: np.ndarray,
    method: str,
    kwargs: dict,
    pre_smooth_sigma: float | None = None,
) -> np.ndarray:
    """Independently compute the expected whole-array correction result.

    Mirrors the operation contract: float64 arithmetic, original-minus-background
    subtraction, then a single clip/cast to the source dtype.
    """
    working = arr.astype(np.float64)
    if method == "subtract_constant":
        corrected = working - float(kwargs["value"])
    elif method == "divide":
        corrected = working / float(kwargs["value"])
    elif method == "gaussian":
        corrected = working - ndimage.gaussian_filter(working, sigma=float(kwargs["sigma"]))
    elif method == "rolling_ball":
        if pre_smooth_sigma is not None:
            estimate_source = ndimage.gaussian_filter(working, sigma=float(pre_smooth_sigma))
        else:
            estimate_source = working
        corrected = working - rolling_ball(estimate_source, radius=int(kwargs["radius"]))
    elif method == "tophat":
        if kwargs.get("selem", "disk") == "disk":
            footprint = disk(int(kwargs["radius"]))
        else:
            footprint = square(2 * int(kwargs["radius"]) + 1)
        corrected = white_tophat(working, footprint=footprint)
    else:
        raise ValueError(f"unknown method {method}")

    info = np.iinfo(arr.dtype)
    return np.clip(corrected, info.min, info.max).astype(arr.dtype)


def _image_from_array(
    arr: np.ndarray,
    channels: list[str],
    chunks: tuple | None = None,
    scale_factors: list | None = None,
    transformations: dict | None = None,
):
    """Parse an in-memory array into a SpatialData image element."""
    data = da.from_array(arr, chunks=chunks) if chunks is not None else da.from_array(arr)
    dataarray = xr.DataArray(data, dims=["c", "y", "x"])
    return Image2DModel.parse(
        dataarray,
        c_coords=channels,
        scale_factors=scale_factors,
        transformations=transformations or {"global": Identity()},
    )


def _shapes():
    geoms = [
        Polygon([(0, 0), (3, 0), (3, 3), (0, 3)]),
        Polygon([(4, 4), (5, 4), (5, 5), (4, 5)]),
        Polygon([(6, 6), (8, 6), (8, 8), (6, 8)]),
    ]
    return ShapesModel.parse(GeoDataFrame({"geometry": geoms}))


def _ctx(name: str, args: dict):
    return {"name": name, "stage": "before_image_segmentation", "args": args}


def _fullres(image):
    """Return the full-resolution DataArray of a parsed image element."""
    if isinstance(image, xr.DataArray):
        return image
    return image["scale0"]["image"]


# ---- background correction: operation contract -----------------------------


@pytest.mark.parametrize(
    "method, kwargs",
    [
        ("subtract_constant", {"value": 25}),
        ("divide", {"value": 2.0}),
        ("gaussian", {"sigma": 1.0}),
        ("rolling_ball", {"radius": 3}),
    ],
)
def test_background_correction_methods(method, kwargs):
    arr = _multi_channel_array(40, 55, ["DAPI", "CK", "CD3"])
    # Single spatial chunk: every method must match the whole-array reference.
    image = _image_from_array(arr, ["DAPI", "CK", "CD3"], chunks=(3, 40, 55))
    sdata = SpatialData(images={"im": image})

    ctx = _ctx(
        "background_correction",
        {
            "image_key": "im",
            "output_image_key": "corrected",
            "channel": "DAPI",
            "method": method,
            **kwargs,
        },
    )
    op = BackgroundCorrectionOperation()
    op.validate(ctx, sdata)
    sdata2, report = op.apply(sdata, ctx)

    # A new image is created; the source image is untouched.
    assert "corrected" in sdata2.images
    assert sdata2.attrs.get("cell_segmentation_image") == "corrected"
    assert np.array_equal(sdata2.images["im"].compute().values, arr)

    out = _fullres(sdata2.images["corrected"])
    assert is_dask_collection(out.data)
    assert out.dtype == np.uint16
    assert list(out.coords["c"].values) == ["DAPI", "CK", "CD3"]

    expected = _expected_corrected(arr[0], method, kwargs)
    np.testing.assert_array_equal(out.sel(c="DAPI").compute().values, expected)

    # Unselected channels are copied unchanged at full resolution.
    np.testing.assert_array_equal(out.sel(c="CK").compute().values, arr[1])
    np.testing.assert_array_equal(out.sel(c="CD3").compute().values, arr[2])

    assert report["image_key"] == "im"
    assert report["output_image_key"] == "corrected"
    assert report["channels"] == ["DAPI"]
    assert report["method"] == method
    assert report["method_args"] == kwargs
    assert report["pre_smooth_sigma"] is None
    assert report["input_dtype"] == "uint16"
    assert report["output_dtype"] == "uint16"
    assert report["before_stats"]["DAPI"]["min"] == 2.0
    assert report["after_stats"]["DAPI"] != report["before_stats"]["DAPI"]


def test_tophat_matches_whole_array_reference_in_interior():
    """White top-hat matches the whole-array reference away from the border band.

    ``tophat`` is applied block-wise with reflect-padded overlap (the
    long-standing behavior): skimage's morphology uses its own border handling,
    so pixels within ``radius`` of the image border follow the reflect-padded
    block semantics instead of the whole-array border rule. The interior is
    exact, the output stays non-negative thanks to the float64 working array,
    and the source image is preserved.
    """
    radius = 3
    arr = _multi_channel_array(40, 55, ["DAPI", "CK", "CD3"])
    image = _image_from_array(arr, ["DAPI", "CK", "CD3"], chunks=(3, 40, 55))
    sdata = SpatialData(images={"im": image})

    ctx = _ctx(
        "background_correction",
        {
            "image_key": "im",
            "output_image_key": "corrected",
            "channel": "DAPI",
            "method": "tophat",
            "radius": radius,
        },
    )
    op = BackgroundCorrectionOperation()
    op.validate(ctx, sdata)
    sdata2, report = op.apply(sdata, ctx)

    out = _fullres(sdata2.images["corrected"])
    values = out.sel(c="DAPI").compute().values
    expected = _expected_corrected(arr[0], "tophat", {"radius": radius})

    np.testing.assert_array_equal(values[radius:-radius, radius:-radius], expected[radius:-radius, radius:-radius])
    assert (values >= 0).all()
    assert out.dtype == np.uint16
    assert np.array_equal(sdata2.images["im"].compute().values, arr)
    assert report["method_args"] == {"radius": radius}


def test_multichannel_selection_follows_labels_not_order():
    arr = _multi_channel_array(40, 55, ["DAPI", "CK", "CD3"])
    image = _image_from_array(arr, ["DAPI", "CK", "CD3"], chunks=(1, 20, 20))
    sdata = SpatialData(images={"im": image})

    ctx = _ctx(
        "background_correction",
        {
            "image_key": "im",
            "output_image_key": "corrected",
            "channels": ["CD3", "DAPI"],
            "method": "rolling_ball",
            "radius": 4,
        },
    )
    op = BackgroundCorrectionOperation()
    op.validate(ctx, sdata)
    sdata2, report = op.apply(sdata, ctx)

    out = _fullres(sdata2.images["corrected"]).compute().values

    # Channel order follows the source coordinates; correction follows labels.
    assert list(_fullres(sdata2.images["corrected"]).coords["c"].values) == ["DAPI", "CK", "CD3"]
    np.testing.assert_array_equal(
        out[0], _expected_corrected(arr[0], "rolling_ball", {"radius": 4})
    )
    np.testing.assert_array_equal(out[1], arr[1])
    np.testing.assert_array_equal(
        out[2], _expected_corrected(arr[2], "rolling_ball", {"radius": 4})
    )

    # The report records the requested (label) order.
    assert report["channels"] == ["CD3", "DAPI"]
    assert set(report["before_stats"]) == {"CD3", "DAPI"}
    assert np.array_equal(sdata2.images["im"].compute().values, arr)


def test_rolling_ball_exact_across_chunk_layouts():
    """Rolling-ball correction matches whole-array references for adverse chunking.

    Covers regular multi-chunk layouts with features crossing seams, irregular
    tail chunks, chunks smaller than the rolling-ball halo, a radius at least
    as large as a small spatial axis, the degenerate radius-0 case, and
    pre-smoothing combined with chunking. Full-array equality includes interior
    seams, corners, and outer edges.
    """
    cases = [
        # (chunks, radius, shape, pre_smooth_sigma)
        ((16, 16), 6, (48, 64), None),
        (((32, 9, 7), (30, 10, 8)), 6, (48, 48), None),
        ((4, 4), 9, (48, 48), None),
        ((6, 20), 15, (12, 60), None),
        ((16, 16), 0, (32, 32), None),
        ((16, 16), 6, (48, 64), 1.2),
    ]
    for chunks, radius, shape, sigma in cases:
        arr = _deterministic_array(*shape)
        image = _image_from_array(arr[None], ["DAPI"], chunks=(1, *chunks))
        sdata = SpatialData(images={"im": image})

        args = {
            "image_key": "im",
            "output_image_key": "corrected",
            "channel": "DAPI",
            "method": "rolling_ball",
            "radius": radius,
        }
        if sigma is not None:
            args["pre_smooth_sigma"] = sigma
        ctx = _ctx("background_correction", args)

        op = BackgroundCorrectionOperation()
        op.validate(ctx, sdata)
        sdata2, report = op.apply(sdata, ctx)

        out = _fullres(sdata2.images["corrected"]).compute().values[0]
        expected = _expected_corrected(arr, "rolling_ball", {"radius": radius}, sigma)
        np.testing.assert_array_equal(
            out,
            expected,
            err_msg=f"rolling_ball mismatch for chunks={chunks}, radius={radius}, sigma={sigma}",
        )

        # Explicit seam/corner/outer-edge comparisons against the reference.
        if shape == (48, 64) and chunks == (16, 16):
            np.testing.assert_array_equal(out[16, :], expected[16, :])  # horizontal seam
            np.testing.assert_array_equal(out[:, 32], expected[:, 32])  # vertical seam
            np.testing.assert_array_equal(out[0, 0], expected[0, 0])  # corner
            np.testing.assert_array_equal(out[0, :], expected[0, :])  # outer edge
            np.testing.assert_array_equal(out[:, -1], expected[:, -1])  # outer edge
            np.testing.assert_array_equal(out[25:40, 28:36], expected[25:40, 28:36])

        assert np.array_equal(sdata2.images["im"].compute().values, arr[None])
        assert report["scale_factors"] is None
        assert report["fullres_scale"] is None


def test_pre_smooth_sigma_only_changes_the_background_estimate():
    arr = _deterministic_array(40, 55)
    image = _image_from_array(arr[None], ["DAPI"], chunks=(1, 20, 20))
    sdata = SpatialData(images={"im": image})

    def _apply(sigma):
        args = {
            "image_key": "im",
            "output_image_key": f"corrected_{sigma}",
            "channel": "DAPI",
            "method": "rolling_ball",
            "radius": 6,
        }
        if sigma is not None:
            args["pre_smooth_sigma"] = sigma
        ctx = _ctx("background_correction", args)
        BackgroundCorrectionOperation().validate(ctx, sdata)
        return BackgroundCorrectionOperation().apply(sdata, ctx)

    sdata_plain, report_plain = _apply(None)
    sdata_smooth, report_smooth = _apply(1.2)

    plain = _fullres(sdata_plain.images["corrected_None"]).compute().values[0]
    smooth = _fullres(sdata_smooth.images["corrected_1.2"]).compute().values[0]

    expected_plain = _expected_corrected(arr, "rolling_ball", {"radius": 6})
    expected_smooth = _expected_corrected(arr, "rolling_ball", {"radius": 6}, 1.2)
    np.testing.assert_array_equal(plain, expected_plain)
    np.testing.assert_array_equal(smooth, expected_smooth)

    # The pre-smoothed estimate differs where expected (impulse noise drives
    # rolling-ball estimates; smoothing changes the background there).
    assert not np.array_equal(plain, smooth)
    assert report_plain["pre_smooth_sigma"] is None
    assert report_smooth["pre_smooth_sigma"] == 1.2
    assert report_smooth["method_args"] == {"radius": 6}

    # The saved foreground always comes from the original pixels: without
    # pre-smoothing the unsmoothed estimate is used, and both results subtract
    # from the original image, not from any smoothed intermediate.
    assert np.array_equal(sdata_smooth.images["im"].compute().values, arr[None])


def test_dark_pixel_unsigned_wraparound_regression():
    """A pre-smoothed estimate can exceed a dark pixel next to bright pixels.

    Rolling the ball over the smoothed copy means the background under the dark
    pixel is estimated from its bright surroundings, so the residual is
    negative. Unsigned outputs must clip that to zero; naive uint16 subtraction
    would wrap around to a huge value (the historical bug).
    """
    radius = 8
    sigma = 1.2
    arr = _deterministic_array(40, 55)
    image = _image_from_array(arr[None], ["DAPI"], chunks=(1, 20, 20))
    sdata = SpatialData(images={"im": image})

    ctx = _ctx(
        "background_correction",
        {
            "image_key": "im",
            "output_image_key": "corrected",
            "channel": "DAPI",
            "method": "rolling_ball",
            "radius": radius,
            "pre_smooth_sigma": sigma,
        },
    )
    BackgroundCorrectionOperation().validate(ctx, sdata)
    sdata2, _ = BackgroundCorrectionOperation().apply(sdata, ctx)

    working = arr.astype(np.float64)
    smoothed = ndimage.gaussian_filter(working, sigma=sigma)
    background = rolling_ball(smoothed, radius=radius)
    dark_y, dark_x = DARK_PIXEL

    # The setup is meaningful only if the smoothed estimate exceeds the pixel.
    residual = working - background
    assert residual[dark_y, dark_x] < 0

    # The saved foreground comes from the original pixels, clipped to zero.
    out = _fullres(sdata2.images["corrected"]).compute().values[0]
    np.testing.assert_array_equal(
        out, np.clip(residual, 0, 65535).astype(np.uint16)
    )
    assert out[dark_y, dark_x] == 0

    # The naive unsigned subtraction would have wrapped around.
    naive = arr - background.astype(np.uint16)
    assert naive[dark_y, dark_x] > 60000


def test_only_full_resolution_is_corrected(monkeypatch):
    """Spy on the channel-correction helper's logical input shapes.

    Rolling-ball call counts include block-level calls, so only the helper's
    logical input shapes prove that the operation corrects full resolution and
    never the source pyramid's lower levels.
    """
    arr = _multi_channel_array(48, 64, ["DAPI", "CK"])
    image = _image_from_array(arr, ["DAPI", "CK"], chunks=(1, 16, 16), scale_factors=[2, 2])
    sdata = SpatialData(images={"im": image})

    seen_shapes: list[tuple[int, ...]] = []
    real = operations._background_correct_channel

    def spy(channel_da, method, kwargs, pre_smooth_sigma=None):
        seen_shapes.append(tuple(channel_da.shape))
        return real(channel_da, method, kwargs, pre_smooth_sigma)

    monkeypatch.setattr(operations, "_background_correct_channel", spy)

    ctx = _ctx(
        "background_correction",
        {
            "image_key": "im",
            "output_image_key": "corrected",
            "channels": ["DAPI", "CK"],
            "method": "rolling_ball",
            "radius": 5,
        },
    )
    op = BackgroundCorrectionOperation()
    op.validate(ctx, sdata)
    op.apply(sdata, ctx)

    assert seen_shapes == [(48, 64), (48, 64)]
    assert (24, 32) not in seen_shapes


def test_multiscale_pyramid_regenerated_from_corrected_fullres():
    height, width = 65, 33  # odd dimensions
    arr = _multi_channel_array(height, width, ["DAPI", "CK", "CD3"])
    image = _image_from_array(
        arr,
        ["DAPI", "CK", "CD3"],
        chunks=(1, height, width),
        scale_factors=[2, 2],
        transformations={"global": Scale([2.0, 2.0], axes=["x", "y"])},
    )
    sdata = SpatialData(images={"im": image})
    image["scale0"]["image"].attrs["custom_source_attr"] = "preserved"

    # Intentionally alter a source lower level: the output pyramid must be
    # regenerated from corrected full resolution, not copied from this level.
    altered = xr.DataArray(
        da.from_array(np.zeros((3, 16, 8), dtype=np.uint16)),
        dims=["c", "y", "x"],
        coords={"c": ["DAPI", "CK", "CD3"]},
    )
    image["scale2"]["image"] = altered
    source_scale1_before = image["scale1"]["image"].compute().values

    ctx = _ctx(
        "background_correction",
        {
            "image_key": "im",
            "output_image_key": "corrected",
            "channels": ["DAPI", "CD3"],
            "method": "rolling_ball",
            "radius": 5,
            "pre_smooth_sigma": 1.1,
        },
    )
    op = BackgroundCorrectionOperation()
    op.validate(ctx, sdata)
    sdata2, report = op.apply(sdata, ctx)

    out = sdata2.images["corrected"]
    assert _is_multiscale_image(out)
    assert list(out.keys()) == ["scale0", "scale1", "scale2"]
    assert [
        (out[name]["image"].sizes["y"], out[name]["image"].sizes["x"]) for name in out.keys()
    ] == [(65, 33), (32, 16), (16, 8)]
    assert report["fullres_scale"] == "scale0"
    assert report["scale_factors"] == [2, 2]

    # Corrected full resolution: selected channels corrected, unselected copied.
    expected_fullres = arr.copy()
    expected_fullres[0] = _expected_corrected(arr[0], "rolling_ball", {"radius": 5}, 1.1)
    expected_fullres[2] = _expected_corrected(arr[2], "rolling_ball", {"radius": 5}, 1.1)
    out_scale0 = out["scale0"]["image"].compute().values
    np.testing.assert_array_equal(out_scale0, expected_fullres)
    assert list(out["scale0"]["image"].coords["c"].values) == ["DAPI", "CK", "CD3"]
    assert out["scale0"]["image"].dtype == np.uint16

    # Lower levels are downsampled from the corrected full resolution, never
    # independently corrected and never copied from the altered source level.
    expected_da = xr.DataArray(
        da.from_array(expected_fullres),
        dims=["c", "y", "x"],
        coords={"c": ["DAPI", "CK", "CD3"]},
    )
    expected_scale1 = (
        expected_da.coarsen({"y": 2, "x": 2}, boundary="trim", side="right")
        .mean()
        .astype(np.uint16)
    )
    expected_scale2 = (
        expected_scale1.coarsen({"y": 2, "x": 2}, boundary="trim", side="right")
        .mean()
        .astype(np.uint16)
    )
    np.testing.assert_array_equal(out["scale1"]["image"].compute().values, expected_scale1.compute().values)
    np.testing.assert_array_equal(out["scale2"]["image"].compute().values, expected_scale2.compute().values)
    assert not np.array_equal(out["scale2"]["image"].compute().values, np.zeros((3, 16, 8), dtype=np.uint16))

    # The source image, including its altered lower level, is unchanged.
    source = sdata2.images["im"]
    assert np.array_equal(source["scale0"]["image"].compute().values, arr)
    assert np.array_equal(source["scale1"]["image"].compute().values, source_scale1_before)
    assert np.array_equal(source["scale2"]["image"].compute().values, np.zeros((3, 16, 8), dtype=np.uint16))

    # Transformations and non-transform metadata are preserved.
    assert get_transformation(out, get_all=True) == get_transformation(source, get_all=True)
    assert out["scale0"]["image"].attrs.get("custom_source_attr") == "preserved"
    assert sdata2.attrs.get("cell_segmentation_image") == "corrected"


def test_single_scale_stays_single_scale():
    arr = _multi_channel_array(32, 40, ["DAPI", "CK"])
    image = _image_from_array(
        arr,
        ["DAPI", "CK"],
        transformations={"global": Scale([1.5, 1.5], axes=["x", "y"])},
    )
    sdata = SpatialData(images={"im": image})

    ctx = _ctx(
        "background_correction",
        {
            "image_key": "im",
            "output_image_key": "corrected",
            "channel": "DAPI",
            "method": "gaussian",
            "sigma": 1.0,
        },
    )
    op = BackgroundCorrectionOperation()
    op.validate(ctx, sdata)
    sdata2, report = op.apply(sdata, ctx)

    out = sdata2.images["corrected"]
    assert isinstance(out, xr.DataArray)
    assert not _is_multiscale_image(out)
    np.testing.assert_array_equal(
        out.compute().values[0], _expected_corrected(arr[0], "gaussian", {"sigma": 1.0})
    )
    # Transformations survive the full-resolution reconstruction and parse.
    assert get_transformation(out, get_all=True) == get_transformation(
        sdata2.images["im"], get_all=True
    )
    assert report["scale_factors"] is None
    assert report["fullres_scale"] is None


# ---- background correction: channel helper numerics ------------------------


@pytest.mark.parametrize(
    "method, kwargs",
    [
        ("subtract_constant", {"value": 25}),
        ("divide", {"value": 2.0}),
        ("gaussian", {"sigma": 1.0}),
        ("rolling_ball", {"radius": 3}),
        ("rolling_ball", {"radius": 3, "pre_smooth_sigma": 1.3}),
        ("tophat", {"radius": 3}),
    ],
)
def test_background_correct_channel_numpy_exact(method, kwargs):
    """NumPy inputs follow the same float64 contract as Dask inputs."""
    arr = _deterministic_array(40, 55)
    channel_da = xr.DataArray(arr, dims=["y", "x"])

    pre_smooth_sigma = kwargs.pop("pre_smooth_sigma", None)
    corrected = _background_correct_channel(channel_da, method, kwargs, pre_smooth_sigma)

    expected = _expected_corrected(arr, method, kwargs, pre_smooth_sigma)
    assert corrected.dtype == np.uint16
    np.testing.assert_array_equal(corrected.values, expected)


def test_background_correct_channel_signed_dtype_semantics():
    arr = _deterministic_array(20, 20).astype(np.int16)
    channel_da = xr.DataArray(arr, dims=["y", "x"])
    corrected = _background_correct_channel(channel_da, "subtract_constant", {"value": 1000})

    expected = np.clip(arr.astype(np.float64) - 1000, -32768, 32767).astype(np.int16)
    assert corrected.dtype == np.int16
    np.testing.assert_array_equal(corrected.values, expected)


def test_background_correct_channel_float_dtype_semantics():
    arr = _deterministic_array(20, 20).astype(np.float32) / 10.0
    channel_da = xr.DataArray(arr, dims=["y", "x"])
    corrected = _background_correct_channel(channel_da, "subtract_constant", {"value": 30.0})

    # Floating outputs keep their dtype semantics: negative residuals survive.
    expected = (arr.astype(np.float64) - 30.0).astype(np.float32)
    assert corrected.dtype == np.float32
    np.testing.assert_array_equal(corrected.values, expected)
    assert corrected.values.min() < 0


# ---- background correction: validation failures ----------------------------


def _validation_sdata(with_extra_image: bool = False):
    arr = _multi_channel_array(32, 40, ["DAPI", "CK", "CD3"])
    image = _image_from_array(arr, ["DAPI", "CK", "CD3"])
    images = {"im": image}
    if with_extra_image:
        images["existing"] = image
    return SpatialData(images=images)


_BASE_ARGS = {
    "image_key": "im",
    "output_image_key": "corrected",
    "channel": "DAPI",
    "method": "rolling_ball",
    "radius": 4,
}


@pytest.mark.parametrize(
    "changes, remove, needle",
    [
        ({}, ["output_image_key"], "Missing required argument 'output_image_key'"),
        ({"channels": ["DAPI"]}, [], "not both"),
        ({}, ["channel"], "Provide one of 'channel'"),
        ({"channel": ""}, [], "non-empty string"),
        ({"channels": []}, ["channel"], "non-empty ordered list"),
        ({"channels": ["DAPI", "DAPI"]}, ["channel"], "Duplicate channel labels"),
        ({"channel": "unknown_channel"}, [], "does not have a unique channel 'unknown_channel'"),
        ({"channel": 123}, [], "channel must be a non-empty string"),
        ({"channels": [1, "DAPI"]}, ["channel"], "All entries in 'channels' must be non-empty strings"),
        ({"output_image_key": "im"}, [], "must differ from image_key"),
        ({"output_image_key": ""}, [], "non-empty string"),
        ({"method": "unknown_method"}, [], "Unknown background-correction method"),
        ({"method": "divide", "value": 0}, ["radius"], "requires a non-zero value"),
        ({"radius": True}, [], "must be a number, not a boolean"),
        (
            {"method": "subtract_constant", "value": True},
            ["radius"],
            "must be a number, not a boolean",
        ),
        ({"pre_smooth_sigma": True}, [], "greater than zero"),
        ({"pre_smooth_sigma": 0}, [], "greater than zero"),
        ({"pre_smooth_sigma": -1.2}, [], "greater than zero"),
        ({"pre_smooth_sigma": float("nan")}, [], "greater than zero"),
        ({"pre_smooth_sigma": float("inf")}, [], "greater than zero"),
        (
            {"method": "gaussian", "sigma": 1.0, "pre_smooth_sigma": 1.0},
            ["radius"],
            "only supported with method 'rolling_ball'",
        ),
    ],
)
def test_background_correction_validation_failures(changes, remove, needle):
    sdata = _validation_sdata()
    args = dict(_BASE_ARGS)
    args.update(changes)
    for key in remove:
        args.pop(key)
    with pytest.raises(OperationError, match=re.escape(needle)):
        BackgroundCorrectionOperation().validate(_ctx("background_correction", args), sdata)


def test_background_correction_rejects_existing_output_key_image():
    sdata = _validation_sdata(with_extra_image=True)
    args = dict(_BASE_ARGS, output_image_key="existing")
    with pytest.raises(OperationError, match="already exists as an element of type: images"):
        BackgroundCorrectionOperation().validate(_ctx("background_correction", args), sdata)


@pytest.mark.parametrize("element_type", ["shapes", "points"])
def test_background_correction_rejects_cross_element_type_key_collision(element_type):
    sdata = _validation_sdata()
    if element_type == "shapes":
        sdata.shapes["corrected"] = _shapes()
    else:
        sdata.points["corrected"] = PointsModel.parse(pd.DataFrame({"x": [1.0], "y": [2.0]}))
    with pytest.raises(OperationError, match=f"element of type: {element_type}"):
        BackgroundCorrectionOperation().validate(_ctx("background_correction", dict(_BASE_ARGS)), sdata)


def test_background_correction_rejects_ambiguous_pyramid():
    arr = np.zeros((2, 8, 8), dtype=np.uint16)
    image = _image_from_array(arr, ["DAPI", "CK"], scale_factors=[3])
    sdata = SpatialData(images={"im": image})

    with pytest.raises(OperationError, match="ambiguous pyramid"):
        BackgroundCorrectionOperation().validate(
            _ctx("background_correction", dict(_BASE_ARGS)), sdata
        )


def test_background_correction_rejects_anisotropic_pyramid():
    arr = np.zeros((2, 33, 65), dtype=np.uint16)
    image = _image_from_array(arr, ["DAPI", "CK"], scale_factors=[{"y": 4, "x": 2}])
    sdata = SpatialData(images={"im": image})

    with pytest.raises(OperationError, match="anisotropic scale factor"):
        BackgroundCorrectionOperation().validate(
            _ctx("background_correction", dict(_BASE_ARGS)), sdata
        )


def _manual_tree(levels: dict[str, tuple[int, int]], var_name: str = "image") -> xr.DataTree:
    nodes = {}
    for name, shape in levels.items():
        arr = da.from_array(np.zeros((2, *shape), dtype=np.uint16))
        nodes[name] = xr.Dataset(
            {var_name: xr.DataArray(arr, dims=["c", "y", "x"], coords={"c": ["a", "b"]})}
        )
    return xr.DataTree.from_dict(nodes)


def test_validated_pyramid_rejects_unsupported_trees():
    # Non-contiguous scale names.
    with pytest.raises(OperationError, match="unsupported multiscale scale names"):
        _validated_pyramid(_manual_tree({"scale0": (16, 16), "scale2": (8, 8)}), "im")

    # Shapes that do not strictly decrease.
    with pytest.raises(OperationError, match="must strictly decrease"):
        _validated_pyramid(_manual_tree({"scale0": (8, 8), "scale1": (16, 16)}), "im")

    # No integer scale factor maps one level onto the next.
    with pytest.raises(OperationError, match="no integer scale factor"):
        _validated_pyramid(_manual_tree({"scale0": (9, 9), "scale1": (5, 5)}), "im")

    # Missing 'image' data variable.
    with pytest.raises(OperationError, match="has no 'image' data variable"):
        _validated_pyramid(_manual_tree({"scale0": (16, 16), "scale1": (8, 8)}, var_name="not_image"), "im")


def test_background_correction_rejects_wrong_stage():
    arr = _multi_channel_array(32, 40, ["DAPI", "CK"])
    sdata = SpatialData(images={"im": _image_from_array(arr, ["DAPI", "CK"])})
    ctx = {"name": "background_correction", "stage": "after_conversion", "args": dict(_BASE_ARGS)}
    with pytest.raises(OperationError, match="does not support stage"):
        BackgroundCorrectionOperation().validate(ctx, sdata)


# ---- merge channels --------------------------------------------------------


def test_merge_channels_max():
    arr = np.zeros((3, 4, 4), dtype=np.uint16)
    arr[0] = 10
    arr[1] = 20
    arr[2] = 30
    da = xr.DataArray(arr, dims=["c", "y", "x"])
    im = Image2DModel.parse(da, c_coords=["DAPI", "membrane_a", "membrane_b"], transformations={"global": Identity()})
    sdata = SpatialData(images={"im": im})

    ctx = {
        "args": {"image_key": "im", "channels": ["membrane_a", "membrane_b"]},
        "stage": "before_image_segmentation",
    }
    MergeChannelsOperation().validate(ctx, sdata)
    sdata2, report = MergeChannelsOperation().apply(sdata, ctx)

    merged = sdata2.images["im"].sel(c="combined_membrane").compute()
    assert (merged == 30).all()
    assert list(sdata2.images["im"].coords["c"].values) == ["DAPI", "membrane_a", "membrane_b", "combined_membrane"]
    assert report["method"] == "max"


def test_merge_channels_prod_scaling():
    arr = np.zeros((2, 2, 2), dtype=np.uint16)
    arr[0] = 300
    arr[1] = 300
    da = xr.DataArray(arr, dims=["c", "y", "x"])
    im = Image2DModel.parse(da, c_coords=["a", "b"], transformations={"global": Identity()})
    sdata = SpatialData(images={"im": im})

    ctx = {
        "args": {"image_key": "im", "channels": ["a", "b"], "method": "prod", "output_channel": "prod_ch"},
        "stage": "before_image_segmentation",
    }
    MergeChannelsOperation().validate(ctx, sdata)
    sdata2, _ = MergeChannelsOperation().apply(sdata, ctx)

    expected = min(int(300 * 300 * 65534 / 65535), 65535)
    merged = sdata2.images["im"].sel(c="prod_ch").compute()
    assert (merged == expected).all()


def test_merge_channels_creates_segmentation_image():
    arr = np.zeros((3, 8, 8), dtype=np.uint16)
    arr[0] = 10  # DNA
    arr[1] = 20  # Membrane
    arr[2] = 30  # PanCK
    da = xr.DataArray(arr, dims=["c", "y", "x"])
    da.attrs["custom_source_attr"] = "preserved"
    im = Image2DModel.parse(
        da,
        c_coords=["DNA", "Membrane", "PanCK"],
        scale_factors=[2, 2],
        transformations={"global": Identity()},
    )
    sdata = SpatialData(images={"stitched_image": im})

    ctx = {
        "args": {
            "image_key": "stitched_image",
            "output_image_key": "segmentation_image",
            "channel_groups": {
                "nuclear": ["DNA"],
                "membrane": ["Membrane", "PanCK"],
            },
            "method": "max",
        },
        "stage": "before_image_segmentation",
    }
    MergeChannelsOperation().validate(ctx, sdata)
    sdata2, report = MergeChannelsOperation().apply(sdata, ctx)

    assert "segmentation_image" in sdata2.images
    assert sdata2.attrs.get("cell_segmentation_image") == "segmentation_image"
    assert "stitched_image" in sdata2.images

    seg = sdata2.images["segmentation_image"]
    assert _is_multiscale_image(seg)
    assert list(seg["scale0"]["image"].coords["c"].values) == ["nuclear", "membrane"]
    assert list(seg.keys()) == list(im.keys())

    # nuclear copied exactly; membrane = max(Membrane, PanCK)
    scale0 = seg["scale0"]["image"].compute()
    assert (scale0.sel(c="nuclear") == 10).all()
    assert (scale0.sel(c="membrane") == 30).all()

    # Transformations preserved on the output image
    assert get_transformation(seg, get_all=True) == get_transformation(im, get_all=True)

    # Only the duplicate SpatialData transform attribute was removed; other attrs survive
    assert seg["scale0"]["image"].attrs.get("custom_source_attr") == "preserved"

    # Source image unchanged
    assert list(sdata2.images["stitched_image"]["scale0"]["image"].coords["c"].values) == [
        "DNA",
        "Membrane",
        "PanCK",
    ]


def test_merge_channels_single_channel_noop():
    arr = np.full((1, 4, 4), 100, dtype=np.uint16)
    da = xr.DataArray(arr, dims=["c", "y", "x"])
    im = Image2DModel.parse(da, c_coords=["a"], transformations={"global": Identity()})
    sdata = SpatialData(images={"im": im})

    ctx = {"args": {"image_key": "im", "channels": ["a"]}, "stage": "before_image_segmentation"}
    MergeChannelsOperation().validate(ctx, sdata)
    sdata2, _ = MergeChannelsOperation().apply(sdata, ctx)

    assert list(sdata2.images["im"].coords["c"].values) == ["a"]


# ---- filter cells ----------------------------------------------------------


def test_filter_cells_backup_and_predicate():
    sdata = SpatialData(shapes={"cellpose_boundaries": _shapes()})
    orig = sdata.shapes["cellpose_boundaries"]
    ctx = {
        "args": {"filters": [{"column": "area", "min": 3}]},
        "stage": "after_cellpose",
    }
    op = FilterCellsOperation()
    op.validate(ctx, sdata)
    sdata2, report = op.apply(sdata, ctx)

    assert "cellpose_boundaries_unfiltered" in sdata2.shapes
    backup = sdata2.shapes["cellpose_boundaries_unfiltered"]
    assert len(backup) == len(orig)
    assert list(backup.index) == list(orig.index)

    assert report["original_count"] == 3
    assert report["retained_count"] < 3
    assert report["removed_count"] > 0


def test_filter_cells_rejects_existing_backup():
    sdata = SpatialData(
        shapes={
            "cellpose_boundaries": _shapes(),
            "cellpose_boundaries_unfiltered": _shapes(),
        }
    )
    ctx = {"args": {"filters": [{"column": "area", "min": 3}]}, "stage": "after_cellpose"}
    with pytest.raises(OperationError):
        FilterCellsOperation().validate(ctx, sdata)


def test_filter_cells_rejects_all_removed():
    sdata = SpatialData(shapes={"cellpose_boundaries": _shapes()})
    ctx = {"args": {"filters": [{"column": "area", "min": 100}]}, "stage": "after_cellpose"}
    FilterCellsOperation().validate(ctx, sdata)
    with pytest.raises(OperationError):
        FilterCellsOperation().apply(sdata, ctx)

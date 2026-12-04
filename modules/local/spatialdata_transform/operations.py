"""Registry and operations for the generic SpatialData transformation framework."""

from __future__ import annotations

from typing import Any, NamedTuple

import dask.array as da
import numpy as np
import xarray as xr
from dask.base import is_dask_collection
from geopandas import GeoDataFrame
from scipy import ndimage
from skimage.morphology import disk, square, white_tophat
from skimage.restoration import rolling_ball
from spatialdata import SpatialData
from spatialdata.models import Image2DModel, ShapesModel, TableModel
from spatialdata.transformations import get_transformation


class OperationError(Exception):
    """Raised when an operation fails validation or execution."""


class Operation:
    """Base class for all SpatialData transformation operations.

    Subclasses must set ``name`` and implement ``apply``. They may override
    ``validate`` to perform operation-specific argument and element validation.
    """

    name: str = ""
    supported_stages: list[str] = []
    affected_element_types: list[str] = []

    def validate(self, context: dict[str, Any], sdata: SpatialData) -> None:
        """Validate the operation for the given context and SpatialData object.

        Raises:
            OperationError: if validation fails.
        """
        stage = context.get("stage")
        if self.supported_stages and stage not in self.supported_stages:
            raise OperationError(
                f"Operation '{self.name}' does not support stage '{stage}'. "
                f"Supported stages: {', '.join(self.supported_stages)}."
            )

    def apply(self, sdata: SpatialData, context: dict[str, Any]) -> tuple[SpatialData, dict[str, Any]]:
        """Apply the operation and return the updated SpatialData object and a report."""
        raise NotImplementedError


class NoopOperation(Operation):
    """Identity operation. Useful for testing framework wiring."""

    name = "noop"
    supported_stages = []
    affected_element_types = []

    def apply(self, sdata: SpatialData, context: dict[str, Any]) -> tuple[SpatialData, dict[str, Any]]:
        return sdata, {"message": "no operation performed"}


class AssertElementOperation(Operation):
    """Validate that a SpatialData element exists.

    This operation does not modify the object; it is intended for stage-wiring
    tests and for defensive checks inside user-defined operation chains.
    """

    name = "assert_element"
    supported_stages = []
    affected_element_types = ["images", "shapes", "points", "tables"]

    def validate(self, context: dict[str, Any], sdata: SpatialData) -> None:
        super().validate(context, sdata)
        args = context.get("args", {})
        element_type = args.get("element_type")
        element_key = args.get("element_key")

        if element_type not in self.affected_element_types:
            raise OperationError(
                f"assert_element requires element_type in {self.affected_element_types}, got '{element_type}'."
            )
        if not isinstance(element_key, str) or not element_key:
            raise OperationError("assert_element requires a non-empty string element_key.")

        collection = getattr(sdata, element_type)
        if element_key not in collection:
            raise OperationError(
                f"Missing required {element_type} element '{element_key}'. Available: {list(collection.keys())}."
            )

    def apply(self, sdata: SpatialData, context: dict[str, Any]) -> tuple[SpatialData, dict[str, Any]]:
        args = context.get("args", {})
        return sdata, {
            "element_type": args["element_type"],
            "element_key": args["element_key"],
            "found": True,
        }


class AddTestShapesOperation(Operation):
    """Add a minimal shapes element with one dummy polygon.

    This is a test-only operation that mutates the SpatialData object in a
    detectable but non-destructive way, allowing tests to verify that a
    transform output is consumed by downstream modules.
    """

    name = "add_test_shapes"
    supported_stages = []
    affected_element_types = ["shapes"]

    def validate(self, context: dict[str, Any], sdata: SpatialData) -> None:
        super().validate(context, sdata)
        args = context.get("args", {})
        shapes_key = args.get("shapes_key")
        if not isinstance(shapes_key, str) or not shapes_key:
            raise OperationError("add_test_shapes requires a non-empty string shapes_key.")
        if shapes_key in sdata.shapes:
            raise OperationError(f"Shapes key '{shapes_key}' already exists.")

    def apply(self, sdata: SpatialData, context: dict[str, Any]) -> tuple[SpatialData, dict[str, Any]]:
        args = context.get("args", {})
        shapes_key = args["shapes_key"]
        from shapely.geometry import Polygon

        gdf = GeoDataFrame({"geometry": [Polygon([(0, 0), (1, 0), (1, 1), (0, 1)])]})
        sdata.shapes[shapes_key] = ShapesModel.parse(gdf)
        return sdata, {"shapes_key": shapes_key}


# ---------------------------------------------------------------------------
# Specific SpatialData operations introduced in Part 2.
# ---------------------------------------------------------------------------


def _require_arg(args: dict[str, Any], name: str, types: tuple[type, ...] | type) -> Any:
    """Return an argument or raise a diagnostic OperationError."""
    if name not in args:
        raise OperationError(f"Missing required argument '{name}'.")
    value = args[name]
    if not isinstance(value, types):
        raise OperationError(f"Argument '{name}' must be a {types}, got {type(value).__name__}.")
    return value


# ---- image helpers ---------------------------------------------------------


_UINT16_MAX = int(np.iinfo(np.uint16).max)
_UINT16_SCALE = (_UINT16_MAX - 1) / _UINT16_MAX


def _is_multiscale_image(image: xr.DataArray | Any) -> bool:
    """Return True if the image element is a multiscale (DataTree) image."""
    return hasattr(image, "children") and hasattr(image, "groups")


def _get_scale_arrays(image: Any) -> list[tuple[str, xr.DataArray]]:
    """Yield (scale_name, image_dataarray) pairs for a SpatialData image."""
    if isinstance(image, xr.DataArray):
        return [("image", image)]

    if _is_multiscale_image(image):
        result: list[tuple[str, xr.DataArray]] = []
        for scale_name in image.keys():
            node = image[scale_name]
            if "image" not in node:
                raise OperationError(f"Multiscale node '{scale_name}' has no 'image' data variable.")
            result.append((scale_name, node["image"]))
        return result

    raise OperationError(f"Unsupported image type: {type(image).__name__}.")


def _set_scale_array(image: Any, scale_name: str, new_da: xr.DataArray) -> None:
    """Assign a corrected DataArray back to the image element."""
    if isinstance(image, xr.DataArray):
        return

    image[scale_name]["image"] = new_da


def _image_element_after_update(
    sdata: SpatialData,
    image_key: str,
    updated_image: xr.DataArray | Any,
) -> None:
    """Replace an image element while keeping its SpatialData key."""
    sdata.images[image_key] = updated_image


def _channel_dataarray(da: xr.DataArray, channel: Any) -> xr.DataArray:
    """Select a single channel and verify that the selection is unambiguous."""
    if "c" not in da.dims:
        raise OperationError(f"Image has no channel dimension ('c'); dims are {list(da.dims)}.")

    c_coord = da.coords.get("c")
    if c_coord is None:
        raise OperationError("Image channel dimension has no coordinate labels.")

    available = list(c_coord.values)
    if channel not in available:
        raise OperationError(
            f"Channel '{channel}' not found in image. Available channels: {available}."
        )

    if list(available).count(channel) > 1:
        raise OperationError(f"Channel label '{channel}' is ambiguous (duplicated in coordinate).")

    return da.sel(c=channel)


def _to_float_or_none(value: Any) -> float | None:
    """Convert a scalar to a finite float, returning None on failure.

    Non-finite values are reported as None so that manifests always remain
    strictly valid JSON.
    """
    try:
        as_float = float(value)
    except Exception:
        return None
    return as_float if np.isfinite(as_float) else None


def _batched_channel_stats(channel_das: list[xr.DataArray]) -> list[dict[str, Any]]:
    """Compute min/max/mean per channel with a single Dask graph evaluation.

    Computing each scalar separately would re-evaluate expensive lazy
    correction graphs; batching keeps that to one computation per call.
    """
    stats: list[dict[str, Any]] = [{} for _ in channel_das]
    lazy_values: list[Any] = []
    lazy_slots: list[tuple[int, str]] = []
    for index, channel_da in enumerate(channel_das):
        data = channel_da.data
        for stat_name in ("min", "max", "mean"):
            value = getattr(data, stat_name)()
            if is_dask_collection(value):
                lazy_values.append(value)
                lazy_slots.append((index, stat_name))
            else:
                stats[index][stat_name] = _to_float_or_none(value)
    if lazy_values:
        computed = da.compute(*lazy_values)
        for (index, stat_name), value in zip(lazy_slots, computed):
            stats[index][stat_name] = _to_float_or_none(value)
    return stats


def _clip_cast(array: xr.DataArray, dtype: np.dtype[Any]) -> xr.DataArray:
    """Clip to the target dtype range and cast without wraparound."""
    if np.issubdtype(dtype, np.integer):
        info = np.iinfo(dtype)
        clipped = array.clip(info.min, info.max)
    elif np.issubdtype(dtype, np.floating):
        clipped = array
    else:
        raise OperationError(f"Unsupported target dtype for background correction: {dtype}.")
    return clipped.astype(dtype)


def _gaussian_smooth(arr: np.ndarray | da.Array, sigma: float) -> np.ndarray | da.Array:
    """Gaussian-filter a floating-point array over its (spatial) axes.

    Dask arrays use ``dask_image.ndfilters.gaussian_filter``; NumPy arrays use
    ``scipy.ndimage.gaussian_filter``. Axes smaller than the Dask halo fall back
    to an explicit, per-axis-clamped overlap around the same SciPy filter.
    """
    if is_dask_collection(arr):
        import dask_image.ndfilters as dask_ndfilters

        truncate = 4.0
        halo = int(np.ceil(sigma * truncate))
        if any(size <= halo for size in arr.shape):
            radius = int(truncate * sigma + 0.5)
            depth = {axis: min(radius, arr.shape[axis]) for axis in range(arr.ndim)}
            return arr.map_overlap(
                lambda block: ndimage.gaussian_filter(block, sigma=sigma),
                depth=depth,
                boundary="none",
                trim=True,
            )
        return dask_ndfilters.gaussian_filter(arr, sigma)
    return ndimage.gaussian_filter(np.asarray(arr), sigma=sigma)


def _ensure_overlap_safe_chunks(arr: da.Array, min_size: int) -> da.Array:
    """Merge spatial chunks that are smaller than a ``map_overlap`` halo.

    Current Dask versions concatenate neighboring chunks to fill oversized
    halos correctly, but merging keeps the overlap machinery robust against
    chunk/halo mismatches and avoids deep block-concatenation graphs. Axes
    smaller than ``min_size`` become a single chunk; the per-axis clamped
    overlap depth then covers the whole axis.
    """
    if min_size <= 0:
        return arr

    merged_chunks: list[tuple[int, ...]] = []
    changed = False
    for axis_chunks in arr.chunks:
        if all(size >= min_size for size in axis_chunks):
            merged_chunks.append(axis_chunks)
            continue
        groups: list[int] = []
        current = 0
        for size in axis_chunks:
            current += size
            if current >= min_size:
                groups.append(current)
                current = 0
        if current > 0:
            if groups:
                groups[-1] += current
            else:
                groups.append(current)
        merged_chunks.append(tuple(groups))
        changed = True

    if not changed:
        return arr
    return arr.rechunk(tuple(merged_chunks))


def _apply_dask_or_numpy(
    arr: np.ndarray | da.Array,
    func: Any,
    depth: int = 0,
    **kwargs: Any,
) -> np.ndarray | da.Array:
    """Apply ``func`` lazily with map_overlap for dask arrays, or directly for numpy.

    Dask overlap depths are clamped per axis so that halos larger than a spatial
    axis do not fail, and chunks smaller than the halo are merged first. The
    result is rechunked back to the input chunking for aligned downstream
    arithmetic.
    """
    if is_dask_collection(arr):
        if depth:
            safe_arr = _ensure_overlap_safe_chunks(arr, int(depth))
            depth_dict = {axis: min(int(depth), safe_arr.shape[axis]) for axis in range(safe_arr.ndim)}
            overlapped = safe_arr.map_overlap(
                func,
                depth=depth_dict,
                boundary="reflect",
                trim=True,
                **kwargs,
            )
            return overlapped.rechunk(arr.chunks)
        return arr.map_blocks(func, **kwargs)
    return func(arr, **kwargs)


def _rolling_ball_subtract(
    working: np.ndarray | da.Array,
    radius: int,
    pre_smooth_sigma: float | None,
) -> np.ndarray | da.Array:
    """Subtract a rolling-ball background from the original working pixels.

    With ``pre_smooth_sigma``, the background is estimated from a Gaussian
    pre-smoothed *copy* of the working array (a separate lazy/global filtering
    step, never inside the rolling-ball blocks), but it is always subtracted
    from the original, unsmoothed pixels. The scikit-image default ball kernel
    is used; this is not the Fiji sliding-paraboloid variant.
    """
    smoothed = working
    if pre_smooth_sigma is not None:
        smoothed = _gaussian_smooth(working, float(pre_smooth_sigma))

    def _background(block: np.ndarray, radius: int = radius) -> np.ndarray:
        return rolling_ball(block, radius=radius)

    if is_dask_collection(smoothed):
        safe_smoothed = _ensure_overlap_safe_chunks(smoothed, radius)
        depth = {axis: min(radius, safe_smoothed.shape[axis]) for axis in range(safe_smoothed.ndim)}
        if any(overlap > 0 for overlap in depth.values()):
            background = safe_smoothed.map_overlap(
                _background,
                depth=depth,
                boundary="reflect",
                trim=True,
            )
        else:
            background = safe_smoothed.map_blocks(_background)
        background = background.rechunk(working.chunks)
    else:
        background = rolling_ball(np.asarray(smoothed), radius=radius)

    return working - background


def _background_correct_channel(
    channel_da: xr.DataArray,
    method: str,
    kwargs: dict[str, Any],
    pre_smooth_sigma: float | None = None,
) -> xr.DataArray:
    """Apply a background-correction method to a single-channel DataArray.

    All filtering and arithmetic happen on a ``float64`` working copy of the
    input pixels, so unsigned integer subtraction can never wrap around. The
    result is clipped/cast back to the input dtype exactly once, and preserves
    the input channel's dimensions, coordinates, and attributes.
    """
    in_dtype = channel_da.dtype
    if not np.issubdtype(in_dtype, np.number):
        raise OperationError(f"Background correction requires numeric data, got dtype {in_dtype}.")

    if pre_smooth_sigma is not None and method != "rolling_ball":
        raise OperationError("pre_smooth_sigma is only supported with method 'rolling_ball'.")

    # Floating-point working copy: never subtract from unsigned integers directly.
    working = channel_da.data.astype(np.float64)

    if method == "subtract_constant":
        value = float(kwargs["value"])
        corrected = working - value

    elif method == "divide":
        value = float(kwargs["value"])
        if value == 0:
            raise OperationError("divide background correction requires a non-zero divisor.")
        corrected = working / value

    elif method == "gaussian":
        sigma = kwargs["sigma"]
        try:
            sigma = float(sigma)
        except Exception as exc:
            raise OperationError(f"Invalid sigma '{kwargs['sigma']}' for gaussian background correction.") from exc
        if sigma <= 0:
            raise OperationError("gaussian background correction requires sigma > 0.")
        try:
            background = _gaussian_smooth(working, sigma)
        except Exception as exc:
            raise OperationError(f"Failed to apply gaussian background correction: {exc}") from exc
        corrected = working - background

    elif method == "rolling_ball":
        radius = kwargs["radius"]
        if not isinstance(radius, int) or isinstance(radius, bool) or radius < 0:
            raise OperationError("rolling_ball background correction requires an integer radius >= 0.")
        try:
            corrected = _rolling_ball_subtract(working, radius, pre_smooth_sigma)
        except OperationError:
            raise
        except Exception as exc:
            raise OperationError(f"Failed to apply rolling_ball background correction: {exc}") from exc

    elif method == "tophat":
        radius = kwargs["radius"]
        selem_name = kwargs.get("selem", "disk")
        if not isinstance(radius, int) or isinstance(radius, bool) or radius < 0:
            raise OperationError("tophat background correction requires an integer radius >= 0.")
        if selem_name == "disk":
            footprint = disk(radius)
        elif selem_name == "square":
            footprint = square(2 * radius + 1)
        else:
            raise OperationError(f"Unsupported tophat structuring element '{selem_name}'; use 'disk' or 'square'.")

        def _th(block: np.ndarray, footprint: np.ndarray = footprint) -> np.ndarray:
            return white_tophat(block, footprint=footprint)

        try:
            corrected = _apply_dask_or_numpy(working, _th, depth=radius)
        except OperationError:
            raise
        except Exception as exc:
            raise OperationError(f"Failed to apply tophat background correction: {exc}") from exc

    else:
        raise OperationError(
            f"Unknown background-correction method '{method}'. "
            f"Supported methods: subtract_constant, divide, gaussian, rolling_ball, tophat."
        )

    corrected_da = _clip_cast(
        xr.DataArray(corrected, dims=channel_da.dims, coords=channel_da.coords), in_dtype
    )
    corrected_da.attrs.update(channel_da.attrs)
    return corrected_da


def _selected_channels(args: dict[str, Any]) -> list[str]:
    """Resolve the exactly-one-of ``channel``/``channels`` selector to an ordered list."""
    has_channel = "channel" in args
    has_channels = "channels" in args

    if has_channel and has_channels:
        raise OperationError("Provide either 'channel' or 'channels', not both.")
    if not has_channel and not has_channels:
        raise OperationError("Provide one of 'channel' (single channel) or 'channels' (ordered list).")

    if has_channel:
        channel = args["channel"]
        if not isinstance(channel, str) or not channel:
            raise OperationError("channel must be a non-empty string.")
        return [channel]

    channels = args["channels"]
    if not isinstance(channels, list) or not channels:
        raise OperationError("channels must be a non-empty ordered list of channel labels.")
    if not all(isinstance(channel, str) and channel for channel in channels):
        raise OperationError("All entries in 'channels' must be non-empty strings.")
    if len(channels) != len(set(channels)):
        raise OperationError(f"Duplicate channel labels in 'channels': {channels}.")
    return list(channels)


def _require_non_boolean_number(args: dict[str, Any], name: str) -> Any:
    """Require a non-Boolean number; bool is an int subclass and must be rejected."""
    if isinstance(args.get(name), bool):
        raise OperationError(f"Argument '{name}' must be a number, not a boolean.")
    return args[name]


def _validate_pre_smooth_sigma(args: dict[str, Any], method: str) -> float | None:
    """Validate the optional rolling-ball pre-smoothing sigma; None means no pre-smoothing."""
    if "pre_smooth_sigma" not in args or args["pre_smooth_sigma"] is None:
        return None
    if method != "rolling_ball":
        raise OperationError("pre_smooth_sigma is only supported with method 'rolling_ball'.")
    sigma = args["pre_smooth_sigma"]
    if isinstance(sigma, bool) or not isinstance(sigma, (int, float)):
        raise OperationError(
            f"pre_smooth_sigma must be a finite number greater than zero, got '{sigma}'."
        )
    sigma = float(sigma)
    if not np.isfinite(sigma) or sigma <= 0:
        raise OperationError(f"pre_smooth_sigma must be a finite number greater than zero, got '{sigma}'.")
    return sigma


def _validate_output_image_key_unused(sdata: SpatialData, output_image_key: str) -> None:
    """Reject output keys already used by any existing SpatialData element."""
    collisions: list[str] = []
    for collection_name in ("images", "labels", "shapes", "points", "tables"):
        collection = getattr(sdata, collection_name, None)
        if collection is None:
            continue
        try:
            keys = list(collection.keys())
        except Exception:
            continue
        if output_image_key in keys:
            collisions.append(collection_name)
    if collisions:
        raise OperationError(
            f"Output image key '{output_image_key}' already exists as an element of type: "
            f"{', '.join(collisions)}."
        )


def _require_cyx_dataarray(da_arr: xr.DataArray, image_key: str, scale_name: str) -> None:
    """Require the SpatialData Image2D dimension contract (c, y, x)."""
    if tuple(da_arr.dims) != ("c", "y", "x"):
        raise OperationError(
            f"Image '{image_key}' scale '{scale_name}' must have dims ('c', 'y', 'x'), "
            f"got {tuple(da_arr.dims)}."
        )


class _PyramidContract(NamedTuple):
    """Validated source image pyramid contract for full-resolution correction."""

    fullres: xr.DataArray
    scale_names: list[str] | None  # None for single-scale images
    level_shapes: list[tuple[int, int]]
    scale_factors: list[int] | None  # None for single-scale images


def _validated_pyramid(image: Any, image_key: str) -> _PyramidContract:
    """Select the full resolution explicitly and validate the source pyramid.

    The full resolution is the DataArray itself for single-scale images and the
    ``scale0`` node for multiscale images (never incidental mapping order).
    Scale factors are inferred with SpatialData's actual downsampling shape
    rule (floor division, trimmed on the right); ambiguous, anisotropic,
    non-contiguous, or otherwise unsupported pyramids are rejected explicitly.
    """
    if isinstance(image, xr.DataArray):
        _require_cyx_dataarray(image, image_key, "image")
        return _PyramidContract(
            fullres=image,
            scale_names=None,
            level_shapes=[(image.sizes["y"], image.sizes["x"])],
            scale_factors=None,
        )

    if not _is_multiscale_image(image):
        raise OperationError(
            f"Unsupported image type for '{image_key}': {type(image).__name__}."
        )

    def _scale_index(name: str) -> int | None:
        try:
            return int(name.removeprefix("scale"))
        except ValueError:
            return None

    scale_names = list(image.keys())
    if any(_scale_index(name) is None for name in scale_names):
        raise OperationError(
            f"Image '{image_key}' has unsupported multiscale scale names {scale_names}; "
            "expected 'scale0', 'scale1', ..."
        )
    scale_names = sorted(scale_names, key=lambda name: _scale_index(name) or 0)
    expected_names = [f"scale{index}" for index in range(len(scale_names))]
    if scale_names != expected_names:
        raise OperationError(
            f"Image '{image_key}' has unsupported multiscale scale names {scale_names}; "
            f"expected contiguous {expected_names}."
        )

    level_das: list[xr.DataArray] = []
    for scale_name in scale_names:
        node = image[scale_name]
        if "image" not in node:
            raise OperationError(f"Multiscale node '{scale_name}' has no 'image' data variable.")
        level_da = node["image"]
        _require_cyx_dataarray(level_da, image_key, scale_name)
        level_das.append(level_da)

    level_shapes = [(level.sizes["y"], level.sizes["x"]) for level in level_das]

    for index in range(len(level_shapes) - 1):
        previous_shape, next_shape = level_shapes[index], level_shapes[index + 1]
        if not (next_shape[0] < previous_shape[0] and next_shape[1] < previous_shape[1]):
            raise OperationError(
                f"Image '{image_key}' pyramid shapes must strictly decrease, but "
                f"'{scale_names[index + 1]}' shape {next_shape} is not smaller than "
                f"'{scale_names[index]}' shape {previous_shape}."
            )

    scale_factors: list[int] = []
    for index in range(len(level_shapes) - 1):
        previous_shape, next_shape = level_shapes[index], level_shapes[index + 1]
        axis_factors: list[int] = []
        for axis_name, previous_size, next_size in zip(
            ("y", "x"), previous_shape, next_shape
        ):
            candidates = [
                factor for factor in range(2, previous_size + 1) if previous_size // factor == next_size
            ]
            if not candidates:
                raise OperationError(
                    f"Image '{image_key}' has an unsupported pyramid: no integer scale factor "
                    f"maps size {previous_size} to {next_size} (axis '{axis_name}' between "
                    f"'{scale_names[index]}' and '{scale_names[index + 1]}')."
                )
            if len(candidates) > 1:
                raise OperationError(
                    f"Image '{image_key}' has an ambiguous pyramid: scale factors {candidates} "
                    f"all map size {previous_size} to {next_size} (axis '{axis_name}' between "
                    f"'{scale_names[index]}' and '{scale_names[index + 1]}')."
                )
            axis_factors.append(candidates[0])
        if axis_factors[0] != axis_factors[1]:
            raise OperationError(
                f"Image '{image_key}' has an anisotropic scale factor between "
                f"'{scale_names[index]}' and '{scale_names[index + 1]}': "
                f"{axis_factors[0]} (y) vs {axis_factors[1]} (x)."
            )
        scale_factors.append(axis_factors[0])

    # Downscaling the full resolution with the inferred factors reproduces the
    # source level shapes by construction of the candidate search above; the
    # resulting output shapes are verified against the regenerated image in
    # _verify_output_pyramid after parsing.
    return _PyramidContract(
        fullres=level_das[0],
        scale_names=scale_names,
        level_shapes=level_shapes,
        scale_factors=scale_factors,
    )


def _verify_output_pyramid(
    new_image: Any,
    output_image_key: str,
    pyramid: _PyramidContract,
) -> None:
    """Check that the regenerated image satisfies the validated source pyramid contract."""
    if pyramid.scale_names is None:
        if not isinstance(new_image, xr.DataArray):
            raise OperationError(
                f"Expected a single-scale image for '{output_image_key}', "
                f"got {type(new_image).__name__}."
            )
        out_shape = (new_image.sizes["y"], new_image.sizes["x"])
        if out_shape != pyramid.level_shapes[0]:
            raise OperationError(
                f"Corrected image '{output_image_key}' has shape {out_shape}, expected "
                f"{pyramid.level_shapes[0]}."
            )
        return

    if not _is_multiscale_image(new_image):
        raise OperationError(
            f"Expected a multiscale image for '{output_image_key}', got {type(new_image).__name__}."
        )
    out_names = list(new_image.keys())
    if out_names != pyramid.scale_names:
        raise OperationError(
            f"Regenerated image '{output_image_key}' scale names {out_names} do not match "
            f"the source pyramid {pyramid.scale_names}."
        )
    for scale_name, expected_shape in zip(pyramid.scale_names, pyramid.level_shapes):
        node = new_image[scale_name]
        if "image" not in node:
            raise OperationError(f"Multiscale node '{scale_name}' has no 'image' data variable.")
        out_shape = (node["image"].sizes["y"], node["image"].sizes["x"])
        if out_shape != expected_shape:
            raise OperationError(
                f"Regenerated image '{output_image_key}' scale '{scale_name}' has shape "
                f"{out_shape}, expected {expected_shape}."
            )


class BackgroundCorrectionOperation(Operation):
    """Full-resolution background correction producing a new segmentation image.

    The operation never modifies the source image. One channel or an ordered
    list of channels is corrected at the source image's full resolution with a
    single shared method and parameter set; every unselected full-resolution
    channel is copied unchanged, and the output pyramid is regenerated from the
    corrected full-resolution pixels with the validated source-derived scale
    factors. The result is stored under ``output_image_key`` and registered as
    the ``cell_segmentation_image``.

    Required arguments:

    - ``image_key``: source image element.
    - ``output_image_key``: non-empty key for the new image; must differ from
      ``image_key`` and be unused by any existing SpatialData element.
    - ``method``: one of the supported methods below.
    - exactly one of ``channel`` (single non-empty label) or ``channels``
      (non-empty ordered list of unique non-empty labels).

    Supported methods and their required parameters:

    - ``subtract_constant``: ``value`` (number).
    - ``divide``: ``value`` (number, non-zero).
    - ``gaussian``: ``sigma`` (number > 0).
    - ``rolling_ball``: ``radius`` (integer >= 0), optional ``pre_smooth_sigma``
      (finite number > 0): Gaussian-pre-smooth a copy used only for background
      estimation. The saved foreground pixels always come from the original,
      unsmoothed image.
    - ``tophat``: ``radius`` (integer >= 0), optional ``selem`` (`disk` or
      `square`, default `disk`).

    All arithmetic happens in ``float64``; the output is clipped/cast back to
    the source dtype once, so unsigned images cannot wrap around. The
    rolling-ball implementation uses the scikit-image default kernel; it is not
    equivalent to Fiji's sliding-paraboloid algorithm.
    """

    name = "background_correction"
    supported_stages = ["before_image_segmentation"]
    affected_element_types = ["images"]

    _METHODS = {"subtract_constant", "divide", "gaussian", "rolling_ball", "tophat"}
    _NON_METHOD_ARGS = (
        "image_key",
        "output_image_key",
        "channel",
        "channels",
        "method",
        "pre_smooth_sigma",
    )

    def validate(self, context: dict[str, Any], sdata: SpatialData) -> None:
        super().validate(context, sdata)
        args = context.get("args", {})

        image_key = _require_arg(args, "image_key", str)
        if not image_key:
            raise OperationError("image_key must be a non-empty string.")
        output_image_key = _require_arg(args, "output_image_key", str)
        if not output_image_key:
            raise OperationError("output_image_key must be a non-empty string.")
        method = _require_arg(args, "method", str)

        if method not in self._METHODS:
            raise OperationError(
                f"Unknown background-correction method '{method}'. "
                f"Supported methods: {', '.join(sorted(self._METHODS))}."
            )

        if image_key == output_image_key:
            raise OperationError("output_image_key must differ from image_key.")
        _validate_output_image_key_unused(sdata, output_image_key)

        selected_channels = _selected_channels(args)
        _validate_pre_smooth_sigma(args, method)

        if image_key not in sdata.images:
            raise OperationError(
                f"Image '{image_key}' not found. Available images: {list(sdata.images.keys())}."
            )

        image = sdata.images[image_key]
        try:
            pyramid = _validated_pyramid(image, image_key)
        except OperationError:
            raise
        except Exception as exc:
            raise OperationError(f"Could not inspect image '{image_key}': {exc}") from exc

        if not np.issubdtype(pyramid.fullres.dtype, np.number):
            raise OperationError(
                f"Image '{image_key}' full resolution has non-numeric dtype {pyramid.fullres.dtype}."
            )

        for channel in selected_channels:
            try:
                _channel_dataarray(pyramid.fullres, channel)
            except OperationError as exc:
                raise OperationError(
                    f"Image '{image_key}' full resolution does not have a unique channel '{channel}'."
                ) from exc

        if method == "subtract_constant":
            _require_non_boolean_number(args, "value")
            _require_arg(args, "value", (int, float))
        elif method == "divide":
            _require_non_boolean_number(args, "value")
            _require_arg(args, "value", (int, float))
            if args["value"] == 0:
                raise OperationError("divide method requires a non-zero value.")
        elif method == "gaussian":
            _require_non_boolean_number(args, "sigma")
            _require_arg(args, "sigma", (int, float))
            if args["sigma"] <= 0:
                raise OperationError("gaussian method requires sigma > 0.")
        elif method == "rolling_ball":
            _require_non_boolean_number(args, "radius")
            _require_arg(args, "radius", int)
            if args["radius"] < 0:
                raise OperationError("rolling_ball method requires radius >= 0.")
        elif method == "tophat":
            _require_non_boolean_number(args, "radius")
            _require_arg(args, "radius", int)
            if args["radius"] < 0:
                raise OperationError("tophat method requires radius >= 0.")
            if "selem" in args and args["selem"] not in ("disk", "square"):
                raise OperationError("tophat selem must be 'disk' or 'square'.")

    def apply(self, sdata: SpatialData, context: dict[str, Any]) -> tuple[SpatialData, dict[str, Any]]:
        args = context.get("args", {})
        image_key = args["image_key"]
        output_image_key = args["output_image_key"]
        method = args["method"]
        selected_channels = _selected_channels(args)
        pre_smooth_sigma = _validate_pre_smooth_sigma(args, method)
        method_kwargs = {k: v for k, v in args.items() if k not in self._NON_METHOD_ARGS}

        # Defense in depth for direct calls that bypass validate(): refuse to
        # overwrite an existing element under the output key.
        _validate_output_image_key_unused(sdata, output_image_key)

        image = sdata.images[image_key]
        pyramid = _validated_pyramid(image, image_key)
        fullres = pyramid.fullres

        before_stats = _batched_channel_stats([fullres.sel(c=channel) for channel in selected_channels])

        # Build the corrected full resolution from per-channel parts: selected
        # channels are corrected, unselected channels are copied unchanged, and
        # the source channel order is preserved.
        corrected_parts: list[xr.DataArray] = []
        for label in fullres.coords["c"].values:
            channel_da = fullres.sel(c=label)
            if label in selected_channels:
                channel_da = _background_correct_channel(
                    channel_da, method, method_kwargs, pre_smooth_sigma
                )
            corrected_parts.append(channel_da.drop_vars("c").expand_dims(c=[label]))
        corrected_fullres = xr.concat(corrected_parts, dim="c")
        corrected_fullres.attrs = {k: v for k, v in fullres.attrs.items() if k != "transform"}
        corrected_fullres.name = fullres.name

        # Read transformations directly and propagate them; a failure to read
        # them is never silently converted to an identity transformation.
        transformations = get_transformation(image, get_all=True)

        new_image = Image2DModel.parse(
            corrected_fullres,
            c_coords=list(corrected_fullres.coords["c"].values),
            scale_factors=pyramid.scale_factors,
            transformations=transformations,
        )
        _verify_output_pyramid(new_image, output_image_key, pyramid)

        sdata.images[output_image_key] = new_image
        sdata.attrs[_SOPA_CELL_SEGMENTATION_ATTR] = output_image_key

        new_fullres = new_image if isinstance(new_image, xr.DataArray) else new_image["scale0"]["image"]
        after_stats = _batched_channel_stats([new_fullres.sel(c=channel) for channel in selected_channels])

        return sdata, {
            "image_key": image_key,
            "output_image_key": output_image_key,
            "channels": selected_channels,
            "method": method,
            "method_args": method_kwargs,
            "pre_smooth_sigma": pre_smooth_sigma,
            "fullres_scale": pyramid.scale_names[0] if pyramid.scale_names is not None else None,
            "scale_factors": pyramid.scale_factors,
            "input_dtype": str(fullres.dtype),
            "output_dtype": str(new_fullres.dtype),
            "before_stats": dict(zip(selected_channels, before_stats)),
            "after_stats": dict(zip(selected_channels, after_stats)),
        }


# ---- merge channels --------------------------------------------------------


_SOPA_CELL_SEGMENTATION_ATTR = "cell_segmentation_image"


def _to_uint16(array: xr.DataArray) -> xr.DataArray:
    """Convert an array to uint16 using the WEHI SODA Hub reference scaling rule."""
    max_value = float(array.max())
    if max_value > _UINT16_MAX:
        scaled = (array * _UINT16_SCALE).clip(0, _UINT16_MAX)
        return scaled.astype(np.uint16)
    return array.astype(np.uint16)


def _get_image_scale_factors(image: Any) -> list[int] | None:
    """Infer the Image2DModel scale factors from an existing multiscale image."""
    if not _is_multiscale_image(image):
        return None

    scale_names = sorted(image.keys(), key=lambda name: int(name.replace("scale", "")))
    factors: list[int] = []
    for prev_name, next_name in zip(scale_names[:-1], scale_names[1:]):
        prev_da = image[prev_name]["image"]
        next_da = image[next_name]["image"]
        factor_y = prev_da.sizes["y"] // next_da.sizes["y"]
        factor_x = prev_da.sizes["x"] // next_da.sizes["x"]
        if factor_y != factor_x:
            raise OperationError(
                f"Non-square scale factor between '{prev_name}' and '{next_name}': {factor_y}x{factor_x}."
            )
        factors.append(factor_y)
    return factors


def _get_image_transformations(image: Any) -> dict[str, Any] | None:
    """Return the coordinate transformations attached to a SpatialData image element."""
    try:
        return get_transformation(image, get_all=True)
    except Exception:
        return None


def _merge_channel_group(
    da: xr.DataArray,
    source_channels: list[str],
    output_channel: str,
    method: str,
) -> xr.DataArray:
    """Create one output channel from one or more source channels.

    Single-source channels are copied exactly (with the output channel label).
    Multi-source channels are merged with the selected method.
    """
    if len(source_channels) == 1:
        merged = da.sel(c=source_channels[0])
    else:
        selected = da.sel(c=source_channels)
        if method == "max":
            merged = selected.max(dim="c")
        elif method == "prod":
            merged = selected.astype(np.uint64).prod(dim="c")
            merged = _to_uint16(merged)
        else:
            raise OperationError(f"Unknown merge_channels method '{method}'; use 'max' or 'prod'.")

    return merged.expand_dims(c=[output_channel])


def _merge_channels_single_scale(
    da: xr.DataArray,
    channels: list[str],
    output_channel: str,
    method: str,
) -> xr.DataArray:
    """Append a combined channel to a single-scale image DataArray (legacy mode)."""
    if len(channels) == 1:
        return da

    selected = da.sel(c=channels)

    if method == "max":
        combined = selected.max(dim="c")
    elif method == "prod":
        combined = selected.astype(np.uint64).prod(dim="c")
    else:
        raise OperationError(f"Unknown merge_channels method '{method}'; use 'max' or 'prod'.")

    combined_uint16 = _to_uint16(combined)
    combined_da = combined_uint16.expand_dims(c=[output_channel])

    new_da = xr.concat([da, combined_da], dim="c")
    new_da.attrs.update(da.attrs)
    new_da.name = da.name
    return new_da


class MergeChannelsOperation(Operation):
    """Combine selected image channels into an additional channel or a new image.

    Two modes are supported:

    1. Legacy append mode (default): merge one group of channels and append the
       result to the source image. The source image is modified in place.
    2. Segmentation-image mode: create a separate multiscale image containing
       one or more channel groups. The source image is left unchanged, and the
       new image is registered as the cell segmentation image.

    The channel-group syntax is a mapping from output channel name to an ordered
    list of source channels. Single-source groups are copied exactly;
    multi-source groups are merged with the selected method.

    Supported methods:

    - ``max``: pixel-wise maximum over the selected channels.
    - ``prod``: pixel-wise product over the selected channels, computed in
      ``uint64`` and converted back to ``uint16`` with the reference scaling
      rule.
    """

    name = "merge_channels"
    supported_stages = ["before_image_segmentation"]
    affected_element_types = ["images"]

    def validate(self, context: dict[str, Any], sdata: SpatialData) -> None:
        super().validate(context, sdata)
        args = context.get("args", {})

        image_key = _require_arg(args, "image_key", str)
        output_image_key = args.get("output_image_key")
        channel_groups = args.get("channel_groups")
        channels = args.get("channels")
        output_channel = args.get("output_channel", "combined_membrane")
        method = args.get("method", "max")

        if output_image_key is not None:
            if not isinstance(output_image_key, str) or not output_image_key:
                raise OperationError("output_image_key must be a non-empty string.")
            if image_key == output_image_key:
                raise OperationError("output_image_key must differ from image_key.")
            if output_image_key in sdata.images:
                raise OperationError(f"Image '{output_image_key}' already exists.")

            channel_groups = _require_arg(args, "channel_groups", dict)
            if not channel_groups:
                raise OperationError("channel_groups must contain at least one group.")
            for output_ch, source_channels in channel_groups.items():
                if not isinstance(output_ch, str) or not output_ch:
                    raise OperationError("All channel_groups keys must be non-empty strings.")
                if not isinstance(source_channels, list) or not source_channels:
                    raise OperationError(f"Channel group '{output_ch}' must contain at least one source channel.")
                if not all(isinstance(ch, str) and ch for ch in source_channels):
                    raise OperationError(f"All source channels in group '{output_ch}' must be non-empty strings.")
                if len(source_channels) != len(set(source_channels)):
                    raise OperationError(f"Duplicate source channels in group '{output_ch}': {source_channels}.")

        elif channels is not None:
            if not isinstance(channels, list) or not channels:
                raise OperationError("merge_channels requires at least one channel.")
            if not all(isinstance(ch, str) and ch for ch in channels):
                raise OperationError("All entries in 'channels' must be non-empty strings.")
            if len(channels) != len(set(channels)):
                raise OperationError(f"Duplicate channel selections are not allowed: {channels}.")
            if not isinstance(output_channel, str) or not output_channel:
                raise OperationError("output_channel must be a non-empty string.")

        else:
            raise OperationError("Provide either 'channels' (legacy mode) or 'channel_groups' (segmentation-image mode).")

        if method not in ("max", "prod"):
            raise OperationError(f"merge_channels method must be 'max' or 'prod', got '{method}'.")

        if image_key not in sdata.images:
            raise OperationError(
                f"Image '{image_key}' not found. Available images: {list(sdata.images.keys())}."
            )

        image = sdata.images[image_key]
        scale_arrays = _get_scale_arrays(image)

        source_channels_to_check = (
            [ch for group in channel_groups.values() for ch in group]
            if channel_groups is not None
            else channels
        )

        for scale_name, da_arr in scale_arrays:
            if "c" not in da_arr.dims:
                raise OperationError(
                    f"Image '{image_key}' scale '{scale_name}' has no channel dimension."
                )
            available = list(da_arr.coords.get("c", []).values)
            missing = [ch for ch in source_channels_to_check if ch not in available]
            if missing:
                raise OperationError(
                    f"Scale '{scale_name}' is missing channels {missing}. Available: {available}."
                )

        if channel_groups is None:
            for scale_name, da_arr in scale_arrays:
                available = list(da_arr.coords.get("c", []).values)
                if output_channel in available:
                    raise OperationError(
                        f"Output channel '{output_channel}' already exists in image '{image_key}' scale '{scale_name}'."
                    )

    def apply(self, sdata: SpatialData, context: dict[str, Any]) -> tuple[SpatialData, dict[str, Any]]:
        args = context.get("args", {})
        image_key = args["image_key"]
        output_image_key = args.get("output_image_key")
        channel_groups = args.get("channel_groups")
        method = args.get("method", "max")

        image = sdata.images[image_key]

        if output_image_key is not None:
            return self._apply_segmentation_image(
                sdata, image_key, output_image_key, channel_groups, method
            )

        channels = list(args["channels"])
        output_channel = args.get("output_channel", "combined_membrane")
        scale_arrays = _get_scale_arrays(image)

        for scale_name, da_arr in scale_arrays:
            merged = _merge_channels_single_scale(da_arr, channels, output_channel, method)
            if isinstance(image, xr.DataArray):
                image = merged
            else:
                _set_scale_array(image, scale_name, merged)

        _image_element_after_update(sdata, image_key, image)

        return sdata, {
            "image_key": image_key,
            "channels": channels,
            "output_channel": output_channel,
            "method": method,
            "input_dtype": str(scale_arrays[0][1].dtype),
            "output_channels": list(image.coords["c"].values)
            if isinstance(image, xr.DataArray)
            else list(image["scale0"]["image"].coords["c"].values),
        }

    def _apply_segmentation_image(
        self,
        sdata: SpatialData,
        image_key: str,
        output_image_key: str,
        channel_groups: dict[str, list[str]],
        method: str,
    ) -> tuple[SpatialData, dict[str, Any]]:
        image = sdata.images[image_key]
        scale_arrays = _get_scale_arrays(image)
        scale0_da = scale_arrays[0][1]

        merged_channels: list[xr.DataArray] = []
        for output_ch, source_channels in channel_groups.items():
            merged_channels.append(_merge_channel_group(scale0_da, source_channels, output_ch, method))

        merged_da = xr.concat(merged_channels, dim="c")
        merged_da.attrs.update({k: v for k, v in scale0_da.attrs.items() if k != "transform"})
        merged_da.attrs.pop("transform", None)
        merged_da.name = scale0_da.name

        scale_factors = _get_image_scale_factors(image)
        transformations = _get_image_transformations(image)

        new_image = Image2DModel.parse(
            merged_da,
            c_coords=list(merged_da.coords["c"].values),
            scale_factors=scale_factors,
            transformations=transformations,
        )

        sdata.images[output_image_key] = new_image
        sdata.attrs[_SOPA_CELL_SEGMENTATION_ATTR] = output_image_key

        return sdata, {
            "image_key": image_key,
            "output_image_key": output_image_key,
            "channel_groups": channel_groups,
            "method": method,
            "input_dtype": str(scale0_da.dtype),
            "output_channels": list(new_image["scale0"]["image"].coords["c"].values)
            if _is_multiscale_image(new_image)
            else list(new_image.coords["c"].values),
        }


# ---- filter cells ----------------------------------------------------------


_GEOMETRY_DERIVED_COLUMNS: dict[str, Any] = {
    "area": lambda gdf: gdf.geometry.area,
    "perimeter": lambda gdf: gdf.geometry.length,
    "bounds_minx": lambda gdf: gdf.geometry.bounds["minx"],
    "bounds_miny": lambda gdf: gdf.geometry.bounds["miny"],
    "bounds_maxx": lambda gdf: gdf.geometry.bounds["maxx"],
    "bounds_maxy": lambda gdf: gdf.geometry.bounds["maxy"],
}


def _get_filter_column(gdf: GeoDataFrame, column: str) -> Any:
    """Return a pandas Series for a named column or a geometry-derived property."""
    if column in gdf.columns:
        return gdf[column]
    if column in _GEOMETRY_DERIVED_COLUMNS:
        return _GEOMETRY_DERIVED_COLUMNS[column](gdf)
    raise OperationError(
        f"Filter column '{column}' not found in shapes table. "
        f"Available columns: {list(gdf.columns)}; geometry properties: {list(_GEOMETRY_DERIVED_COLUMNS)}."
    )


def _evaluate_filters(gdf: GeoDataFrame, filters: list[dict[str, Any]]) -> Any:
    """Return a boolean mask for rows matching all configured predicates."""
    mask = np.ones(len(gdf), dtype=bool)
    for predicate in filters:
        column = _require_arg(predicate, "column", str)
        series = _get_filter_column(gdf, column)

        if not np.issubdtype(series.dtype, np.number):
            raise OperationError(
                f"Filter column '{column}' has non-numeric dtype '{series.dtype}'."
            )

        null_mask = series.isna()
        keep_nulls = bool(predicate.get("keep_nulls", False))
        col_mask = ~null_mask if not keep_nulls else np.ones(len(gdf), dtype=bool)

        if "min" in predicate and predicate["min"] is not None:
            col_mask &= series >= predicate["min"]
        if "max" in predicate and predicate["max"] is not None:
            col_mask &= series <= predicate["max"]

        if keep_nulls:
            col_mask |= null_mask

        mask &= col_mask

    return mask


class FilterCellsOperation(Operation):
    """Filter shapes (e.g. Cellpose boundaries) using declarative numeric predicates.

    Before filtering, the complete source shapes element is copied to a backup
    element. The filtered shapes are written back to the original key so that
    downstream transcript-based segmentation uses the filtered prior. The backup
    is never used as a downstream prior unless explicitly configured elsewhere.

    Predicates are configured as a list of ``{"column": "...", "min": ..., "max": ...}``
    maps. ``column`` may be any numeric column in the GeoDataFrame or one of the
    geometry-derived properties ``area``, ``perimeter``, ``bounds_minx``,
    ``bounds_miny``, ``bounds_maxx``, ``bounds_maxy``. Filtering that would
    remove every shape is rejected to avoid producing an invalid empty shapes
    element.
    """

    name = "filter_cells"
    supported_stages = ["after_cellpose", "after_stardist"]
    affected_element_types = ["shapes"]

    def validate(self, context: dict[str, Any], sdata: SpatialData) -> None:
        super().validate(context, sdata)
        args = context.get("args", {})

        source = args.get("source", "cellpose_boundaries")
        backup_key = args.get("backup_key", "cellpose_boundaries_unfiltered")
        filters = _require_arg(args, "filters", list)

        if not isinstance(source, str) or not source:
            raise OperationError("source must be a non-empty string.")
        if not isinstance(backup_key, str) or not backup_key:
            raise OperationError("backup_key must be a non-empty string.")
        if source == backup_key:
            raise OperationError("source and backup_key must be different.")

        if source not in sdata.shapes:
            raise OperationError(
                f"Source shapes '{source}' not found. Available shapes: {list(sdata.shapes.keys())}."
            )
        if backup_key in sdata.shapes:
            raise OperationError(
                f"Backup shapes key '{backup_key}' already exists. "
                "Refusing to overwrite an existing unfiltered backup."
            )

        if not filters:
            raise OperationError("At least one filter predicate is required.")

        gdf = sdata.shapes[source]
        for index, predicate in enumerate(filters):
            if not isinstance(predicate, dict):
                raise OperationError(f"Filter predicate #{index} must be a map.")
            column = _require_arg(predicate, "column", str)
            _ = _get_filter_column(gdf, column)  # validate existence and numeric dtype

            for bound in ("min", "max"):
                if bound in predicate and predicate[bound] is not None:
                    if not isinstance(predicate[bound], (int, float)):
                        raise OperationError(
                            f"Filter predicate #{index} '{bound}' must be numeric or null."
                        )

        # Reject configurations where a table is linked to the source shapes,
        # because we do not silently leave stale instance references.
        for table_name, table in sdata.tables.items():
            regions = table.uns.get(TableModel.ATTRS_KEY, {}).get("region") if hasattr(table, "uns") else None
            if isinstance(regions, str):
                regions = [regions]
            if regions and source in regions:
                raise OperationError(
                    f"A table ('{table_name}') is linked to source shapes '{source}'. "
                    "Filtering linked shapes without updating the table would leave stale references."
                )

    def apply(self, sdata: SpatialData, context: dict[str, Any]) -> tuple[SpatialData, dict[str, Any]]:
        args = context.get("args", {})
        source = args.get("source", "cellpose_boundaries")
        backup_key = args.get("backup_key", "cellpose_boundaries_unfiltered")
        filters = list(args.get("filters", []))

        source_gdf = sdata.shapes[source]
        original_count = len(source_gdf)

        # Deep copy for the unfiltered backup, preserving index/transforms/attrs.
        backup_gdf = source_gdf.copy()
        sdata.shapes[backup_key] = ShapesModel.parse(backup_gdf)

        mask = _evaluate_filters(source_gdf, filters)
        filtered_gdf = source_gdf.loc[mask].copy()
        retained_count = len(filtered_gdf)
        removed_count = original_count - retained_count

        if retained_count == 0:
            raise OperationError(
                f"filter_cells removed all {original_count} cells from '{source}'. "
                "Refusing to create an empty shapes element."
            )

        sdata.shapes[source] = ShapesModel.parse(filtered_gdf)

        return sdata, {
            "source": source,
            "backup_key": backup_key,
            "filters": filters,
            "original_count": original_count,
            "retained_count": retained_count,
            "removed_count": removed_count,
        }


REGISTRY: dict[str, type[Operation]] = {
    NoopOperation.name: NoopOperation,
    AssertElementOperation.name: AssertElementOperation,
    AddTestShapesOperation.name: AddTestShapesOperation,
    BackgroundCorrectionOperation.name: BackgroundCorrectionOperation,
    MergeChannelsOperation.name: MergeChannelsOperation,
    FilterCellsOperation.name: FilterCellsOperation,
}


def get_operation(name: str) -> type[Operation]:
    """Resolve an operation by name.

    Raises:
        OperationError: if the operation is not registered.
    """
    try:
        return REGISTRY[name]
    except KeyError as exc:
        raise OperationError(f"Unknown operation '{name}'. Known operations: {', '.join(REGISTRY)}.") from exc


def list_operations() -> list[str]:
    """Return the names of all registered operations."""
    return list(REGISTRY.keys())

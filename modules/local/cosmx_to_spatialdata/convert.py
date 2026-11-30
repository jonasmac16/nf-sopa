"""Convert Ashlar-aligned CosMx data and normalize it for downstream Sopa steps."""

from __future__ import annotations

import argparse
import importlib
import math
import shutil
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import dask.dataframe as dd
import numpy as np
import pandas as pd
import spatialdata
import tifffile
from spatialdata.models import PointsModel
from spatialdata.transformations import Scale, get_transformation

SOPA_CELL_SEGMENTATION = "cell_segmentation_image"
SOPA_TRANSCRIPTS = "transcripts_dataframe"
SOPA_PRIOR_TUPLE = "transcript_to_cell_assignment"
SPATIALDATA_ATTRS = "spatialdata_attrs"


def find_transcript_file(data_dir: Path) -> Path:
    candidates = sorted(
        {
            path
            for suffix in ("tx_file.csv", "tx_file.csv.gz")
            for path in data_dir.glob(f"*_{suffix}")
            if path.is_file()
        }
    )
    if len(candidates) != 1:
        names = ", ".join(str(path) for path in candidates) or "none"
        raise ValueError(f"Expected exactly one CosMx transcript file in {data_dir}; found {len(candidates)}: {names}")
    return candidates[0]


def read_max_cell_id(transcript_csv: Path) -> int:
    """Read the raw maximum cell ID without loading the full transcript table."""
    maximum: int | None = None
    saw_rows = False
    try:
        chunks = pd.read_csv(transcript_csv, usecols=["cell_ID"], chunksize=200_000)
        for chunk in chunks:
            saw_rows = saw_rows or not chunk.empty
            values = pd.to_numeric(chunk["cell_ID"], errors="raise").to_numpy(dtype=float)
            if not np.isfinite(values).all():
                raise ValueError(f"Transcript file {transcript_csv} contains missing or non-finite cell_ID values")
            integral = values.astype(np.int64)
            if not np.equal(values, integral).all() or (integral < 0).any():
                raise ValueError(f"Transcript file {transcript_csv} cell_ID values must be non-negative integers")
            if integral.size:
                chunk_maximum = int(integral.max())
                maximum = chunk_maximum if maximum is None else max(maximum, chunk_maximum)
    except ValueError as error:
        if "cell_ID" in str(error):
            raise
        raise ValueError(f"Transcript file {transcript_csv} must contain a cell_ID column") from error

    if not saw_rows or maximum is None:
        raise ValueError(f"Transcript file {transcript_csv} contains no transcripts")
    return maximum


def _feature_key(points: dd.DataFrame) -> str:
    attrs = points.attrs.get(SPATIALDATA_ATTRS, {})
    feature_key = attrs.get("feature_key", "target")
    if not isinstance(feature_key, str) or not feature_key:
        raise ValueError(f"Invalid point feature key: {feature_key!r}")
    return feature_key


def _normalize_points(points: dd.DataFrame, max_cell_id: int, pixel_size: float) -> dd.DataFrame:
    if not isinstance(points, dd.DataFrame):
        raise TypeError(f"Expected a Dask DataFrame for CosMx points, found {type(points).__name__}")
    required = {"x", "y", "cell_ID"}
    missing = required - set(points.columns)
    if missing:
        raise ValueError(f"CosMx points are missing required columns: {sorted(missing)}")
    if "FOV" in points.columns and "fov" in points.columns:
        raise ValueError("CosMx points contain both 'FOV' and 'fov' columns")
    fov_column = "FOV" if "FOV" in points.columns else "fov"
    if fov_column not in points.columns:
        raise ValueError("CosMx points are missing the 'FOV' or 'fov' column")

    feature_key = _feature_key(points)
    cell_id = points["cell_ID"]
    global_cell_id = points[fov_column] * (max_cell_id + 1) * (cell_id > 0) + cell_id
    normalized = points.assign(
        x=points["x"] * pixel_size,
        y=points["y"] * pixel_size,
        global_cell_id=global_cell_id.astype("int64"),
    )
    return PointsModel.parse(
        normalized,
        feature_key=feature_key,
        transformations={"global": Scale([1 / pixel_size, 1 / pixel_size], axes=("x", "y"))},
    )


def _validate_normalized(sdata: spatialdata.SpatialData, point_keys: list[str], pixel_size: float) -> None:
    if "stitched_image" not in sdata.images:
        raise ValueError("Normalized SpatialData is missing images['stitched_image']")
    if sdata.attrs.get(SOPA_CELL_SEGMENTATION) != "stitched_image":
        raise ValueError("Normalized SpatialData has an invalid cell_segmentation_image attribute")
    if "image" in sdata.images:
        raise ValueError("Normalized SpatialData must not retain the raw top-level 'image' element")
    if sdata.attrs.get(SOPA_TRANSCRIPTS) != "main" or "main" not in sdata.points:
        raise ValueError("Normalized SpatialData has an invalid transcripts_dataframe attribute")
    if list(sdata.attrs.get(SOPA_PRIOR_TUPLE, [])) != ["global_cell_id", 0]:
        raise ValueError("Normalized SpatialData has an invalid transcript_to_cell_assignment attribute")

    for key in point_keys:
        points = sdata.points[key]
        if "global_cell_id" not in points.columns:
            raise ValueError(f"Normalized points '{key}' are missing global_cell_id")
        if _feature_key(points) != "target":
            raise ValueError(f"Normalized points '{key}' lost their target feature key")
        transformation = get_transformation(points, "global")
        if not isinstance(transformation, Scale) or not np.allclose(
            transformation.scale[:2], [1 / pixel_size, 1 / pixel_size]
        ):
            raise ValueError(f"Normalized points '{key}' have an invalid global Scale transformation")


def normalize_sdata(sdata_path: Path, transcript_csv: Path, pixel_size: float) -> None:
    """Persist Sopa-compatible IDs, attributes, and micron/pixel coordinates."""
    if not math.isfinite(pixel_size) or pixel_size <= 0:
        raise ValueError("Pixel size must be positive and finite")
    max_cell_id = read_max_cell_id(transcript_csv)
    sdata = spatialdata.read_zarr(sdata_path)
    if "image" not in sdata.images or "main" not in sdata.points:
        raise ValueError("SpatialHub output must contain images['image'] and points['main']")

    point_keys = list(sdata.points.keys())
    for key in point_keys:
        sdata.points[key] = _normalize_points(sdata.points[key], max_cell_id, pixel_size)

    image = sdata.images.pop("image")
    sdata.images["stitched_image"] = image
    sdata.attrs[SOPA_CELL_SEGMENTATION] = "stitched_image"
    sdata.attrs[SOPA_TRANSCRIPTS] = "main"
    sdata.attrs[SOPA_PRIOR_TUPLE] = ("global_cell_id", 0)

    temporary_path = sdata_path.with_name(f"{sdata_path.name}.tmp")
    if temporary_path.exists():
        shutil.rmtree(temporary_path)
    sdata.write(temporary_path)
    reopened = spatialdata.read_zarr(temporary_path)
    _validate_normalized(reopened, point_keys, pixel_size)

    shutil.rmtree(sdata_path)
    temporary_path.rename(sdata_path)


def _run_spatialhub_make_zarr(
    arguments: list[str], log_path: Path, single_channel: bool, filter_overlaps: bool = True
) -> None:
    """Run pinned SpatialHub conversion with optional pseudo-SNR overlap filtering."""
    spatialhub_module = importlib.import_module("spatialhub.scripts.cosmx_makeZarr")
    original_filter_overlap_tx = spatialhub_module.filter_overlap_tx
    original_imread = tifffile.imread
    original_argv = sys.argv

    def imread_preserving_channel(*args, **kwargs):
        image = original_imread(*args, **kwargs)
        if single_channel and image.ndim == 2:
            return image[np.newaxis, ...]
        return image

    def retain_all_transcripts(transcripts, fovpos, tile_width, tile_height):
        print("Overlap filtering disabled; retaining every aligned transcript, including FOV overlap duplicates.")
        print(f"Input transcripts: {len(transcripts):,}")
        print(f"Retained transcripts: {len(transcripts):,}")
        return transcripts.copy()

    try:
        tifffile.imread = imread_preserving_channel
        if not filter_overlaps:
            spatialhub_module.filter_overlap_tx = retain_all_transcripts
        sys.argv = ["spatialhub.scripts.cosmx_makeZarr", *arguments]
        with log_path.open("w") as log, redirect_stdout(log), redirect_stderr(log):
            spatialhub_module.main()
    except SystemExit as error:
        if error.code not in (None, 0):
            sys.stderr.write(log_path.read_text())
            raise RuntimeError(f"SpatialHub CosMx conversion failed with exit status {error.code}; see {log_path}") from error
    except Exception:
        sys.stderr.write(log_path.read_text())
        raise
    finally:
        spatialhub_module.filter_overlap_tx = original_filter_overlap_tx
        sys.argv = original_argv
        tifffile.imread = original_imread


def run_conversion(args: argparse.Namespace) -> None:
    data_dir = Path(args.data_dir).resolve()
    transcript_csv = find_transcript_file(data_dir)
    channel_names = Path(args.channel_names).read_text().strip()
    if not channel_names or "\n" in channel_names or channel_names.startswith(",") or channel_names.endswith(","):
        raise ValueError(f"Invalid channel-name file: {args.channel_names}")

    output = Path(args.output)
    log_path = Path(args.log)
    arguments = [
        "--fov-csv",
        str(Path(args.fov_csv).resolve()),
        "--tx-csv",
        str(transcript_csv),
        "--morph-tiff",
        str(Path(args.morph_tiff).resolve()),
        "--tile-size",
        str(Path(args.tile_size).resolve()),
        "--channels",
        channel_names,
        str(output.resolve()),
    ]
    _run_spatialhub_make_zarr(
        arguments,
        log_path,
        single_channel=len(channel_names.split(",")) == 1,
        filter_overlaps=args.filter_overlaps,
    )
    normalize_sdata(output, transcript_csv, args.pixel_size)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--fov-csv", required=True)
    parser.add_argument("--morph-tiff", required=True)
    parser.add_argument("--tile-size", required=True)
    parser.add_argument("--channel-names", required=True)
    parser.add_argument("--pixel-size", type=float, required=True)
    parser.add_argument("--filter-overlaps", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--log", default="cosmx_makeZarr.log")
    args = parser.parse_args(argv)
    run_conversion(args)


if __name__ == "__main__":
    main()

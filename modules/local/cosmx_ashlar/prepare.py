"""Discover CosMx inputs and run SpatialHub's Ashlar implementation."""

from __future__ import annotations

import argparse
import math
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
from sopa.io.reader.cosmx import _get_morphology_coords
from sopa.io.reader.utils import _deduplicate_names


@dataclass(frozen=True)
class CosmxInputs:
    fov_csv: Path
    transcript_csv: Path
    morphology_prefix: Path
    channel_names: list[str]
    fovs: list[int]


def _unique_file(paths: list[Path], description: str) -> Path:
    paths = sorted(set(paths))
    if len(paths) != 1:
        names = ", ".join(str(path) for path in paths) or "none"
        raise ValueError(f"Expected exactly one {description}; found {len(paths)}: {names}")
    return paths[0]


def find_cosmx_file(data_dir: Path, suffix: str) -> Path:
    """Find one uncompressed or gzipped flat CosMx export file."""
    return _unique_file(
        [
            path
            for extension in (suffix, f"{suffix}.gz")
            for path in data_dir.glob(f"*_{extension}")
            if path.is_file()
        ],
        f"*_{suffix}[.gz] file in {data_dir}",
    )


def read_all_fovs(fov_csv: Path) -> list[int]:
    """Read and validate all FOV identifiers without reordering them."""
    table = pd.read_csv(fov_csv)
    if "FOV" in table.columns and "fov" in table.columns:
        raise ValueError(f"FOV table {fov_csv} contains both 'FOV' and 'fov' columns")
    fov_column = "FOV" if "FOV" in table.columns else "fov"
    if fov_column not in table.columns:
        raise ValueError(f"FOV table {fov_csv} is missing the 'FOV' or 'fov' column")
    missing_coordinates = {"x_global_px", "y_global_px"} - set(table.columns)
    if missing_coordinates:
        raise ValueError(f"FOV table {fov_csv} is missing columns: {sorted(missing_coordinates)}")
    if table.empty:
        raise ValueError(f"FOV table {fov_csv} contains no FOVs")

    numeric = pd.to_numeric(table[fov_column], errors="raise").to_numpy(dtype=float)
    if not np.isfinite(numeric).all():
        raise ValueError(f"FOV table {fov_csv} contains missing or non-finite FOV identifiers")
    integral = numeric.astype(np.int64)
    if not np.equal(numeric, integral).all() or (integral <= 0).any():
        raise ValueError(f"FOV identifiers in {fov_csv} must be positive integers")
    if pd.Index(integral).has_duplicates:
        raise ValueError(f"FOV table {fov_csv} contains duplicate FOV identifiers")
    return integral.tolist()


def find_morphology_dir(data_dir: Path) -> Path:
    direct = data_dir / "Morphology2D"
    if direct.is_dir():
        return direct
    candidates = sorted(path for path in data_dir.rglob("Morphology2D") if path.is_dir())
    if len(candidates) != 1:
        names = ", ".join(str(path) for path in candidates) or "none"
        raise ValueError(f"Expected exactly one Morphology2D directory; found {len(candidates)}: {names}")
    return candidates[0]


def find_morphology_prefix(morphology_dir: Path, fovs: list[int]) -> Path:
    """Derive the exact prefix expected by SpatialHub's cosmx_runAshlar."""
    prefixes = set()
    for path in sorted(morphology_dir.glob("*.TIF")):
        match = re.fullmatch(r"(.+_F)(\d{5})\.TIF", path.name)
        if match:
            prefixes.add(path.parent / match.group(1))
    if len(prefixes) != 1:
        names = ", ".join(str(path) for path in sorted(prefixes)) or "none"
        raise ValueError(
            "Expected one morphology filename prefix matching '*_F00001.TIF'; "
            f"found {len(prefixes)}: {names}"
        )

    prefix = prefixes.pop()
    missing = [fov for fov in fovs if not Path(f"{prefix}{fov:05}.TIF").is_file()]
    if missing:
        raise FileNotFoundError(
            f"Missing morphology TIFFs for FOVs {missing} using prefix {prefix}; "
            "SpatialHub requires uppercase .TIF files with five-digit FOV numbers"
        )
    return prefix


def parse_channel_indices(value: str | None) -> list[int] | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Output channels must be a non-empty comma-separated list")
    parts = [part.strip() for part in value.split(",")]
    if any(not re.fullmatch(r"\d+", part) for part in parts):
        raise ValueError(f"Invalid output channel list '{value}'; expected non-negative integer indices")
    channels = [int(part) for part in parts]
    if len(set(channels)) != len(channels):
        raise ValueError(f"Output channel list '{value}' contains duplicate indices")
    return channels


def select_channel_names(channel_names: list[str], output_channels: str | None) -> list[str]:
    selected = parse_channel_indices(output_channels)
    if selected is None:
        return channel_names
    invalid = [index for index in selected if index >= len(channel_names)]
    if invalid:
        raise ValueError(
            f"Output channel indices {invalid} are out of range for {len(channel_names)} available channels"
        )
    return [channel_names[index] for index in selected]


def discover_inputs(data_dir: Path, output_channels: str | None = None) -> CosmxInputs:
    data_dir = data_dir.resolve()
    if not data_dir.is_dir():
        raise ValueError(f"CosMx data directory does not exist: {data_dir}")

    fov_csv = find_cosmx_file(data_dir, "fov_positions_file.csv")
    transcript_csv = find_cosmx_file(data_dir, "tx_file.csv")
    fovs = read_all_fovs(fov_csv)
    morphology_dir = find_morphology_dir(data_dir)
    morphology_prefix = find_morphology_prefix(morphology_dir, fovs)

    channel_names = list(_deduplicate_names(_get_morphology_coords(morphology_dir)))
    if not channel_names or any(not isinstance(name, str) or not name for name in channel_names):
        raise ValueError(f"Could not extract valid channel names from {morphology_dir}")
    if any("," in name for name in channel_names):
        raise ValueError("CosMx channel names containing commas are not supported by SpatialHub")
    channel_names = select_channel_names(channel_names, output_channels)

    return CosmxInputs(
        fov_csv=fov_csv,
        transcript_csv=transcript_csv,
        morphology_prefix=morphology_prefix,
        channel_names=channel_names,
        fovs=fovs,
    )


def run_ashlar(args: argparse.Namespace) -> None:
    if not math.isfinite(args.px_size) or args.px_size <= 0:
        raise ValueError("--px-size must be positive and finite")
    if not math.isfinite(args.overlap) or not 0 <= args.overlap < 1:
        raise ValueError("--overlap must be in [0, 1)")
    if args.max_shift < 0:
        raise ValueError("--max-shift must be non-negative")
    if args.ch_align < 0:
        raise ValueError("--ch-align must be non-negative")

    inputs = discover_inputs(Path(args.data_dir), args.ch_out)
    if args.ch_align >= len(_deduplicate_names(_get_morphology_coords(inputs.morphology_prefix.parent))):
        raise ValueError(f"Alignment channel {args.ch_align} is outside the available channel range")

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "channel_names.txt").write_text(",".join(inputs.channel_names) + "\n")

    command = [
        sys.executable,
        "-m",
        "spatialhub.scripts.cosmx_runAshlar",
        "--fov-csv",
        str(inputs.fov_csv),
        "--fov-lst",
        ",".join(map(str, inputs.fovs)),
        "--m2d-pfx",
        str(inputs.morphology_prefix),
        "--px-size",
        str(args.px_size),
        "--overlap",
        str(args.overlap),
        "--max-shift",
        str(args.max_shift),
        "--ch-align",
        str(args.ch_align),
    ]
    if args.ch_out is not None:
        command.extend(["--ch-out", args.ch_out])
    command.append(str(output_dir.resolve()))

    log_path = output_dir / "cosmx_runAshlar.log"
    with log_path.open("w") as log:
        result = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=False)
    if result.returncode:
        sys.stderr.write(log_path.read_text())
        raise RuntimeError(f"SpatialHub Ashlar failed with exit status {result.returncode}; see {log_path}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--px-size", type=float, required=True)
    parser.add_argument("--overlap", type=float, required=True)
    parser.add_argument("--max-shift", type=int, required=True)
    parser.add_argument("--ch-align", type=int, required=True)
    parser.add_argument("--ch-out", default=None)
    args = parser.parse_args(argv)
    run_ashlar(args)


if __name__ == "__main__":
    main()

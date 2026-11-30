nextflow.enable.dsl = 2

include { COSMX_ASHLAR } from '../modules/local/cosmx_ashlar'
include { COSMX_TO_SPATIALDATA } from '../modules/local/cosmx_to_spatialdata'

params.ashlar_pixel_size = 0.120280945
params.ashlar_filter_overlaps = true
params.single_channel = false

process MAKE_COSMX_FIXTURE {
    container "oras://ghcr.io/jonasmac16/spatialhub-0.1.1-ashlar-1.20.0-sopa-2.2.12:latest"

    output:
    path "raw", emit: raw

    script:
    """
    python - <<'PY'
    from pathlib import Path
    import numpy as np
    import pandas as pd
    import tifffile

    root = Path("raw")
    morphology = root / "Morphology2D"
    morphology.mkdir(parents=True)
    rng = np.random.default_rng(42)
    base = rng.integers(0, 4095, size=(2, 64, 112), dtype=np.uint16)
    description = (
        '{"BiologicalTarget": "PanCK", "ChannelId": "0", '
        '"BiologicalTarget": "DNA", "ChannelId": "1", "ChannelOrder": "01",}'
    )
    for fov, start in [(1, 0), (2, 48)]:
        tifffile.imwrite(
            morphology / f"sample_F{fov:05}.TIF",
            base[:, :, start:start + 64],
            description=description,
        )

    pd.DataFrame(
        {"FOV": [1, 2], "x_global_px": [0, 48], "y_global_px": [0, 0]}
    ).to_csv(root / "sample_fov_positions_file.csv", index=False)

    rows = []
    for fov, origin, offsets in [(1, 0, [8, 16, 24, 32]), (2, 48, [32, 40, 48, 56])]:
        for index, dx in enumerate(offsets, start=1):
            dy = dx
            rows.append(
                {
                    "FOV": fov,
                    "cell_ID": index if index < 4 else 0,
                    "target": "GeneA" if index < 4 else "NegativeControl",
                    "x_global_px": origin + dx,
                    "y_global_px": -dy,
                    "z": 0.0,
                }
            )
    rows.extend(
        [
            {"FOV": 1, "cell_ID": 4, "target": "GeneA", "x_global_px": 56, "y_global_px": -8, "z": 0.0},
            {"FOV": 2, "cell_ID": 50, "target": "GeneA", "x_global_px": 56, "y_global_px": -8, "z": 0.0},
            {"FOV": 2, "cell_ID": 0, "target": "NegativeControl", "x_global_px": 88, "y_global_px": -40, "z": 0.0},
        ]
    )
    pd.DataFrame(rows).to_csv(root / "sample_tx_file.csv", index=False)
    PY
    """
}

process VALIDATE_COSMX_ASHLAR {
    container "oras://ghcr.io/jonasmac16/spatialhub-0.1.1-ashlar-1.20.0-sopa-2.2.12:latest"
    publishDir "${params.outdir}", mode: "copy"

    input:
    tuple val(meta), path(zarr), path(fov_csv), path(channel_names), val(expected_csv), path(raw_dir)

    output:
    path "validation.json", emit: json

    script:
    """
    python - <<'PY'
    import json
    import numpy as np
    import pandas as pd
    import sopa
    import tifffile
    from sopa.io.standardize import read_zarr_standardized
    from sopa.utils import to_intrinsic

    positions = pd.read_csv("${fov_csv}")
    assert set(positions["FOV"]) == {1, 2}
    assert {"Shift_X", "Shift_Y", "Position_X", "Position_Y"}.issubset(positions.columns)
    ordered_positions = positions.sort_values("FOV")
    np.testing.assert_allclose(
        ordered_positions[["Position_X", "Position_Y", "Shift_X", "Shift_Y"]].to_numpy(),
        [[0.0, 0.0, 0.0, 0.0], [48.0, 0.0, 12.0, 0.0]],
        rtol=0,
        atol=1e-5,
    )
    expected_channels = "${expected_csv}".split(",")
    with open("${channel_names}") as channel_handle:
        assert channel_handle.read().strip() == "${expected_csv}"

    sdata = read_zarr_standardized("${zarr}")
    assert sdata.attrs["cell_segmentation_image"] == "stitched_image"
    assert sdata.attrs["transcripts_dataframe"] == "main"
    assert list(sdata.attrs["transcript_to_cell_assignment"]) == ["global_cell_id", 0]
    assert "image" not in sdata.images
    channels = [str(channel) for channel in sdata.images["stitched_image"].coords["c"].values]
    assert channels == expected_channels
    source_fov1 = tifffile.imread("${raw_dir}/Morphology2D/sample_F00001.TIF")[1]
    source_fov2 = tifffile.imread("${raw_dir}/Morphology2D/sample_F00002.TIF")[1]
    stitched_dna = sdata.images["stitched_image"].sel(c="DNA").compute().to_numpy()
    np.testing.assert_array_equal(stitched_dna[:, :48], source_fov1[:, :48])
    np.testing.assert_array_equal(stitched_dna[:, 64:], source_fov2[:, 16:])

    main = sdata.points["main"].compute()
    ctrl = sdata.points["ctrl"].compute()
    filter_overlaps = ${params.ashlar_filter_overlaps ? 'True' : 'False'}
    expected_main_ids = [52, 53, 54, 103, 104, 105, 55] if filter_overlaps else [52, 53, 54, 103, 104, 105, 55, 152]
    assert len(main) == len(expected_main_ids)
    assert len(ctrl) == 3
    assert main["global_cell_id"].tolist() == expected_main_ids
    assert (50 in main["cell_ID"].tolist()) != filter_overlaps
    pixels = to_intrinsic(sdata, sdata.points["main"], "stitched_image").compute()
    expected_pixels = np.array(
        [[8.0, 8.0], [16.0, 16.0], [24.0, 24.0], [80.0, 32.0], [88.0, 40.0], [96.0, 48.0], [56.0, 8.0]]
        + ([] if filter_overlaps else [[56.0, 8.0]])
    )
    if not filter_overlaps:
        assert 2 * (50 + 1) + 50 == 152
        duplicates = main[(main["x"] / 0.120280945 - 56).abs() < 1e-6]
        duplicates = duplicates[(duplicates["y"] / 0.120280945 - 8).abs() < 1e-6]
        assert duplicates["global_cell_id"].tolist() == [55, 152]
    np.testing.assert_allclose(pixels[["x", "y"]].to_numpy(), expected_pixels, rtol=0, atol=1e-6)
    np.testing.assert_allclose(
        main[["x", "y"]].to_numpy(), expected_pixels * 0.120280945, rtol=0, atol=1e-6
    )

    sopa.make_transcript_patches(
        sdata,
        patch_width=100,
        patch_overlap=10,
        prior_shapes_key="auto",
        min_points_per_patch=1,
    )
    assert len(sdata["transcripts_patches"]) == 1

    with open("validation.json", "w") as handle:
        json.dump(
            {
                "validated": True,
                "fovs": sorted(positions["FOV"].tolist()),
                "channels": channels,
                "n_transcripts": len(main) + len(ctrl),
                "removed_transcripts": 11 - len(main) - len(ctrl),
                "transcript_patches": len(sdata["transcripts_patches"]),
            },
            handle,
            indent=2,
        )
    PY
    """
}

process SKIP_COSMX_ASHLAR {
    publishDir "${params.outdir}", mode: "copy"

    output:
    path "validation.json", emit: json

    script:
    """
    cat > validation.json <<'JSON'
    {
      "validated": false,
      "skipped": true,
      "reason": "Apptainer or Singularity is required"
    }
    JSON
    """
}

workflow {
    if (workflow.containerEngine in ['singularity', 'apptainer']) {
        MAKE_COSMX_FIXTURE()
        def meta = [sample: "synthetic", sdata_dir: "sample.zarr"]
        ch_raw = MAKE_COSMX_FIXTURE.out.raw.map { raw -> [meta, raw] }

        def output_channel_args = params.single_channel ? " --ch-out 1" : ""
        def expected_csv = params.single_channel ? "DNA" : "PanCK,DNA"
        COSMX_ASHLAR(
            ch_raw,
            "--px-size 0.120280945 --overlap 0.25 --max-shift 15 --ch-align 0${output_channel_args}",
            file("${projectDir}/../modules/local/cosmx_ashlar/prepare.py")
        )
        ch_aligned = ch_raw.join(COSMX_ASHLAR.out.aligned)
        COSMX_TO_SPATIALDATA(ch_aligned, file("${projectDir}/../modules/local/cosmx_to_spatialdata/convert.py"))

        ch_validation = COSMX_TO_SPATIALDATA.out.sdata
            .join(COSMX_ASHLAR.out.aligned)
            .join(ch_raw)
            .map { sample_meta, zarr, _image, positions, _size, channels, raw ->
                [sample_meta, zarr, positions, channels, expected_csv, raw]
            }
        VALIDATE_COSMX_ASHLAR(ch_validation)
    }
    else {
        SKIP_COSMX_ASHLAR()
    }
}

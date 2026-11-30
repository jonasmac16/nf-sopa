process COSMX_TO_SPATIALDATA {
    label "process_high"
    tag "${meta.sample}"

    container "oras://ghcr.io/jonasmac16/spatialhub-0.1.1-ashlar-1.20.0-sopa-2.2.12:latest"

    input:
    tuple val(meta), path(data_dir), path(morph_tiff), path(fov_csv), path(tile_size), path(channel_names)
    path convert_script

    output:
    tuple val(meta), path("${meta.sdata_dir}"), emit: sdata
    path "cosmx_makeZarr.log", emit: log
    path "versions.yml", emit: versions

    script:
    """
    python ${convert_script} \
        --data-dir ${data_dir} \
        --fov-csv ${fov_csv} \
        --morph-tiff ${morph_tiff} \
        --tile-size ${tile_size} \
        --channel-names ${channel_names} \
        --pixel-size ${params.ashlar_pixel_size} \
        ${params.ashlar_filter_overlaps ? '--filter-overlaps' : '--no-filter-overlaps'} \
        --output ${meta.sdata_dir} \
        --log cosmx_makeZarr.log

    cat <<-END_VERSIONS > versions.yml
    "${task.process}":
        spatialhub: \$(python -c "from importlib.metadata import version; print(version('spatialhub'))")
        ashlar: \$(python -c "from importlib.metadata import version; print(version('ashlar'))")
        sopa: \$(python -c "from importlib.metadata import version; print(version('sopa'))")
        spatialdata: \$(python -c "from importlib.metadata import version; print(version('spatialdata'))")
    END_VERSIONS
    """
}

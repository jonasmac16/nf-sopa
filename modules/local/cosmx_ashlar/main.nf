process COSMX_ASHLAR {
    label "process_high"
    tag "${meta.sample}"

    container "oras://ghcr.io/jonasmac16/spatialhub-0.1.1-ashlar-1.20.0-sopa-2.2.12:latest"

    input:
    tuple val(meta), path(data_dir)
    val cli_arguments
    path prepare_script

    output:
    tuple val(meta), path("image.ome.tiff"), path("FOV.positions.csv"), path("FOV.size.px.txt"), path("channel_names.txt"), emit: aligned
    path "cosmx_runAshlar.log", emit: log
    path "versions.yml", emit: versions

    script:
    """
    python ${prepare_script} \
        --data-dir ${data_dir} \
        --output-dir . \
        ${cli_arguments}

    cat <<-END_VERSIONS > versions.yml
    "${task.process}":
        spatialhub: \$(python -c "from importlib.metadata import version; print(version('spatialhub'))")
        ashlar: \$(python -c "from importlib.metadata import version; print(version('ashlar'))")
        sopa: \$(python -c "from importlib.metadata import version; print(version('sopa'))")
        spatialdata: \$(python -c "from importlib.metadata import version; print(version('spatialdata'))")
    END_VERSIONS
    """
}

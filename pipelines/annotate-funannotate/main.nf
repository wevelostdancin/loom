// pipelines/annotate-funannotate/main.nf — eukaryotic genome annotation.
// Pinned container: instruments/registry.yaml (funannotate 1.8.17).
// predict + annotate over one assembly (params.input); results published
// under ${params.outdir}/funannotate. Needs the funannotate data dir (--data).
nextflow.enable.dsl = 2

params.input = null
params.outdir = "results"
params.species = null
params.isolate = null
params.data = null

if (!params.input) {
    error "annotate-funannotate: --input is required (an assembly FASTA)"
}
if (!params.species) {
    error "annotate-funannotate: --species is required (funannotate predict --species)"
}
if (!params.data) {
    error "annotate-funannotate: --data is required (run funannotate setup first)"
}

process FUNANNOTATE {
    container 'quay.io/biocontainers/funannotate:1.8.17--pyhdfd78af_5'
    publishDir "${params.outdir}/funannotate", mode: "copy"
    cpus 8
    memory '32 GB'

    input:
    path assembly

    output:
    path '*.gbk'
    path '*.proteins.fa'

    script:
    def isolate_arg = params.isolate ? "--isolate '${params.isolate}'" : ""
    """
    export FUNANNOTATE_DATA='${params.data}'
    funannotate predict -i "$assembly" -o predict \
        --species '${params.species}' ${isolate_arg}
    funannotate annotate -i predict -o annotate
    mv annotate/annotate_results/* .
    """
}

workflow {
    assembly = Channel.fromPath(params.input, checkIfExists: true).first()
    FUNANNOTATE(assembly)
}

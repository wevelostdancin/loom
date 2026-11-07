// pipelines/annotate-bakta/main.nf — fast bacterial genome annotation (bakta).
// Pinned container: instruments/registry.yaml (bakta 1.12.2). One assembly
// in via params.input (like pipelines/mlst/main.nf); GFF/FAA/TSV are
// published under ${params.outdir}/bakta. Needs a downloaded bakta DB (--db).
nextflow.enable.dsl = 2

params.input = null
params.outdir = "results"
params.prefix = "sample"
params.db = null

if (!params.input) {
    error "annotate-bakta: --input is required (an assembly FASTA)"
}
if (!params.db) {
    error "annotate-bakta: --db is required (a downloaded bakta database, see bakta_db download)"
}

process BAKTA {
    container 'quay.io/biocontainers/bakta:1.12.2--pyhdfd78af_0'
    publishDir "${params.outdir}/bakta", mode: "copy"
    cpus 8
    memory '16 GB'

    input:
    path assembly

    output:
    path '*.gff'
    path '*.faa'
    path '*.tsv'

    script:
    """
    bakta --db '${params.db}' --output bakta --prefix '${params.prefix}' \
        "$assembly"
    mv bakta/* .
    """
}

workflow {
    assembly = Channel.fromPath(params.input, checkIfExists: true).first()
    BAKTA(assembly)
}

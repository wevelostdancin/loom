// pipelines/annotate-prokka/main.nf — bacterial genome annotation (prokka).
// Pinned container: instruments/registry.yaml (prokka 1.15.6). One assembly
// in via params.input (like pipelines/mlst/main.nf); GFF/GBK/FAA are
// published under ${params.outdir}/prokka.
nextflow.enable.dsl = 2

params.input = null
params.outdir = "results"
params.prefix = "sample"
params.genus = null
params.species = null

if (!params.input) {
    error "annotate-prokka: --input is required (an assembly FASTA)"
}

process PROKKA {
    container 'quay.io/biocontainers/prokka:1.15.6--pl5321hcbfc158_1'
    publishDir "${params.outdir}/prokka", mode: "copy"
    cpus 4
    memory '8 GB'

    input:
    path assembly

    output:
    path '*.gff'
    path '*.gbk'
    path '*.faa'

    script:
    def genus_arg = params.genus ? "--genus '${params.genus}'" : ""
    def species_arg = params.species ? "--species '${params.species}'" : ""
    """
    prokka --outdir prokka --prefix '${params.prefix}' \
        ${genus_arg} ${species_arg} \
        "$assembly"
    mv prokka/* .
    """
}

workflow {
    assembly = Channel.fromPath(params.input, checkIfExists: true).first()
    PROKKA(assembly)
}

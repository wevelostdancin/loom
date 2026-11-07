// pipelines/pan-genome-roary/main.nf — bacterial pan-genome (roary).
// Pinned container: instruments/registry.yaml (roary 3.13.0). Input is a
// directory of annotation GFFs (params.input, e.g. prokka output); tables
// and the core alignment are published under ${params.outdir}/roary.
nextflow.enable.dsl = 2

params.input = null
params.outdir = "results"
params.identity = 95
params.core_definition = 99

if (!params.input) {
    error "pan-genome-roary: --input is required (a directory of *.gff annotations)"
}

process ROARY {
    container 'quay.io/biocontainers/roary:3.13.0--pl5321hcbfc158_2'
    publishDir "${params.outdir}/roary", mode: "copy"
    cpus 4
    memory '16 GB'

    input:
    path gffs

    output:
    path 'gene_presence_absence.csv'
    path 'summary_statistics.txt'
    path 'core_gene_alignment.aln'

    script:
    """
    roary -f roary -e -n -i ${params.identity} -cd ${params.core_definition} *.gff
    mv roary/* .
    """
}

workflow {
    gffs = Channel.fromPath("${params.input}/*.gff").collect()
    ROARY(gffs)
}

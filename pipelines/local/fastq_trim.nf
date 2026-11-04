#!/usr/bin/env nextflow
// fastq-trim-local: quality/length trimming of the selected FASTQ folder.
// Runs inside the platform image with python3 only: no containers, no network.
nextflow.enable.dsl=2

params.fastq = null
params.outdir = "results"
params.min_quality = 20
params.min_length = 50

if (!params.fastq) {
    error "fastq-trim-local: --fastq is required (a FASTQ file or a directory of them)"
}

process TRIM {
    publishDir "${params.outdir}/trim", mode: "copy"
    cpus 1
    memory "1 GB"

    input:
    path fastq

    output:
    path "*.trimmed.fastq.gz", optional: true, emit: trimmed
    path "trim_stats.tsv", emit: stats

    script:
    """
    python3 ${projectDir}/bin/fastq_trim.py \
        --fastq ${fastq} \
        --min-quality ${params.min_quality} \
        --min-length ${params.min_length} \
        --outdir .
    """
}

workflow {
    TRIM(file(params.fastq))
}

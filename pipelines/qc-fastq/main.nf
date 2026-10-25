#!/usr/bin/env nextflow
nextflow.enable.dsl=2

params.samplesheet = null
params.outdir = "results"
params.min_read_length = 30
params.sample_reads = 20000

if (!params.samplesheet) {
    error "qc-fastq: --samplesheet is required"
}

process QC {
    publishDir params.outdir, mode: "copy"

    input:
    path samplesheet

    output:
    path "qc_summary.json"
    path "qc_report.html"

    script:
    """
    python3 ${projectDir}/bin/qc_fastq.py \
        --samplesheet ${samplesheet} \
        --min-read-length ${params.min_read_length} \
        --sample-reads ${params.sample_reads}
    """
}

workflow {
    QC(file(params.samplesheet))
}

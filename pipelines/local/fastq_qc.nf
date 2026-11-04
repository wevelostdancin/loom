#!/usr/bin/env nextflow
// fastq-qc-local: read-level QC of the selected FASTQ folder (or of the
// trimmed output of fastq-trim-local). python3 only: no containers, no network.
nextflow.enable.dsl=2

params.fastq = null
params.outdir = "results"
params.sample_reads = 10000

if (!params.fastq) {
    error "fastq-qc-local: --fastq is required (a FASTQ file or a directory of them)"
}

process QC {
    publishDir "${params.outdir}/qc", mode: "copy"
    cpus 1
    memory "1 GB"

    input:
    path fastq

    output:
    path "summary.tsv", emit: summary
    path "per_sample.json", emit: per_sample

    script:
    """
    python3 ${projectDir}/bin/fastq_qc.py \
        --fastq ${fastq} \
        --sample-reads ${params.sample_reads} \
        --outdir .
    """
}

workflow {
    QC(file(params.fastq))
}

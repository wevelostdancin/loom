#!/usr/bin/env nextflow
nextflow.enable.dsl=2

params.samplesheet = null
params.fasta = null
params.outdir = "results"
params.min_read_length = 30
params.de_log2fc_threshold = 1.0

if (!params.samplesheet) {
    error "synthetic-rnaseq: --samplesheet is required"
}
if (!params.fasta) {
    error "synthetic-rnaseq: --fasta is required (resolved from the reference registry)"
}

process QUANT {
    tag "$sample"
    publishDir "${params.outdir}/per_sample", mode: "copy", pattern: "*.tsv"

    input:
    tuple val(sample), path(fastq)
    path fasta

    output:
    tuple val(sample), path("qc_${sample}.tsv"), path("counts_${sample}.tsv"), emit: files

    script:
    """
    python3 ${projectDir}/bin/synthetic.py quant \
        --fastq ${fastq} \
        --reference ${fasta} \
        --sample ${sample} \
        --min-length ${params.min_read_length} \
        --qc qc_${sample}.tsv \
        --counts counts_${sample}.tsv
    """
}

process MERGE_COUNTS {
    publishDir "${params.outdir}/counts", mode: "copy"

    input:
    path count_files

    output:
    path "counts.tsv", emit: counts

    script:
    """
    python3 ${projectDir}/bin/synthetic.py merge-counts \
        --counts ${count_files} \
        --out counts.tsv
    """
}

process MERGE_QC {
    publishDir "${params.outdir}/qc", mode: "copy"

    input:
    path qc_files

    output:
    path "qc_summary.tsv", emit: qc

    script:
    """
    python3 ${projectDir}/bin/synthetic.py merge-qc \
        --qc ${qc_files} \
        --out qc_summary.tsv
    """
}

process DIFFERENTIAL {
    publishDir "${params.outdir}/differential", mode: "copy"

    input:
    path counts
    path samplesheet

    output:
    path "all_genes.tsv", emit: all_genes
    path "de_genes.tsv", emit: de_genes

    script:
    """
    python3 ${projectDir}/bin/synthetic.py diff \
        --counts ${counts} \
        --samplesheet ${samplesheet} \
        --log2fc-threshold ${params.de_log2fc_threshold} \
        --all-genes all_genes.tsv \
        --de-genes de_genes.tsv
    """
}

process REPORT {
    publishDir "${params.outdir}/differential", mode: "copy"

    input:
    path qc_summary
    path counts
    path de_genes

    output:
    path "multiqc_report.html"

    script:
    """
    python3 ${projectDir}/bin/synthetic.py report \
        --qc ${qc_summary} \
        --counts ${counts} \
        --de-genes ${de_genes} \
        --out multiqc_report.html
    """
}

workflow {
    samplesheet_file = file(params.samplesheet, checkIfExists: true)
    fasta_file = file(params.fasta, checkIfExists: true)
    sheet_dir = samplesheet_file.getParent()

    samples = Channel.fromPath(samplesheet_file)
        .splitCsv(header: true)
        .map { row ->
            def fastq = file(
                row.fastq_1.startsWith("/") ? row.fastq_1 : "${sheet_dir}/${row.fastq_1}",
                checkIfExists: true
            )
            tuple(row.sample, fastq)
        }

    QUANT(samples, fasta_file)
    MERGE_COUNTS(QUANT.out.files.map { entry -> entry[2] }.collect())
    MERGE_QC(QUANT.out.files.map { entry -> entry[1] }.collect())
    DIFFERENTIAL(MERGE_COUNTS.out.counts, samplesheet_file)
    REPORT(MERGE_QC.out.qc, MERGE_COUNTS.out.counts, DIFFERENTIAL.out.de_genes)
}

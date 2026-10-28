// pipelines/mlst/main.nf — minimal MLST step for one bacterial assembly.
// Pinned container: staphb/mlst. DRAFT: validate against a real assembly
// before promoting the pipeline manifest out of status: draft.
nextflow.enable.dsl = 2

process MLST {
    container 'staphb/mlst:2.23.0'
    cpus 1
    memory '2 GB'

    input:
    path assembly

    output:
    path 'mlst.tsv'

    script:
    """
    mlst --csv "$assembly" > mlst.tsv
    """
}

workflow {
    assembly = Channel.fromPath(params.input, checkIfExists: true).first()
    MLST(assembly)
}

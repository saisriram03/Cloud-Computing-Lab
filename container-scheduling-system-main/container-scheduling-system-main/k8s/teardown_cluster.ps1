<#
.SYNOPSIS
    Delete the kind cluster created for Phase 4 experiments.
#>
$ErrorActionPreference = "Stop"
kind delete cluster --name kind

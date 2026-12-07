param(
    [int]$Port = 58767
)

$ErrorActionPreference = 'Stop'
Start-Process "http://127.0.0.1:$Port/manage"

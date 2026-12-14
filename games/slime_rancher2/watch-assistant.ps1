param([string]$Python = '')
& (Join-Path $PSScriptRoot 'start-assistant.ps1') -Python $Python

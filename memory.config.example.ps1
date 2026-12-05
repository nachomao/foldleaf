# Copy or dot-source this file. Change MEMORY_ROOT to your own local directory.
$env:MEMORY_ROOT = Join-Path $PSScriptRoot 'local-memory'
$env:MEMORY_PORT = '8765'

# Supply MEMORY_AUTH_TOKEN separately through the process environment.
# Optional: inject MEMORY_DENIED_SECRETS separately as a JSON array of strings.
# Do not put secret values in this file.

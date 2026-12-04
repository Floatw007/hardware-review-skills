[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$toolkitRoot = Split-Path -Parent $PSScriptRoot

if (-not (Get-Command node -ErrorAction SilentlyContinue)) {
    throw 'Node.js 18 or newer is required. Install Node.js, then run this script again.'
}
if (-not (Get-Command npm -ErrorAction SilentlyContinue)) {
    throw 'npm is required. Install Node.js with npm, then run this script again.'
}

Push-Location $toolkitRoot
try {
    npm install --ignore-scripts
    if ($LASTEXITCODE -ne 0) { throw "npm install failed with exit code $LASTEXITCODE" }
    npm test
    if ($LASTEXITCODE -ne 0) { throw "Tests failed with exit code $LASTEXITCODE" }
    Write-Host 'Setup and self-tests completed.' -ForegroundColor Green
} finally {
    Pop-Location
}

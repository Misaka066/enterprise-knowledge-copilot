#requires -Version 7.0

[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
$repositoryRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$imageName = "ekc-backend-test:local"

docker build --file (Join-Path $repositoryRoot "Dockerfile.test") --tag $imageName $repositoryRoot
if ($LASTEXITCODE -ne 0) {
    throw "Backend test image build failed"
}

docker run --rm $imageName
if ($LASTEXITCODE -ne 0) {
    throw "Backend test suite failed"
}

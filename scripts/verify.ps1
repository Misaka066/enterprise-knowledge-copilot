#requires -Version 7.0

[CmdletBinding()]
param(
    [switch]$WithImages,
    [string]$DiffBaseSha
)

$ErrorActionPreference = "Stop"
$repositoryRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

function Invoke-Checked {
    param(
        [Parameter(Mandatory = $true)][scriptblock]$Command,
        [Parameter(Mandatory = $true)][string]$FailureMessage
    )

    & $Command
    if ($LASTEXITCODE -ne 0) {
        throw $FailureMessage
    }
}

Push-Location (Join-Path $repositoryRoot "backend")
try {
    Invoke-Checked { uv sync --locked } "Backend dependency sync failed"
    Invoke-Checked { uv run --locked python -m pytest -q } "Backend tests failed"
    Invoke-Checked { uv run --locked ruff check app tests scripts alembic ../infra/scripts } "Backend Ruff checks failed"
}
finally {
    Pop-Location
}

Push-Location (Join-Path $repositoryRoot "frontend")
try {
    Invoke-Checked { npm run security:check } "Frontend dependency security audit failed"
    Invoke-Checked { npm run check:fonts } "Frontend font policy failed"
    Invoke-Checked { npm run lint } "Frontend lint failed"
    Invoke-Checked { npm run test:unit } "Frontend unit tests failed"
    Invoke-Checked { npm run typecheck } "Frontend typecheck failed"
    Invoke-Checked { npm run build } "Frontend production build failed"
    Invoke-Checked { npm run check:fonts } "Built frontend font policy failed"
}
finally {
    Pop-Location
}

Push-Location $repositoryRoot
try {
    Invoke-Checked {
        docker compose -f docker-compose.yml config --quiet
    } "Production Docker Compose configuration is invalid"
    Invoke-Checked {
        docker compose -f docker-compose.yml -f docker-compose.dev.yml config --quiet
    } "Development Docker Compose configuration is invalid"
    $env:EKC_BACKEND_IMAGE = "ghcr.io/example/ekc-backend@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    $env:EKC_FRONTEND_IMAGE = "ghcr.io/example/ekc-frontend@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    $env:RELEASE_SOURCE_TREE_SHA256 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    $env:RELEASE_IMAGE_DIGEST = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    $env:CADDY_IMAGE = "ghcr.io/example/ekc-caddy@sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
    $infrastructureImages = Get-Content "infra/security/infrastructure-images.json" | ConvertFrom-Json
    foreach ($image in $infrastructureImages.PSObject.Properties) {
        [Environment]::SetEnvironmentVariable("$($image.Name.ToUpperInvariant())_IMAGE", $image.Value)
    }
    $env:RELEASE_GIT_SHA = "verify-release"
    $env:POSTGRES_PASSWORD = "verify-password"
    $env:GRAFANA_ADMIN_PASSWORD = "verify-password"
    $env:ALERT_WEBHOOK_URL = "https://alerts.invalid/verify"
    $env:CADDY_SITE_ADDRESS = "verify.local"
    $env:ACME_EMAIL = "verify@example.invalid"
    $emptyEnv = [System.IO.Path]::GetTempFileName()
    $env:EKC_ENV_FILE = $emptyEnv
    try {
        Invoke-Checked {
            docker compose --env-file $emptyEnv -f infra/compose/production.yml config --quiet
        } "Single-host production Docker Compose configuration is invalid"
    }
    finally {
        Remove-Item -Force $emptyEnv -ErrorAction SilentlyContinue
    }
    # bash -n 只解析第一个操作数,其余会被当作位置参数;必须逐个检查。
    Get-ChildItem -Path "infra/scripts" -Filter "*.sh" | ForEach-Object {
        $scriptPath = $_.FullName -replace "\\", "/"
        $scriptName = $_.Name
        Invoke-Checked {
            bash -n $scriptPath
        } "Production shell script contains syntax errors: $scriptName"
    }

    if ($DiffBaseSha -match "^0+$") {
        $diffArgs = @("4b825dc642cb6eb9a060e54bf8d69288fbee4904", "HEAD")
    }
    elseif ($DiffBaseSha) {
        $diffArgs = @("$DiffBaseSha...HEAD")
    }
    else {
        $diffArgs = @("HEAD")
    }
    Invoke-Checked { git diff --check @diffArgs } "Git diff contains whitespace errors"

    if ($WithImages) {
        Invoke-Checked {
            docker build --file backend/Dockerfile --tag ekc-backend-verify:local backend
        } "Backend production image build failed"
        Invoke-Checked {
            docker build --file frontend/Dockerfile --tag ekc-frontend-verify:local frontend
        } "Frontend production image build failed"
        Invoke-Checked {
            docker build --file frontend/Dockerfile --target development --tag ekc-frontend-dev-verify:local frontend
        } "Frontend development image build failed"
    }
}
finally {
    Pop-Location
}

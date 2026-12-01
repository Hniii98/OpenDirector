[CmdletBinding()]
param(
    [switch]$FrontendOnly,
    [switch]$BackendOnly
)

$ErrorActionPreference = 'Stop'

if ($env:OS -ne 'Windows_NT') {
    throw 'Run this script on Windows.'
}

$repoRoot = Split-Path -Parent $PSScriptRoot
$desktop = Join-Path $repoRoot 'apps\desktop'
$mediaDir = Join-Path $repoRoot 'build\desktop-media'
$app = Join-Path $desktop 'build\win-unpacked\OpenDirector.exe'
$npm = (Get-Command npm.cmd -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source

function Assert-UnpackedAppNotRunning {
    param([string]$AppPath)
    if (-not (Test-Path -LiteralPath $AppPath -PathType Leaf)) {
        return
    }
    $resolvedApp = (Resolve-Path -LiteralPath $AppPath).Path
    if (Get-Process -Name OpenDirector -ErrorAction SilentlyContinue | Where-Object Path -eq $resolvedApp) {
        throw "Close the running unpacked OpenDirector application before updating or rebuilding: $resolvedApp"
    }
}

function Resolve-UnpackedSitePackages {
    param([string]$AppPath)
    $runtime = Join-Path (Split-Path -Parent $AppPath) 'resources\runtime'
    $manifestPath = Join-Path $runtime 'manifest.json'
    if (-not (Test-Path -LiteralPath $AppPath -PathType Leaf) -or
        -not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
        throw 'The unpacked application is missing or incomplete. Run a full build first.'
    }

    $manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
    $python = Join-Path $runtime $manifest.python
    $sitePackages = Join-Path (Split-Path -Parent $python) 'Lib\site-packages'
    if (-not (Test-Path -LiteralPath $sitePackages -PathType Container)) {
        throw 'The unpacked runtime site-packages directory is missing. Run a full build first.'
    }

    $resolvedApp = (Resolve-Path -LiteralPath $AppPath).Path
    $unpacked = Split-Path -Parent $resolvedApp
    $resolvedSitePackages = (Resolve-Path -LiteralPath $sitePackages).Path
    if (-not $resolvedSitePackages.StartsWith($unpacked + '\', [StringComparison]::OrdinalIgnoreCase)) {
        throw 'The unpacked site-packages directory is outside the unpacked application.'
    }

    return @{
        App          = $resolvedApp
        SitePackages = $resolvedSitePackages
    }
}

function Sync-PackageTree {
    param(
        [string]$Source,
        [string]$Destination,
        [string[]]$ExcludeDirs = @('__pycache__')
    )
    if (-not (Test-Path -LiteralPath $Source -PathType Container)) {
        throw "Missing package source directory: $Source"
    }
    if (-not (Test-Path -LiteralPath $Destination -PathType Container)) {
        throw "Missing target package directory in unpacked runtime: $Destination"
    }
    $args = @($Source, $Destination, '/MIR', '/FFT', '/R:2', '/W:1', '/NFL', '/NDL', '/NJH', '/NJS', '/NP', '/XF', '*.pyc', '*.pyo')
    if ($ExcludeDirs.Count -gt 0) {
        $args += '/XD'
        $args += $ExcludeDirs
    }
    & robocopy @args | Out-Null
    if ($LASTEXITCODE -ge 8) {
        throw "Failed to sync $Source -> $Destination (robocopy exit code $LASTEXITCODE)."
    }
}

function Update-UnpackedFrontend {
    param([string]$SitePackages)
    $webParent = Join-Path $SitePackages 'opendirector\_bundled'
    $web = Join-Path $webParent 'web'
    if (-not (Test-Path -LiteralPath (Join-Path $web 'index.html') -PathType Leaf)) {
        throw 'The unpacked runtime has no bundled web application. Run a full build first.'
    }

    & $npm run build --prefix $repoRoot
    if ($LASTEXITCODE -ne 0) { throw 'Frontend build failed. The unpacked application was not updated.' }

    $dist = Join-Path $repoRoot 'dist'
    if (-not (Test-Path -LiteralPath (Join-Path $dist 'index.html') -PathType Leaf)) {
        throw 'The frontend build did not produce dist\index.html.'
    }

    $suffix = [guid]::NewGuid().ToString('N')
    $staged = Join-Path $webParent "web-next-$suffix"
    $backup = Join-Path $webParent "web-old-$suffix"
    try {
        Copy-Item -LiteralPath $dist -Destination $staged -Recurse
        Rename-Item -LiteralPath $web -NewName (Split-Path -Leaf $backup)
        try {
            Rename-Item -LiteralPath $staged -NewName 'web'
        } catch {
            Rename-Item -LiteralPath $backup -NewName 'web'
            throw
        }
        Remove-Item -LiteralPath $backup -Recurse -Force
    } finally {
        if (Test-Path -LiteralPath $staged) {
            Remove-Item -LiteralPath $staged -Recurse -Force
        }
    }
}

function Update-UnpackedBackend {
    param([string]$SitePackages)
    # Preserve opendirector\_bundled (web, opencode binary, skills) while syncing Python sources.
    Sync-PackageTree `
        -Source (Join-Path $repoRoot 'packages\core\src\opendirector') `
        -Destination (Join-Path $SitePackages 'opendirector') `
        -ExcludeDirs @('_bundled', '__pycache__')
    Sync-PackageTree `
        -Source (Join-Path $repoRoot 'apps\api\src\opendirector_api') `
        -Destination (Join-Path $SitePackages 'opendirector_api') `
        -ExcludeDirs @('__pycache__')
}

Assert-UnpackedAppNotRunning -AppPath $app

if ($FrontendOnly -or $BackendOnly) {
    $resolved = Resolve-UnpackedSitePackages -AppPath $app
    $updated = @()
    if ($FrontendOnly) {
        Update-UnpackedFrontend -SitePackages $resolved.SitePackages
        $updated += 'frontend'
    }
    if ($BackendOnly) {
        Update-UnpackedBackend -SitePackages $resolved.SitePackages
        $updated += 'backend'
    }
    Write-Output ("Updated ({0}). Restart: {1}" -f ($updated -join ' + '), $resolved.App)
    return
}

foreach ($tool in 'ffmpeg.exe', 'ffprobe.exe') {
    $toolPath = Join-Path $mediaDir $tool
    if (-not (Test-Path -LiteralPath $toolPath -PathType Leaf)) {
        throw "Missing $toolPath. Put the standalone Windows binaries in build\desktop-media."
    }
}

$previousMediaDir = $env:OPENDIRECTOR_FFMPEG_DIR
$previousSigningDiscovery = $env:CSC_IDENTITY_AUTO_DISCOVERY
try {
    $env:OPENDIRECTOR_FFMPEG_DIR = $mediaDir
    $env:CSC_IDENTITY_AUTO_DISCOVERY = 'false'

    if (-not (Test-Path -LiteralPath (Join-Path $desktop 'node_modules\.bin\electron-builder.cmd') -PathType Leaf)) {
        & $npm ci --prefix $desktop
        if ($LASTEXITCODE -ne 0) { throw 'Desktop dependency installation failed.' }
    }

    & $npm run prepare:runtime --prefix $desktop
    if ($LASTEXITCODE -ne 0) { throw 'Runtime build failed. Packaging was skipped.' }

    & $npm run pack --prefix $desktop
    if ($LASTEXITCODE -ne 0) { throw 'Windows unpacked build failed.' }
    if (-not (Test-Path -LiteralPath $app -PathType Leaf)) { throw "Expected desktop application at $app." }

    Write-Output "Windows application: $app"
} finally {
    $env:OPENDIRECTOR_FFMPEG_DIR = $previousMediaDir
    $env:CSC_IDENTITY_AUTO_DISCOVERY = $previousSigningDiscovery
}

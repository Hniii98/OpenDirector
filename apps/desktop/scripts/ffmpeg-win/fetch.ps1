param(
    [Parameter(Mandatory)] [string] $Destination,
    [ValidateSet('x64', 'arm64')] [string] $Arch = $(
        if ([System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture -eq [System.Runtime.InteropServices.Architecture]::Arm64) { 'arm64' } else { 'x64' }
    )
)
$ErrorActionPreference = 'Stop'
$builds = @{
    x64 = @{
        Tag = 'autobuild-2025-01-31-12-58'
        Name = 'ffmpeg-n6.1.2-21-gac60bc2bb0-win64-gpl-shared-6.1'
        Sha256 = '5d3974b72c7e0a1ce9d03da27da60195a7c9d51c74c2c1bf8103b143a2da3920'
    }
    arm64 = @{
        Tag = 'autobuild-2025-07-31-14-15'
        Name = 'ffmpeg-n6.1.2-192-g78690eba61-winarm64-gpl-shared-6.1'
        Sha256 = '4ce4ac26eb6dbaac94775741ded3cd4f4663d6d89d109871cc4d4b7468b495a8'
    }
}
$selected = $builds[$Arch]
$name = $selected.Name
$url = "https://github.com/BtbN/FFmpeg-Builds/releases/download/$($selected.Tag)/$name.zip"
New-Item -ItemType Directory -Path $Destination | Out-Null
$archive = Join-Path $Destination 'media.zip'
curl.exe --fail --silent --show-error --location --retry 3 $url --output $archive
if ($LASTEXITCODE -ne 0) { throw 'FFmpeg download failed' }
if ((Get-FileHash $archive -Algorithm SHA256).Hash -ne $selected.Sha256) {
    throw 'Unexpected FFmpeg archive digest'
}
Expand-Archive -LiteralPath $archive -DestinationPath $Destination
Move-Item (Join-Path $Destination "$name/bin") (Join-Path $Destination 'bin')
Move-Item (Join-Path $Destination "$name/LICENSE.txt") (Join-Path $Destination 'bin/LICENSE.BtbN.txt')

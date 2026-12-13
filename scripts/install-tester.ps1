# Install or update the Jarvis tester CLI on Windows PowerShell (ADR 0061).
# Usage:
#   irm https://github.com/NecturaLabs/Jarvis/releases/latest/download/install-tester.ps1 | iex
$ErrorActionPreference = "Stop"

$Repo = if ($env:JARVIS_RELEASE_REPO) { $env:JARVIS_RELEASE_REPO } else { "NecturaLabs/Jarvis" }
$WheelUrl = $env:JARVIS_TESTER_WHEEL_URL

function Ensure-Uv {
  if (Get-Command uv -ErrorAction SilentlyContinue) {
    return
  }
  Write-Host "Installing uv..."
  Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
  $localBin = Join-Path $env:USERPROFILE ".local\bin"
  if (Test-Path $localBin) {
    $env:Path = "$localBin;$env:Path"
  }
  if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    throw "uv was installed but is not on PATH. Open a new terminal and run the installer again."
  }
}

function Resolve-WheelUrl {
  if ($WheelUrl) {
    return $WheelUrl
  }
  $headers = @{ Accept = "application/vnd.github+json" }
  $release = Invoke-RestMethod -Uri "https://api.github.com/repos/$Repo/releases/latest" -Headers $headers
  $asset = $release.assets | Where-Object { $_.name -match '^jarvis_tester-.*\.whl$' } | Select-Object -First 1
  if (-not $asset) {
    throw "Could not find a jarvis_tester wheel in the latest release of $Repo."
  }
  return $asset.browser_download_url
}

Ensure-Uv
$wheel = Resolve-WheelUrl
Write-Host "Installing Jarvis tester CLI from $wheel..."
& uv tool install --python 3.14 --force $wheel
if ($LASTEXITCODE -ne 0) {
  throw "uv tool install failed with exit code $LASTEXITCODE"
}

Write-Host ""
Write-Host "Jarvis tester CLI installed."
Write-Host "Next steps:"
Write-Host "  jarvis login"
Write-Host "  jarvis"

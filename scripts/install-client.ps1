# The static site supplies the client wheel and its gateway when it builds.
& {
  $ErrorActionPreference = 'Stop'
  if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
    $env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
  }

  $url, $digest = '@WHEEL@' -split '#sha256='
  $temp = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())
  New-Item -ItemType Directory -Path $temp | Out-Null
  try {
    $wheel = Join-Path $temp ([IO.Path]::GetFileName($url))
    Invoke-WebRequest -Uri $url -OutFile $wheel -UseBasicParsing
    if ((Get-FileHash -LiteralPath $wheel -Algorithm SHA256).Hash -ne $digest) {
      throw 'Jarvis download failed its checksum. Nothing installed.'
    }
    & uv tool install --python 3.14 --reinstall-package jarvis $wheel
    if ($LASTEXITCODE -ne 0) { throw 'Jarvis installation failed.' }
  } finally {
    Remove-Item -LiteralPath $temp -Recurse -Force
  }
  $bin = & uv tool dir --bin
  if ($LASTEXITCODE -ne 0) { throw 'Could not locate the installed client.' }
  & (Join-Path $bin 'jarvis.exe') login --if-needed --server '@GATEWAY@'
  if ($LASTEXITCODE -ne 0) { throw 'Could not sign in to Jarvis.' }
  Write-Host 'Jarvis is ready. Run jarvis in your project or use jarvis acp in your editor.'
}

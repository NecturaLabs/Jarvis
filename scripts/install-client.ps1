# The static site supplies the client wheel and its gateway when it builds.
& {
  $ErrorActionPreference = 'Stop'
  $ProgressPreference = 'SilentlyContinue'
  function Download-JarvisFile($Uri, $File) {
    for ($tryNumber = 1; $tryNumber -le 3; $tryNumber++) {
      try {
        Invoke-WebRequest -Uri $Uri -OutFile $File -UseBasicParsing -TimeoutSec 120 -ErrorAction Stop
        return
      } catch {
        if ($tryNumber -eq 3) { throw }
        Start-Sleep -Seconds 1
      }
    }
  }

  $url, $digest = '@WHEEL@' -split '#sha256='
  $dest = Join-Path $env:LOCALAPPDATA "jarvis\installer\$digest"
  $temp = Join-Path $dest ([guid]::NewGuid().ToString())
  New-Item -ItemType Directory -Path $temp -Force | Out-Null
  try {
    $part = Join-Path $temp 'client.whl'
    $wheel = Join-Path $dest ([IO.Path]::GetFileName($url))
    Download-JarvisFile $url $part
    if ((Get-FileHash -LiteralPath $part -Algorithm SHA256).Hash -ne $digest) {
      throw 'Jarvis download failed its checksum. Retry from Jarvis Web.'
    }
    Move-Item -LiteralPath $part -Destination $wheel -Force
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
      $bootstrap = Join-Path $temp 'uv.ps1'
      Download-JarvisFile 'https://astral.sh/uv/install.ps1' $bootstrap
      $shell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
      Get-Content -Raw -LiteralPath $bootstrap |
        & $shell -NoProfile -NonInteractive -Command '& ([scriptblock]::Create([Console]::In.ReadToEnd()))'
      if ($LASTEXITCODE -ne 0) { throw 'Could not install uv. Install uv manually and retry.' }
      $env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
    }
    & uv --no-config tool install --no-build --python 3.14 --reinstall-package jarvis $wheel
    if ($LASTEXITCODE -ne 0) { throw 'Jarvis installation failed. Check uv and Python 3.14 platform support.' }
  } finally {
    Remove-Item -LiteralPath $temp -Recurse -Force
  }
  $bin = & uv --no-config tool dir --bin
  if ($LASTEXITCODE -ne 0) { throw 'Could not locate the installed client.' }
  $exe = Join-Path $bin 'jarvis.exe'
  if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) { throw "Expected Jarvis at $exe." }
  Write-Host "Installed Jarvis at $exe"
  $pathEntries = [Environment]::GetEnvironmentVariable('Path', 'User') -split ';'
  if ($bin -notin $pathEntries -or (Get-Command jarvis -ErrorAction SilentlyContinue).Source -ne $exe) {
    Write-Host "Put $bin first on your user PATH and restart your terminal and editor. For ACP use $exe with argument acp."
  }
  & $exe login --if-needed --server '@GATEWAY@'
  if ($LASTEXITCODE -ne 0) { throw "Jarvis is installed. To retry sign-in, run & `"$exe`" login --if-needed --server @GATEWAY@" }
  Write-Host 'Jarvis is ready. Run jarvis in your project or use jarvis acp in your editor.'
}

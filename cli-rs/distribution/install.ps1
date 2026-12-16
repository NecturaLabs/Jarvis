# jarvis-package inserts the HTTPS directory and launcher pins at signing time.
param([string]$Offline, [switch]$Migrate, [switch]$NoModifyPath, [switch]$Login)
& {
    $ErrorActionPreference = 'Stop'
    $sourceUrl = '@SOURCE@'
    # Git Bash and other emulated shells can pass their own architecture.
    $arch = Get-CimInstance -ClassName Win32_Processor -Property Architecture |
        Select-Object -First 1 -ExpandProperty Architecture
    switch ($arch) {
        9  { $target = 'x86_64-pc-windows-msvc'; $hash = '@x86_64-pc-windows-msvc@' }
        12 { $target = 'aarch64-pc-windows-msvc'; $hash = '@aarch64-pc-windows-msvc@' }
        default { throw 'This Jarvis installer needs Windows on x64 or ARM64.' }
    }
    if ($hash -cnotmatch '^[0-9a-f]{64}$') { throw 'Missing launcher pin for this platform.' }
    $temp = Join-Path $env:LOCALAPPDATA ([guid]::NewGuid().ToString())
    New-Item -ItemType Directory -Path $temp | Out-Null
    try {
        $file = Join-Path $temp 'launcher.exe'
        $path = "sha256/$hash/jarvis-launcher-$target.exe"
        $options = @('--install')
        if ($Offline) {
            Copy-Item -LiteralPath (Join-Path $Offline $path) -Destination $file
            $options += @('--offline', $Offline)
        } else {
            Add-Type -AssemblyName System.Net.Http
            $handler = [Net.Http.HttpClientHandler]::new()
            $handler.AllowAutoRedirect = $false
            $handler.UseCookies = $false
            $handler.UseDefaultCredentials = $false
            $handler.UseProxy = $false
            $http = [Net.Http.HttpClient]::new($handler)
            try {
                $http.Timeout = [TimeSpan]::FromSeconds(120)
                $http.MaxResponseContentBufferSize = 268435456
                $bytes = $http.GetByteArrayAsync("$sourceUrl/$path").GetAwaiter().GetResult()
                [IO.File]::WriteAllBytes($file, $bytes)
            } finally { $http.Dispose() }
        }
        if ((Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -ne $hash) {
            throw 'Invalid Jarvis launcher checksum.'
        }
        if ($Migrate) { $options += '--migrate' }
        if ($NoModifyPath) { $options += '--no-modify-path' }
        if ($Login) { $options += '--login' }
        & $file @options
        if ($LASTEXITCODE -ne 0) { throw 'Jarvis installation failed.' }
    } finally {
        Remove-Item -LiteralPath $temp -Recurse -Force
    }
}

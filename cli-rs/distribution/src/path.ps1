$ErrorActionPreference = 'Stop'
$bin = $env:JARVIS_BIN
$key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey('Environment')
try {
    $path = $key.GetValue('Path', '', [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
    $kind = [Microsoft.Win32.RegistryValueKind]::ExpandString
    if ($key.GetValueNames() -contains 'Path') { $kind = $key.GetValueKind('Path') }
    $entries = @($path -split ';')
    if ($env:JARVIS_PATH_ACTION -eq 'add') {
        if ($entries -contains $bin) { exit 0 }
        $newPath = if ($path) { "$bin;$path" } else { $bin }
    } else {
        $newPath = ($entries | Where-Object { $_ -ne $bin }) -join ';'
    }
    $key.SetValue('Path', $newPath, $kind)
    Write-Output 'changed'
} finally { $key.Dispose() }
# Tell Explorer to give new terminals the refreshed user environment.
Add-Type -Namespace Jarvis -Name EnvironmentChange -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("user32.dll", CharSet = System.Runtime.InteropServices.CharSet.Unicode)]
public static extern System.IntPtr SendMessageTimeout(System.IntPtr window, uint message,
    System.UIntPtr wParam, string lParam, uint flags, uint timeout, out System.UIntPtr result);
'@
$result = [UIntPtr]::Zero
[void][Jarvis.EnvironmentChange]::SendMessageTimeout(
    [IntPtr]0xffff, 0x1a, [UIntPtr]::Zero, 'Environment', 2, 2000, [ref]$result)

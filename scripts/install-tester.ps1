# Compatibility entry point for people who saved the former installer.
$ErrorActionPreference = "Stop"
if (Get-Command jarvis -ErrorAction SilentlyContinue) {
  & jarvis update
} else {
  Write-Host "Open CLI & ACP on Jarvis Web and run the installation command for your system."
}

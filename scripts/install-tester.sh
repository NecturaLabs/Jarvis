#!/bin/sh
# Compatibility entry point for people who saved the former installer.
set -eu
if command -v jarvis >/dev/null 2>&1; then
  exec jarvis update
fi
printf '%s\n' 'Open CLI & ACP on Jarvis Web and run the installation command for your system.'

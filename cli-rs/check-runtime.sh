#!/usr/bin/env bash
# Check PE imports before a hosted runner with developer tools can mask missing runtimes.
set -euo pipefail
imports=$(llvm-readobj --coff-imports "${1:?supply the executable}")
if grep -Eiq 'Name: (vcruntime|msvcp|concrt)[0-9]+[^.]*\.dll' <<<"${imports}"; then
  printf '%s\n' 'This executable requires an installed Visual C++ runtime.' >&2
  exit 1
fi

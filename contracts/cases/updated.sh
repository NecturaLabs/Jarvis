#!/bin/sh
# Stands in for `uv` and for the Python of the checkout in the cases of own-updates.json. It writes
# down each call. What a case has for the call, such as `at/python_health.1` for the first one, runs
# as a part of this, in the checkout.
PATH=/usr/bin:/bin
here='{home}'
name=${0##*/}
[ "$1" = -c ] && shift 2
echo "$0 $*" >>"${here}/calls"
[ "${UV_PROJECT_ENVIRONMENT-}" = "${PWD}/.venv" ] || exit 9
key=$(echo "${name} $*" | tr ' ' _)
times=$(grep -cxF "$0 $*" "${here}/calls")
[ -f "${here}/at/${key}.${times}" ] || exit 0
# shellcheck source=/dev/null # a case has it
. "${here}/at/${key}.${times}"

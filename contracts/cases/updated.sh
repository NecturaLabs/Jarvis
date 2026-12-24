#!/bin/sh
# Stands in for `uv` and for the updated Jarvis in the cases of own-updates.json. It writes down each
# call. What a case has for the call, such as `at/jarvis-ctl_health.1` for the first one, runs as a
# part of this, in the checkout. As with the real one, what does not run is not `ready`.
PATH=/usr/bin:/bin
here='{home}'
name=${0##*/}
case $1 in finish | -c) shift 2 ;; *) ;; esac
echo "$0 $*" >>"${here}/calls"
[ "${UV_PROJECT_ENVIRONMENT-}" = "${PWD}/.venv" ] || exit 9
key=$(echo "${name} $*" | tr ' ' _)
times=$(grep -cxF "$0 $*" "${here}/calls")
if [ -f "${here}/at/${key}.${times}" ]; then
  # shellcheck source=/dev/null # a case has it
  . "${here}/at/${key}.${times}"
fi
[ "$1" = ready ] || exit 0
for service in "$@"; do
  case ${service} in
    strata) unit=jarvis-strata.service ;;
    voice) unit=jarvis.service ;;
    *) continue ;;
  esac
  read -r state <"${here}/units/${unit}"
  [ "${state}" = active ] || exit 1
done

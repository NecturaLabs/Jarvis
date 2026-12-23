#!/bin/sh
# Stands in for `busctl`: answers from the files beside the link it is started by, and notes each question.
here=$(dirname "$0")
echo "$*" >>"${here}/asked"
for last in "$@"; do
  case ${last} in
    /*) at=$(basename "${last}") ;;
    *) ;;
  esac
done
[ -e "${here}/${at}.hangs" ] && exec sleep 60
[ -e "${here}/${at}.json" ] || {
  echo "Call failed: ${at}" >&2
  exit 1
}
exec cat "${here}/${at}.json"

#!/bin/sh
# Stands in for `systemctl` in the cases of lifecycle.json and setup.json. It keeps each unit's state
# in a file of its name in ../units and writes down every call. A unit with a file `<name>.skips`
# does not start, though the call succeeds, as when a condition fails; one with `<name>.fails` fails
# the call, and so does a verb of that name.
here=${0%/*}/..
printf '%s\n' "$*" >>"${here}/calls"
[ "$1" = --user ] || exit 9
shift
code=0
verb=
now=
for word in "$@"; do
  case ${verb}:${word} in
    *:--now) now=1 ;;
    *:--* | show:-p | show:ActiveEnterTimestamp) ;;
    :*)
      verb=${word}
      [ -f "${here}/units/${word}.fails" ] && code=1
      ;;
    is-active:*)
      state=inactive
      [ -f "${here}/units/${word}" ] && read -r state <"${here}/units/${word}"
      printf '%s\n' "${state}"
      [ "${state}" = active ] || code=3
      ;;
    show:*)
      [ -f "${here}/units/${word}.since" ] && read -r since <"${here}/units/${word}.since" && printf '%s\n' "${since}"
      ;;
    start:* | restart:*)
      if [ -f "${here}/units/${word}.fails" ]; then
        code=1
      elif [ ! -f "${here}/units/${word}.skips" ]; then
        echo active >"${here}/units/${word}"
      fi
      ;;
    enable:* | disable:*)
      if [ -f "${here}/units/${word}.fails" ]; then
        code=1
      elif [ -n "${now}" ]; then
        state=active
        [ "${verb}" = disable ] && state=inactive
        echo "${state}" >"${here}/units/${word}"
      fi
      ;;
    stop:* | reset-failed:*) echo inactive >"${here}/units/${word}" ;;
    *) ;;
  esac
done
exit "${code}"

#!/bin/sh
# Stands in for `systemctl` in the cases of lifecycle.json, setup.json, voice-restarts.json and own-
# updates.json. It keeps each unit's state in a file of its name in ../units and writes down every
# call. A unit with a file `<name>.skips` does not start, though the call succeeds, as when a
# condition fails; one with `<name>.fails` fails the call, and so does a verb of that name. One with
# `<name>.breaks` fails as many starts as that file has lines, and is `failed` then. A start also
# starts what `<name>.wants` names, unless it is told to ignore that.
here=${0%/*}/..
printf '%s\n' "$*" >>"${here}/calls"
[ "$1" = --user ] || exit 9
shift
code=0
verb=
now=
property=
alone=
case " $* " in *' --job-mode=ignore-requirements '*) alone=1 ;; *) ;; esac
for word in "$@"; do
  case ${verb}:${word} in
    *:--now) now=1 ;;
    show:--property=ActiveState) property=state ;;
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
      if [ -n "${property}" ]; then
        state=inactive
        [ -f "${here}/units/${word}" ] && read -r state <"${here}/units/${word}"
        printf '%s\n' "${state}"
        continue
      fi
      [ -f "${here}/units/${word}.since" ] && read -r since <"${here}/units/${word}.since" && printf '%s\n' "${since}"
      ;;
    start:* | restart:*)
      breaks=
      rest=
      if [ -f "${here}/units/${word}.breaks" ]; then
        while read -r line; do
          if [ -z "${breaks}" ]; then breaks=1; else rest="${rest}${line}
"; fi
        done <"${here}/units/${word}.breaks"
        printf '%s' "${rest}" >"${here}/units/${word}.breaks"
      fi
      if [ -f "${here}/units/${word}.fails" ]; then
        code=1
      elif [ -n "${breaks}" ]; then
        code=1
        echo failed >"${here}/units/${word}"
        echo "Job for ${word} failed." >&2
      elif [ ! -f "${here}/units/${word}.skips" ]; then
        echo active >"${here}/units/${word}"
        if [ -z "${alone}" ] && [ -f "${here}/units/${word}.wants" ]; then
          while read -r wanted; do
            echo active >"${here}/units/${wanted}"
          done <"${here}/units/${word}.wants"
        fi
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

#!/bin/sh
# Stands in for `systemctl` in the cases of lifecycle.json, setup.json, voice-restarts.json and own-
# updates.json. It keeps each unit's state in a file of its name in ../units and writes down every
# call. A unit with a file `<name>.skips` does not start, though the call succeeds, as when a
# condition fails; one with `<name>.fails` fails the call, and so does a verb of that name. One with
# `<name>.breaks` fails as many starts as that file has lines, and is `failed` then, and one with
# `<name>.passes` is skipped as many times, as when its check of the memory says no. A start also
# starts what `<name>.wants` names, unless it is told to ignore that. `<verb>.does` is run first.
here=${0%/*}/..
printf '%s\n' "$*" >>"${here}/calls"
[ "$1" = --user ] || exit 9
shift

# Whether the file $1 has a line left, which is taken off. A case may have no `PATH` to a program.
took() {
  [ -s "$1" ] || return 1
  {
    read -r _
    rest=
    while read -r line; do
      rest="${rest}${line}
"
    done
  } <"$1"
  printf '%s' "${rest}" >"$1"
}

# Starts the unit $1 because another one wants it.
want() {
  state=inactive
  [ -f "${here}/units/$1" ] && read -r state <"${here}/units/$1"
  [ "${state}" = active ] && return
  took "${here}/units/$1.passes" && return
  if took "${here}/units/$1.breaks"; then
    echo failed >"${here}/units/$1"
  else
    echo active >"${here}/units/$1"
  fi
}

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
      # shellcheck source=/dev/null
      [ -f "${here}/units/${word}.does" ] && . "${here}/units/${word}.does"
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
      if [ -f "${here}/units/${word}.fails" ]; then
        code=1
      elif took "${here}/units/${word}.breaks"; then
        code=1
        echo failed >"${here}/units/${word}"
        echo "Job for ${word} failed." >&2
      elif [ -f "${here}/units/${word}.skips" ]; then
        :
      elif took "${here}/units/${word}.passes"; then
        [ "${verb}" = restart ] && echo inactive >"${here}/units/${word}"
      else
        if [ -z "${alone}" ] && [ -f "${here}/units/${word}.wants" ]; then
          while read -r wanted; do want "${wanted}"; done <"${here}/units/${word}.wants"
        fi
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

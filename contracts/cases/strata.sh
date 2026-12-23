#!/bin/sh
# Stands in for `strata` in the cases of own-updates.json. It writes down the first two words of each
# call, and does what a case has for it, such as `at/strata_update_--check.1` for the first one.
PATH=/usr/bin:/bin
here='{home}'
echo "strata $1 $2" >>"${here}/calls"
times=$(grep -cxF "strata $1 $2" "${here}/calls")
if [ -f "${here}/at/strata_$1_$2.${times}" ]; then
  # shellcheck source=/dev/null # a case has it
  . "${here}/at/strata_$1_$2.${times}"
else
  echo '{"ok": true}'
fi

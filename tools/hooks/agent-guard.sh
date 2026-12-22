#!/usr/bin/env bash
# Claude Code PreToolUse hook for Bash (registered in .claude/settings.json): the mechanical part of the
# rules agents are asked to keep in AGENTS.md. It reads the hook's JSON on stdin and answers in the
# documented format (https://code.claude.com/docs/en/hooks, "PreToolUse decision control"):
#   - a refused command: exit 0 with a `permissionDecision: "deny"` and its reason, which Claude reads;
#   - a Jarvis audio command run without the silent audio environment: exit 0 with `updatedInput`
#     whose command is prefixed with it, and no permission decision, so the normal prompts still apply;
#   - anything else: exit 0 with no output, meaning no decision.
# Input that cannot be read is refused with exit 2, so the guard never passes a command it could not check.
#
# Refused: `setup|start|stop|restart` of `jarvisctl` or `jarvis` (they act on the owner's user units), their
# `run|ask|chat|speech-test` and `jarvisctl -p` unless XDG_CONFIG_HOME and XDG_STATE_HOME are set in the
# same command to a folder under a scratch root ($JARVIS_AGENT_SCRATCH, $TMPDIR, /tmp or /var/tmp),
# `pkill`, `killall`, `pgrep | xargs kill`, `git add -A`, `git add .`, `git checkout .`, `git clean`,
# `git reset --hard` and `--no-verify`.
#
# It is a guard against mistakes, not a sandbox: it reads the text of one command, with quoted strings and
# here-document bodies left out, and a command built at run time can get past it.
set -euo pipefail

input=$(cat)
if ! command=$(jq -er '.tool_input.command | strings' <<<"${input}" 2>/dev/null); then
  echo "agent-guard: no Bash command in the hook input; refusing it unchecked" >&2
  exit 2
fi

deny() {
  jq -n --arg reason "$1" '{hookSpecificOutput: {hookEventName: "PreToolUse", permissionDecision: "deny", permissionDecisionReason: $reason}}'
  exit 0
}

# What is read of a command: its text without here-document bodies and without what is inside quotes (so a
# commit message or an echoed sentence that names a forbidden command does not count as running it), where a
# quoted word with no blank in it is kept as the word (`git add "."` is `git add .`), then the text of every
# `bash -c "..."`, `sh -c '...'` and `eval "..."`, one per line behind a unit separator, to be read the same way.
unit=$'\037'
parse() {
  awk '
    function finish() {
      quote = ""
      if (out ~ /(^|[^A-Za-z0-9_.-])(bash|sh|zsh|dash)([ \t]+-[A-Za-z-]+)*[ \t]+-[A-Za-z]*c[ \t]+$/ \
        || out ~ /(^|[^A-Za-z0-9_.-])eval[ \t]+$/) {
        gsub(/\n/, " ; ", buf)
        payloads = payloads "\037" buf "\n"
      }
      out = out (buf ~ /^[^ \t\n]+$/ ? buf : "\"\"")
      buf = ""
    }
    function strip(line,    i, c) {
      for (i = 1; i <= length(line); i++) {
        c = substr(line, i, 1)
        if (quote == "") {
          if (c == "\\") { out = out c substr(line, i + 1, 1); i++ }
          else if (c == "\"" || c == "\047") { quote = c; buf = "" }
          else out = out c
        } else if (c == quote) finish()
        else if (quote == "\"" && c == "\\") { buf = buf substr(line, i + 1, 1); i++ }
        else buf = buf c
      }
      if (quote != "") buf = buf "\n"
      else out = out "\n"
    }
    {
      if (terminator != "") {
        probe = $0
        if (dash) sub(/^\t+/, "", probe)
        if (probe == terminator) terminator = ""
        next
      }
      strip($0)
      if (quote == "" && match($0, /<<-?[ \t]*["\047]?[A-Za-z_][A-Za-z0-9_]*/)) {
        word = substr($0, RSTART, RLENGTH)
        dash = (word ~ /^<<-/)
        sub(/^<<-?[ \t]*["\047]?/, "", word)
        terminator = word
      }
    }
    END { printf "%s%s", out, payloads }
  ' <<<"$1"
}

# Where a command can start: the line, after ; & | ( ` or $(, after a word of the shell that a command
# follows (`then`, `do`, `{`), then assignments and wrappers. A wrapper
# that takes only flags in front of the command: sudo, xargs and the like. One that also takes a duration,
# a priority or a signal (timeout, nice, env, stdbuf, ionice) may have up to three words before it.
word='[^[:space:];&|]+'
end='([[:space:];&|)`]|$)'
start='(^|[;&|(`]|[$][(])[[:space:]]*(([{!]|then|do|else|elif|if|while|until)[[:space:]]+)*([A-Za-z_][A-Za-z0-9_]*=([^[:space:]]*|[$][(][^)]*[)])[[:space:]]+)*'
start+="((sudo|xargs|nohup|time|exec|command|setsid)[[:space:]]+(-[^[:space:]]+[[:space:]]+)*"
start+="|(timeout|nice|env|stdbuf|ionice)[[:space:]]+(${word}[[:space:]]+){0,3})*"
# The host's `jarvisctl`, or `jarvis`, run through uv or python, with any flags (a flag may take one value)
# before it and before its command.
flags="(-[^[:space:]]+([[:space:]]+[^-[:space:];&|][^[:space:];&|]*)?[[:space:]]+)*"
runner="(uv[[:space:]]+run|([^[:space:];&|]*/)?python3?)[[:space:]]+${flags}"
program="${start}(${runner})?([^[:space:];&|]*/)?"
jarvis="${program}jarvis(ctl)?[[:space:]]+${flags}"
jarvisctl="${program}jarvisctl[[:space:]]+${flags}"
git="${start}git([[:space:]]+(-C|-c)[[:space:]]+[^[:space:]]+)*[[:space:]]+"

# The folder an XDG variable is set to in the command, with $TMPDIR written out; empty when it is not set.
assigned() {
  local value
  value=$(grep -Eo -- "(^|[[:space:];&|(\"'])$1=(\"[^\"]*\"|'[^']*'|[$][(][^)]*[)]|[^[:space:];&|)]*)" <<<"${command}" | tail -n 1 | sed -E "s/^[^=]*=//; s/^[\"']//; s/[\"']\$//" || true)
  value=${value/#\$\{TMPDIR\}/${TMPDIR:-/tmp}}
  value=${value/#\$TMPDIR/${TMPDIR:-/tmp}}
  printf '%s' "${value}"
}

scratch_roots=()
for root in "${JARVIS_AGENT_SCRATCH:-}" "${TMPDIR:-}" /tmp /var/tmp; do
  [[ -n ${root} ]] && scratch_roots+=("${root%/}")
done
under_scratch() {
  local path=$1 root
  # shellcheck disable=SC2016 # the text of a command substitution, not one to run
  [[ ${path} == '$(mktemp -d'* ]] && return 0
  [[ ${path} == /* && ${path} != *..* ]] || return 1
  for root in "${scratch_roots[@]}"; do
    [[ ${path} == "${root}"/* ]] && return 0
  done
  return 1
}

audio=false
# Checks one text (the command, or one `bash -c` payload in it), then the payloads inside it.
scan() {
  local parsed skeleton payload
  parsed=$(parse "$1")
  skeleton=$(grep -av "^${unit}" <<<"${parsed}" || true)
  matches() { grep -Eq -- "$1" <<<"${skeleton}"; }

  if matches "${jarvis}(setup|start|stop|restart)${end}"; then
    deny "These Jarvis commands act on the owner's user units and config, even with XDG folders changed: the owner runs them (run-silent skill)."
  fi

  if matches "${start}(pkill|killall)${end}" || matches "pgrep[^|]*[|][[:space:]]*xargs[[:space:]]+(sudo[[:space:]]+)?kill" || matches "kill[[:space:]]+[^;&|]*[$][(][[:space:]]*(pgrep|pidof)"; then
    deny "Never stop a process by name or pattern. Stop only a process you started, by the PID you recorded at launch: kill <pid>."
  fi

  if matches "${git}add[[:space:]]+([^;&|]*[[:space:]])?(-[A-Za-z]*A[A-Za-z]*|--all|[.]|[*])${end}"; then
    deny "Another session may share the tree: stage explicit paths with git add <path>, never -A, --all, . or *."
  fi

  if matches "${git}(clean|reset[[:space:]]+([^;&|]*[[:space:]])?--hard|checkout[[:space:]]+([^;&|]*[[:space:]])?[.])${end}"; then
    deny "These sweep up or destroy work that is not yours: undo your own changes by path (git restore <path>)."
  fi

  if matches "${git}[^;&|]*--no-verify"; then
    deny "Never skip the hooks: fix what the hook reports and commit again."
  fi

  # An audio command needs a scratch config and state folder, and the silent audio environment.
  if matches "${jarvis}(run|ask|chat|speech-test)${end}" || matches "${jarvisctl}(-p|--p(r(i(nt?)?)?)?([[:space:]=]|\$))"; then
    audio=true
    for variable in XDG_CONFIG_HOME XDG_STATE_HOME; do
      if ! under_scratch "$(assigned "${variable}")"; then
        deny "Set ${variable} in this command to a folder under the scratch directory (with XDG_CONFIG_HOME and XDG_STATE_HOME both set there), so Jarvis never reads or writes the owner's own config and state (run-silent skill)."
      fi
    done
  fi

  while IFS= read -r payload; do
    [[ -n ${payload} ]] && scan "${payload#"${unit}"}"
  done < <(grep -a "^${unit}" <<<"${parsed}" || true)
}

scan "${command}"

if "${audio}" && ! grep -Fq -- "PIPEWIRE_REMOTE=/nonexistent" <<<"${command}"; then
  silent='export PIPEWIRE_REMOTE=/nonexistent PULSE_SERVER=unix:/nonexistent SDL_AUDIODRIVER=dummy; '
  jq -n --argjson tool "$(jq -c '.tool_input' <<<"${input}")" --arg command "${silent}${command}" \
    '{hookSpecificOutput: {hookEventName: "PreToolUse", updatedInput: ($tool + {command: $command})}}'
fi
exit 0

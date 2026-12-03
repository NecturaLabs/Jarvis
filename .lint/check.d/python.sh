# Managed by lint-standards python. Do not edit; there is no project override. Update with: lint.py sync.
# shellcheck shell=bash
# Sourced by .lint/check.sh from the repository root, after .lint/lib.sh. Never exits. Checks the
# tracked *.py files only: ruff with the project's ruff.toml (which extends .lint/ruff.toml), ty with
# the project's ty.toml merged over .lint/ty/ty.toml. Set LINT_RUFF and LINT_TY when the tools are not
# on PATH.

if ruff=$(lint_tool ruff); then
  # --force-exclude keeps the project's exclude list in force for the files named here.
  lint_ruff() { lint_files '*.py' | xargs -0 -r "${ruff}" "$@" --no-cache --force-exclude; }
  lint_step "python: ruff check" lint_ruff check
  lint_step "python: ruff format" lint_ruff format --check
else
  lint_not_run "python: ruff check" ruff
  lint_not_run "python: ruff format" ruff
fi

if ty=$(lint_tool ty); then
  # ty has no `extends`: .lint/ty/ty.toml is read as its user-level configuration (XDG_CONFIG_HOME must be
  # absolute), under the project's ty.toml. The rule names in it need ty 1.0.
  lint_ty() {
    local version
    version=$("${ty}" --version)
    if [[ ! ${version} =~ ^ty\ ([0-9]+)\. ]] || ((BASH_REMATCH[1] < 1)); then
      printf 'ty 1.0 or newer is required, found: %s\n' "${version:-nothing}"
      return 1
    fi
    lint_files '*.py' | XDG_CONFIG_HOME="${PWD}/.lint" xargs -0 -r "${ty}" check --no-progress --force-exclude
  }
  lint_step "python: ty" lint_ty
else
  lint_not_run "python: ty" ty
fi

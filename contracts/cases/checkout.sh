#!/bin/sh
# Makes the checkout of a case of own-updates.json in the folder $1/jarvis, one commit behind the
# branch it follows in $1/remote. The commits are the same ones each time. Then it runs $1/begin,
# if there is one.
set -e
cd "$1"
PATH="${PATH}:/usr/bin:/bin" # a test may have cut it
unset GIT_DIR GIT_INDEX_FILE GIT_WORK_TREE
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null
export GIT_AUTHOR_NAME=Fixture GIT_AUTHOR_EMAIL=fixture@example.com
export GIT_COMMITTER_NAME=Fixture GIT_COMMITTER_EMAIL=fixture@example.com
export GIT_AUTHOR_DATE='2026-12-23T00:00:00Z' GIT_COMMITTER_DATE='2026-12-23T00:00:00Z'

# Commits everything in the folder $1 with the subject $2.
commit() {
  git -C "$1" add --all
  git -C "$1" -c commit.gpgsign=false commit --quiet --message "$2"
}

git init --quiet --initial-branch=main remote
echo old >remote/marker
printf '[project]\nversion = "0.1.0"\n' >remote/pyproject.toml
printf '.venv/\n' >remote/.gitignore
commit remote 'the first'
git clone --quiet "$1/remote" cloned
# The folder of a case may hold the environment already.
mkdir -p jarvis
mv cloned/.git cloned/marker cloned/pyproject.toml cloned/.gitignore jarvis/
rm -r cloned
echo host-rs/target/ >>jarvis/.git/info/exclude
echo new >remote/marker
printf '[project]\nversion = "0.2.0"\n' >remote/pyproject.toml
commit remote 'the next'
# shellcheck source=/dev/null # a case has it
[ ! -f begin ] || . ./begin

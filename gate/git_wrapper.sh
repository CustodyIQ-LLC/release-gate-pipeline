#!/bin/sh
# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
# CI only. ci.yml's "Git call wrapper" step installs this file as /usr/bin/git for the full suite and keeps the real git
# as /usr/bin/git.rgp-real. It writes one line per git call to /var/tmp/rgp-git-calls.log, whoever starts it and however
# (by name, by path, any environment), then runs the real git. tests/run.py reads the log (RGP_GIT_PROBE_SYSTEM_LOG) and
# fails the session when a test that touched this repository's Git metadata is not marked commit_dependent.
# Line: <ns>\t<pid>\t<cwd>\t<GIT_DIR>\t<GIT_WORK_TREE>\t<each argument followed by \037; tabs and newlines as spaces>
# (The line above this header is the shebang: an executable script must start with it, so the credit is line 2.)
{ printf '%s\t%s\t%s\t%s\t%s\t' "$(date +%s%N)" "$$" "$(pwd -P 2>/dev/null || pwd)" "${GIT_DIR:-}" "${GIT_WORK_TREE:-}"
  for a in "$@"; do printf '%s\037' "$a"; done | tr '\n\t' '  '; printf '\n'; } >> /var/tmp/rgp-git-calls.log 2>/dev/null
exec /usr/bin/git.rgp-real "$@"

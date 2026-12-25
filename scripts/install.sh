#!/usr/bin/env bash
# Install this skill folder for Claude Code and Codex by symlink.
#
#   scripts/install.sh                show the plan (dry run: changes nothing)
#   scripts/install.sh --apply        make the links
#   scripts/install.sh --with-cli     also link bin/living-picture into ~/.local/bin
#   scripts/install.sh --uninstall    plan removing every link that points to this folder (add --apply)
#   scripts/install.sh --only LIST    exactly these targets, a comma list of: claude, agents, codex, cli
#
# One canonical copy: every target is a symlink to this folder, so an edit here reaches every
# agent. A real folder, a file or a symlink that points elsewhere is never replaced: it is
# reported and skipped. Honours CLAUDE_CONFIG_DIR and CODEX_HOME. Targets:
#   claude  $CLAUDE_CONFIG_DIR/skills/living-picture  default; skipped when ~/.claude does not exist
#   agents  ~/.agents/skills/living-picture           default; Codex's documented user skills folder,
#           shared with other agents; made when ~/.agents exists, Codex has been used here, or --only names it
#   codex   $CODEX_HOME/skills/living-picture         only with --only codex, for an older Codex that
#           reads only this folder: current Codex reads both, and two links can list the skill twice
#   cli     ~/.local/bin/living-picture               with --with-cli (or --only cli)
# --uninstall looks at every target unless --only narrows it.
# Exit code: 0 when everything asked for is in place, 1 when a target could not be linked (each one says why and what to
# do), 2 for a wrong option or a folder this cannot work from.
if [ -z "${BASH_VERSION:-}" ]; then exec bash "$0" "$@"; fi  # started as `sh install.sh`, where sh is not bash
set -euo pipefail
unset CDPATH  # with it set, cd prints the folder it goes to, which would end up inside the paths found below

usage() { awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"; }  # the comment block above
fail() { printf 'install.sh: %s\n' "$1" >&2; exit 2; }

APPLY=0 UNINSTALL=0 WITH_CLI=0 ONLY="" ONLY_GIVEN=0
while [ $# -gt 0 ]; do
  case "$1" in
    --apply) APPLY=1 ;;
    --uninstall) UNINSTALL=1 ;;
    --with-cli) WITH_CLI=1 ;;
    --only)
      case "${2:-}" in ''|-*) fail "--only needs a comma list of targets: claude, agents, codex, cli" ;; esac
      ONLY="$2"; ONLY_GIVEN=1; shift ;;
    --only=*) ONLY="${1#--only=}"; ONLY_GIVEN=1 ;;
    -h|--help) usage; exit 0 ;;
    *) fail "unknown option: $1 (the options are --apply, --with-cli, --uninstall, --only LIST; --help explains them)" ;;
  esac
  shift
done

# The targets this run looks at. A typo must fail loudly: an unknown name would otherwise do nothing and look like success.
if [ "$ONLY_GIVEN" = 1 ]; then
  [ -n "$ONLY" ] || fail "--only needs a comma list of targets: claude, agents, codex, cli"
  TARGETS=""
  set -f; old_ifs="$IFS"; IFS=,
  for t in $ONLY; do
    case "$t" in
      claude|agents|codex|cli) TARGETS="$TARGETS $t" ;;
      '') fail "--only: empty name in '$ONLY'" ;;
      *) fail "--only: unknown target '$t' (the targets are claude, agents, codex, cli)" ;;
    esac
  done
  IFS="$old_ifs"; set +f
elif [ "$UNINSTALL" = 1 ]; then
  TARGETS="claude agents codex cli"  # removal only ever touches links to this folder, so look everywhere
else
  TARGETS="claude agents"
fi
if [ "$WITH_CLI" = 1 ]; then TARGETS="$TARGETS cli"; fi
want() { case " $TARGETS " in *" $1 "*) return 0 ;; esac; return 1; }

# This script's real folder, even when it is reached through a symlinked skill folder.
self="$0"
while [ -L "$self" ]; do
  dir="$(cd -P "$(dirname "$self")" && pwd -P)"
  self="$(readlink "$self")"
  case "$self" in /*) ;; *) self="$dir/$self" ;; esac
done
SRC="$(cd -P "$(dirname "$self")/.." && pwd -P)"
NAME="living-picture"
if [ ! -f "$SRC/SKILL.md" ]; then
  fail "$SRC has no SKILL.md; run the script where it is, inside the skill folder: bash FOLDER/scripts/install.sh"
fi
case "${HOME:-}" in
  /*) ;;
  *) fail "HOME is not set to your home folder, so there is nowhere to install to; run this from your own terminal" ;;
esac

CLAUDE_HOME="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
CODEX_DIR="${CODEX_HOME:-$HOME/.codex}"
AGENTS_DIR="$HOME/.agents"
CLI_DIR="$HOME/.local/bin"
CHANGES=0 SKIPPED=0 FAILED=0 HERE_CLAUDE=0 HERE_AGENTS=0 HERE_CODEX=0

say() { printf '%s\n' "$*"; }
# a path as it can be pasted into a command (printf %q turns Chinese names into octal codes)
quoted() { printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"; }

# The physical path of a file or folder, following symlinks; empty when it does not resolve.
real() {
  local p="$1" t n=0
  while [ -L "$p" ] && [ "$n" -lt 40 ]; do
    t="$(readlink "$p")"
    case "$t" in /*) p="$t" ;; *) p="$(dirname "$p")/$t" ;; esac
    n=$((n + 1))
  done
  if [ -d "$p" ]; then
    (cd -P "$p" 2>/dev/null && pwd -P) || true
  elif [ -e "$p" ]; then
    local d
    d="$(cd -P "$(dirname "$p")" 2>/dev/null && pwd -P)" || return 0
    printf '%s/%s\n' "$d" "$(basename "$p")"
  fi
  return 0
}

# run WHY COMMAND...: do it, or print it in a dry run. A command that fails leaves its own words on stderr; WHY says what
# to do, and the other targets go on.
run() {
  local why="$1"; shift
  if [ "$APPLY" = 1 ]; then
    if "$@"; then CHANGES=$((CHANGES + 1)); return 0; fi
    printf 'install.sh: %s\n' "$why" >&2
    FAILED=$((FAILED + 1))
    return 1
  else
    CHANGES=$((CHANGES + 1))
    printf '         would run:'
    printf ' %q' "$@"
    printf '\n'
  fi
}

here() {  # remember which Codex folders lead here, to warn about a double listing
  case "$1" in claude) HERE_CLAUDE=1 ;; agents) HERE_AGENTS=1 ;; codex) HERE_CODEX=1 ;; esac
}

# link LABEL WHY_NOT DEST TARGET: make DEST a symlink to TARGET unless something is already there.
# WHY_NOT is empty when the agent is set up, otherwise the reason this target is skipped.
link() {
  local label="$1" why_not="$2" dest="$3" target="$4"
  if [ -n "$why_not" ]; then
    say "skip     $label: $why_not; nothing to do"
    return 0
  fi
  if [ -L "$dest" ]; then
    if [ -n "$(real "$dest")" ] && [ "$(real "$dest")" = "$(real "$target")" ]; then
      say "ok       $label: $dest already links here"
      here "$label"
    else
      if [ -e "$dest" ]; then
        say "skip     $label: $dest is a symlink to $(readlink "$dest"), not to this folder; left alone, so that one stays in use"
      else
        say "skip     $label: $dest is a symlink to $(readlink "$dest"), which is not there (moved or deleted?); left alone"
      fi
      say "         To use this folder instead: rm $(quoted "$dest"), then run this again"
      SKIPPED=$((SKIPPED + 1))
    fi
    return 0
  fi
  if [ -e "$dest" ]; then
    if [ "$(real "$dest")" = "$(real "$target")" ]; then
      say "ok       $label: $dest is this folder"
      here "$label"
    else
      say "skip     $label: $dest already exists (a real folder or file, not a link here); left alone, so that one stays in use"
      say "         To use this folder instead, move it out of the skills folder, for example: mv $(quoted "$dest") $(quoted "$HOME/$NAME-old"), then run this again"
      SKIPPED=$((SKIPPED + 1))
    fi
    return 0
  fi
  say "link     $label: $dest -> $target"
  local dir
  dir="$(dirname "$dest")"
  if [ ! -d "$dir" ]; then
    run "$label was not linked: the folder $dir could not be made; check its permissions, and that no file has that name" \
      mkdir -p "$dir" || return 0
  fi
  run "$label was not linked: check the permissions of $dir" ln -s "$target" "$dest" || return 0
  here "$label"
}

# unlink_ours LABEL DEST TARGET: remove DEST only if it is a symlink resolving to TARGET.
unlink_ours() {
  local label="$1" dest="$2" target="$3"
  if [ -L "$dest" ]; then
    if [ -n "$(real "$dest")" ] && [ "$(real "$dest")" = "$(real "$target")" ]; then
      say "remove   $label: $dest (a link here; the folder itself is untouched)"
      # rm without -r on a symlink removes only the link
      run "$label was not removed: check the permissions of $(dirname "$dest")" rm "$dest" || return 0
    else
      say "skip     $label: $dest points to $(readlink "$dest"), not here; left alone"
      SKIPPED=$((SKIPPED + 1))
    fi
  elif [ -e "$dest" ]; then
    say "skip     $label: $dest is not a symlink (perhaps this very folder); left alone"
    SKIPPED=$((SKIPPED + 1))
  else
    say "ok       $label: nothing at $dest"
  fi
}

# Signs that Codex has really been used here. A bare $CODEX_HOME is not one: even `codex --version` creates it.
codex_used=0
if [ -d "$CODEX_DIR/skills" ] || [ -d "$CODEX_DIR/sessions" ] || [ -f "$CODEX_DIR/config.toml" ]; then codex_used=1; fi
why_claude="" why_codex="" why_agents=""
[ -d "$CLAUDE_HOME" ] || why_claude="no $CLAUDE_HOME here (Claude Code not set up)"
[ -d "$CODEX_DIR" ] || why_codex="no $CODEX_DIR here (Codex not set up)"
if [ ! -d "$AGENTS_DIR" ] && [ "$codex_used" = 0 ] && [ "$ONLY_GIVEN" = 0 ]; then
  why_agents="no $AGENTS_DIR and no sign that Codex has been used here (--only agents makes it anyway)"
fi

if [ "$APPLY" = 1 ]; then mode="applying"; else mode="dry run (nothing changes; add --apply to do it)"; fi
say "living-picture install: $SRC"
say "mode: $([ "$UNINSTALL" = 1 ] && printf 'uninstall, ' || true)$mode; targets: $(printf '%s' "${TARGETS# }")"

if [ "$UNINSTALL" = 1 ]; then
  if want claude; then unlink_ours claude "$CLAUDE_HOME/skills/$NAME" "$SRC"; fi
  if want agents; then unlink_ours agents "$AGENTS_DIR/skills/$NAME" "$SRC"; fi
  if want codex; then unlink_ours codex "$CODEX_DIR/skills/$NAME" "$SRC"; fi
  if want cli; then unlink_ours cli "$CLI_DIR/$NAME" "$SRC/bin/$NAME"; fi
else
  if want claude; then link claude "$why_claude" "$CLAUDE_HOME/skills/$NAME" "$SRC"; fi
  if want agents; then link agents "$why_agents" "$AGENTS_DIR/skills/$NAME" "$SRC"; fi
  if want codex; then link codex "$why_codex" "$CODEX_DIR/skills/$NAME" "$SRC"; fi
  if want cli; then
    [ -x "$SRC/bin/$NAME" ] || say "note     cli: $SRC/bin/$NAME is not executable (chmod +x it)"
    link cli "" "$CLI_DIR/$NAME" "$SRC/bin/$NAME"
    case ":$PATH:" in
      *":$CLI_DIR:"*) ;;
      *)
        profile="~/.zprofile"
        case "${SHELL:-}" in */bash) if [ "$(uname)" = Darwin ]; then profile="~/.bash_profile"; else profile="~/.profile"; fi ;; esac
        say "note     cli: $CLI_DIR is not on PATH; add to $profile: export PATH=\"\$HOME/.local/bin:\$PATH\", then open a new terminal" ;;
    esac
  fi
  # the other folder may already lead here from an earlier install, so look at both
  if [ "$HERE_AGENTS" = 0 ] && [ -n "$(real "$AGENTS_DIR/skills/$NAME")" ] && [ "$(real "$AGENTS_DIR/skills/$NAME")" = "$SRC" ]; then HERE_AGENTS=1; fi
  if [ "$HERE_CODEX" = 0 ] && [ -n "$(real "$CODEX_DIR/skills/$NAME")" ] && [ "$(real "$CODEX_DIR/skills/$NAME")" = "$SRC" ]; then HERE_CODEX=1; fi
  if [ "$HERE_AGENTS" = 1 ] && [ "$HERE_CODEX" = 1 ]; then
    say "note     Codex reads both $AGENTS_DIR/skills and $CODEX_DIR/skills; with both leading here it may list $NAME twice."
    say "         Keep one: scripts/install.sh --uninstall --only codex --apply"
  fi
fi

if [ "$CHANGES" = 0 ] && [ "$FAILED" = 0 ]; then
  say "nothing to change ($SKIPPED skipped)."
elif [ "$APPLY" = 1 ] && [ "$UNINSTALL" = 1 ]; then
  say "done: $CHANGES link(s) removed, $SKIPPED skipped, $FAILED failed."
elif [ "$APPLY" = 1 ]; then
  say "done: $CHANGES change(s), $SKIPPED skipped, $FAILED failed."
else
  say "$CHANGES change(s) planned, $SKIPPED skipped. Run again with --apply to make them."
fi
if [ "$APPLY" = 1 ] && [ "$UNINSTALL" = 0 ]; then
  if [ "$HERE_CLAUDE" = 1 ]; then say "In Claude Code: /$NAME (picked up live)."; fi
  if [ "$HERE_AGENTS" = 1 ] || [ "$HERE_CODEX" = 1 ]; then say "In Codex: \$$NAME or /skills."; fi
  if [ "$HERE_CLAUDE$HERE_AGENTS$HERE_CODEX" = 000 ] && [ "$SKIPPED" = 0 ] && [ "$FAILED" = 0 ] && [ "$TARGETS" != " cli" ]; then
    say "No agent uses the skill yet: neither Claude Code nor Codex has been set up here. Start one of them once, then run this again."
  fi
  if [ "$SKIPPED" != 0 ]; then
    printf 'install.sh: %s target(s) still lead somewhere else; the lines marked "skip" say what to do\n' "$SKIPPED" >&2
  fi
fi
if [ "$FAILED" != 0 ]; then exit 1; fi
if [ "$SKIPPED" != 0 ] && [ "$APPLY" = 1 ] && [ "$UNINSTALL" = 0 ]; then exit 1; fi
exit 0

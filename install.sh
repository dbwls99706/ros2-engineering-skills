#!/usr/bin/env bash
set -euo pipefail

# Empty when bash reads this script from standard input or from -c; then the
# checkout is the current directory.
SCRIPT="${BASH_SOURCE[0]:-}"
# Without CDPATH, which would let cd enter another directory of the same name.
ROOT_DIR="$(CDPATH='' cd -- "$(dirname -- "$SCRIPT")" && pwd)"
# A command substitution drops the newlines a directory name ends in.
if [[ ! "$ROOT_DIR/$(basename -- "$SCRIPT")" -ef "${SCRIPT:-.}" ]]; then
  echo "error: cannot tell the directory of this checkout from ${SCRIPT:-the current directory}" >&2
  exit 2
fi
# The Python the bundle's scripts need (README.md), as in install.ps1.
MINIMUM_PYTHON="3.10"
TARGET="${HOME}/.agents/skills/ros2-engineering-skills"
MODE="copy"
FORCE=0
DISCARD=0
DRY_RUN=0

usage() {
  cat <<'USAGE'
Usage: ./install.sh [OPTIONS]

Install this checkout as an Agent Skill.

Options:
  --target PATH  Installation path
  --link         Create a symbolic link instead of copying files
  --force        Replace an existing target; files that were changed or added
                 there are kept in a backup, whose path is printed
  --discard-local-changes
                 With --force: delete those files too
  --dry-run      Print the planned operation without changing files
  -h, --help     Show this help

Symbolic-link targets are never replaced; pass the resolved path instead.
The target may not be this checkout, lie inside it or contain it, also when a
link, a mount of the checkout or of a directory above it, or another letter
case hides that.
--force only replaces an existing ros2-engineering-skills installation
(SKILL.md naming this skill plus references/, and an INSTALL_PROVENANCE.json,
when present, that is a regular file describing this skill); client
configuration directories such as ~/.claude or a skills/ parent are never
removed, and neither is a target with a .git entry: update such a checkout
with git pull instead.

The previous installation is deleted only when the record it carries
(LEGACY_INSTALL.json, or INSTALL_PROVENANCE.json) or the new copy accounts for
every file in it, except caches and other generated files. Otherwise, or when
that cannot be told, as for a copy without a record, it is moved to a
.ros2-engineering-skills-backup-XXXXXX directory above the skills/ directory,
or stays next to the target when that is not possible.

The new copy or link is built and checked next to the target and replaces
it only after it passes, so a failed run keeps the previous installation.
Installers writing to the same parent directory take turns through a
.ros2-engineering-skills.install-lock directory there; a lock left behind by
an interrupted run is reported and has to be removed by hand.
USAGE
}

while (($#)); do
  case "$1" in
    --target)
      [[ -n "${2:-}" ]] || { echo "error: --target requires a path" >&2; exit 2; }
      TARGET="$2"
      shift 2
      ;;
    --link)
      MODE="link"
      shift
      ;;
    --force)
      FORCE=1
      shift
      ;;
    --discard-local-changes)
      DISCARD=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "error: unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ "$DISCARD" -eq 1 && "$FORCE" -ne 1 ]]; then
  echo "error: --discard-local-changes requires --force" >&2
  exit 2
fi

# Refused only once it is absolute: the newline can come from the current
# directory. The command substitutions here and below would drop it at the end
# of a name and go on with another directory.
TARGET="$(python3 - "$TARGET" <<'PY'
import os
import sys
target = os.path.abspath(os.path.expanduser(sys.argv[1]))
if '\n' in target:
    print('error: a target path with a newline in it is not supported', file=sys.stderr)
    sys.exit(2)
print(target)
PY
)"
HOME_DIR="$(python3 - <<'PY'
import os
print(os.path.abspath(os.path.expanduser('~')))
PY
)"

case "$TARGET" in
  /|"$HOME_DIR"|"$ROOT_DIR"|"$ROOT_DIR"/*)
    echo "error: refusing unsafe target: $TARGET" >&2
    exit 2
    ;;
esac

refuse_replace() {
  echo "error: refusing to replace $TARGET: $1" >&2
  exit 1
}

refuse_unsafe() {
  echo "error: refusing unsafe target: $TARGET: $1" >&2
  exit 2
}

# Ends with 0 when directory $2 is not directory $1 and does not lie inside it,
# with 1 when it does and with 2 when that cannot be told. -ef compares device
# and inode and "cd -P .." enters the real parent, so a link, a bind mount, a
# leading // or another letter case hides nothing. install.ps1 takes the same steps.
outside() (
  [[ "$1" -ef "$1" ]] && cd -P -- "$2" || exit 2
  until [[ . -ef "$1" ]]; do
    case "$PWD" in /|//) exit 0 ;; esac
    cd -P .. || exit 2
  done
  exit 1
)

require_outside() {
  local status=0
  outside "$1" "$2" || status=$?
  if [[ "$status" -eq 1 ]]; then
    refuse_unsafe "$3"
  elif [[ "$status" -ne 0 ]]; then
    refuse_unsafe "it cannot be compared with this checkout ($ROOT_DIR)"
  fi
}

# The target and this checkout must be separate directories: replacing the
# target deletes it, and a copy never takes .git along.
check_separate() {
  local place="$TARGET"
  # The nearest directory that exists decides for a target that does not.
  while [[ ! -d "$place" ]]; do
    place="$(dirname -- "$place")"
  done
  require_outside "$ROOT_DIR" "$place" "it is this checkout, or lies inside it ($ROOT_DIR)"
  if [[ -d "$TARGET" ]]; then
    require_outside "$TARGET" "$ROOT_DIR" "it contains this checkout ($ROOT_DIR)"
  fi
  if [[ "$TARGET" -ef "$HOME_DIR" ]]; then
    refuse_unsafe "it is the home directory"
  fi
}

# Decides whether TARGET may be created or replaced. It runs before --dry-run,
# so a rehearsal cannot pass where the real run would refuse, and again under
# the installer lock right before the previous installation is moved aside.
check_target() {
  local resolved manifest problem rel place closed repository=""
  if [[ -L "$TARGET" ]]; then
    resolved="$(python3 - "$TARGET" <<'PY'
import os
import sys
print(os.path.realpath(sys.argv[1]))
PY
)"
    echo "error: target is a symbolic link to $resolved; refusing to replace it." >&2
    if [[ "$TARGET" -ef "$ROOT_DIR" || -e "$TARGET/.git" || -L "$TARGET/.git" ]]; then
      echo "The link leads to a checkout, not to a copy: update that checkout itself (git pull), or remove the link explicitly to install a copy." >&2
    else
      echo "Re-run with --target $resolved to update the linked installation, or remove the link explicitly." >&2
    fi
    exit 1
  fi
  check_separate
  if [[ ! -e "$TARGET" ]]; then
    return 0
  fi
  # Another checkout, or a linked worktree, whose .git is a file.
  if [[ -e "$TARGET/.git" || -L "$TARGET/.git" ]]; then
    refuse_replace "it holds a .git entry, so it is a Git checkout; update that checkout with git pull or choose another target"
  fi
  if [[ "$FORCE" -ne 1 ]]; then
    echo "error: target already exists: $TARGET (use --force to replace it)" >&2
    exit 1
  fi
  # --force replaces a previous installation of this skill and nothing else,
  # never a mistyped parent such as ~/.claude/skills or ~/.claude (settings,
  # transcripts, other skills).
  case "$(basename -- "$TARGET")" in
    skills|.claude|.codex|.cursor|.gemini|.agents|.config)
      refuse_replace "client configuration directory"
      ;;
  esac
  case "$TARGET" in
    "$HOME_DIR"/.*)
      rel="${TARGET#"$HOME_DIR"/}"
      if [[ "$rel" != */* ]]; then
        refuse_replace "client configuration directory"
      fi
      ;;
  esac
  if [[ ! -d "$TARGET" || ! -f "$TARGET/SKILL.md" || ! -d "$TARGET/references" ]] ||
     ! grep -q '^name: ros2-engineering-skills$' "$TARGET/SKILL.md"; then
    refuse_replace "not an existing ros2-engineering-skills installation"
  fi
  # The identity rule of install_skill.py --verify, imported rather than
  # copied: a manifest that is a symlink (even a dangling one), not a regular
  # file, unreadable, not schema 1 by exact type, or that names another skill
  # never authorises replacing the directory. A check that cannot run refuses.
  # Both modules must be in this checkout: -I leaves out PYTHONPATH and the
  # current directory, but not a module of that name in the installed Python.
  manifest="$TARGET/INSTALL_PROVENANCE.json"
  if [[ -e "$manifest" || -L "$manifest" ]]; then
    problem="the manifest could not be checked"
    [[ ! -f "$ROOT_DIR/scripts/install_skill.py" || ! -f "$ROOT_DIR/scripts/validate_skill.py" ]] ||
      problem="$(python3 -I -B - "$manifest" "$ROOT_DIR/scripts" <<'PROVENANCE'
import sys
sys.path.insert(0, sys.argv[2])
from install_skill import identity_errors, read_manifest
manifest, errors = read_manifest(sys.argv[1])
print("; ".join(errors if manifest is None else identity_errors(manifest)))
PROVENANCE
)" || problem="the manifest could not be checked"
    if [[ -n "$problem" ]]; then
      refuse_replace "provenance manifest does not describe this skill ($problem)"
    fi
  fi
  # The .git of a linked worktree is a file that names the directory with its
  # history, and a .git that is a link leads to that directory. It can lie in
  # the target although this checkout does not.
  if [[ -f "$ROOT_DIR/.git" ]]; then
    { IFS= read -r repository || true; } <"$ROOT_DIR/.git" ||
      refuse_unsafe "it cannot be compared with this checkout ($ROOT_DIR)"
    repository="${repository#gitdir: }"
    [[ "$repository" == /* ]] || repository="$ROOT_DIR/$repository"
  elif [[ -L "$ROOT_DIR/.git" ]]; then
    repository="$ROOT_DIR/.git"
  fi
  if [[ -n "$repository" ]]; then
    # A directory that cannot be entered lies where its parent does.
    repository="$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$repository")"
    place="$repository"
    closed="$repository"
    until [[ -d "$place/." ]]; do
      closed="$place"
      place="$(dirname -- "$place")"
    done
    if [[ -d "$closed" ]]; then
      require_outside "$TARGET" "$place" "it contains the repository of this checkout ($repository)"
    else
      repository=""  # nothing is there
    fi
  fi
  # This checkout or its repository can be mounted somewhere below the target,
  # where no parent of it shows that; deleting the previous installation would
  # go through. A find that is missing or does not know -samefile does not even
  # find itself.
  if [[ -z "$(find "$ROOT_DIR/." -prune -type d -samefile "$ROOT_DIR/.")" ]]; then
    refuse_unsafe "it cannot be compared with this checkout ($ROOT_DIR): find -samefile does not work"
  fi
  if [[ -n "$(find "$TARGET" -type d -samefile "$ROOT_DIR/." 2>/dev/null)" ]]; then
    refuse_unsafe "it contains this checkout ($ROOT_DIR)"
  fi
  # A search of its own: in one find a repository that cannot be looked up
  # would hide this checkout too.
  if [[ -n "$repository" && -n "$(find "$TARGET" -type d -samefile "$closed" 2>/dev/null)" ]]; then
    refuse_unsafe "it contains the repository of this checkout ($repository)"
  fi
}

# One line about the files of the installation $1 that neither its own record
# nor the new copy $2 has. Only the answer NO_LOCAL_FILES of a check that ran
# allows deleting it.
NO_LOCAL_FILES="no local files"
local_files() {
  local answer=""
  answer="$(python3 -B -E "$ROOT_DIR/scripts/install_skill.py" --local-files "$1" "$2" 2>/dev/null | tail -n 1)" || true
  printf '%s\n' "${answer:-its files could not be compared with what was installed}"
}

warn_about_hooks() {
  # The layout that scripts/install_skill.py records; claude_hook.py reads it too.
  # -I: a json.py in the current directory is not Python's.
  if python3 -I - "$1/INSTALL_PROVENANCE.json" 2>/dev/null <<'PY'
import json
import sys
with open(sys.argv[1], encoding='utf-8') as handle:
    sys.exit(json.load(handle).get('layout') != 'knowledge-only')
PY
  then
    echo "warning: the previous installation is a hook-free copy from scripts/install_skill.py. This one" \
      "holds the whole checkout with .claude-plugin/ and hooks/, which a client may register;" \
      "to stay without hooks, update with scripts/install_skill.py instead." >&2
  fi
}

check_target

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "mode=$MODE"
  echo "source=$ROOT_DIR"
  echo "target=$TARGET"
  echo "force=$FORCE"
  if [[ -e "$TARGET" ]]; then
    answer="$(local_files "$TARGET" "$ROOT_DIR")"
    if [[ "$answer" == "$NO_LOCAL_FILES" ]]; then
      echo "previous=deleted ($answer)"
    elif [[ "$DISCARD" -eq 1 ]]; then
      echo "previous=deleted, local files included ($answer)"
    else
      echo "previous=kept in a backup ($answer)"
    fi
    warn_about_hooks "$TARGET"
  fi
  exit 0
fi

# The replacement is a transaction, as in scripts/install_skill.py: build the
# new copy or link in a staging directory next to the target, check it, move
# the previous installation aside, move the new one into place, and only then
# delete the previous one or, when it holds local files, keep it. Every move up
# to there stays inside one parent directory, so it is a rename(2). The
# exception is a previous installation in a lower layer of an overlayfs, such as
# one a container image came with: the kernel refuses to rename that directory
# (EXDEV), and mv copies it instead.
PARENT="$(dirname -- "$TARGET")"
LOCK="$PARENT/.ros2-engineering-skills.install-lock"
LOCK_HELD=""
STAGE=""
BACKUP_ROOT=""
KEPT=""
# How far the replacement is, for cleanup(). A signal is handled only after the
# running command returns, so the step that the name says may or may not have
# happened: aside, swap, decide, delete. It is cleared only when nothing is left
# to undo and the user knows where everything is.
STEP=""
PREVIOUS=""

# Each signal trap calls this itself instead of leaving it to the EXIT trap: a
# second signal that arrives before the first line has run then starts a cleanup
# of its own, which runs to the end, where an "exit" would end the first one.
# That is no rare case. Bash sends a SIGHUP that hits a command substitution to
# the whole process group again, and a closed terminal can send two.
cleanup() {
  # Neither a second signal nor a message that a closed terminal does not take
  # may stop this halfway.
  trap '' HUP INT PIPE TERM
  trap - EXIT
  local status="$1" place
  set +e
  case "$STEP" in
    aside|swap)
      if [[ ! -e "$BACKUP_ROOT/previous" ]]; then
        rmdir -- "$BACKUP_ROOT" 2>/dev/null || true
      elif [[ -e "$TARGET" || -L "$TARGET" ]]; then
        if [[ "$STEP" == "aside" ]]; then
          half_moved
        else
          echo "warning: interrupted after the new installation was moved into place; the previous installation is kept at $BACKUP_ROOT/previous" >&2
        fi
      elif mv -- "$BACKUP_ROOT/previous" "$TARGET"; then
        rmdir -- "$BACKUP_ROOT" 2>/dev/null || true
        echo "error: interrupted; the previous installation was restored at $TARGET" >&2
      else
        echo "error: interrupted; the previous installation is preserved at $BACKUP_ROOT/previous" >&2
      fi
      ;;
    decide)
      for place in "$KEPT" "$BACKUP_ROOT"; do
        if [[ -n "$place" ]] && ! rmdir -- "$place" 2>/dev/null && [[ -e "$place/previous" ]]; then
          echo "warning: interrupted after the new installation was moved into place; the previous installation is kept at $place/previous" >&2
        fi
      done
      ;;
    delete)
      if [[ -e "$BACKUP_ROOT" ]]; then
        echo "warning: interrupted while the previous installation was being deleted: $BACKUP_ROOT" >&2
      fi
      ;;
  esac
  if [[ -n "$STAGE" ]]; then
    rm -rf -- "$STAGE" || true
  fi
  if [[ -n "$LOCK_HELD" ]]; then
    rmdir -- "$LOCK" 2>/dev/null || true
  fi
  exit "$status"
}

# Where mv has to copy (see above) it can fail or be stopped between the first
# file it copied and the last one it deleted.
half_moved() {
  echo "error: the previous installation was not moved aside completely: compare $TARGET with $BACKUP_ROOT/previous, and delete neither before you have every file" >&2
}

unchanged() {
  if [[ -n "$PREVIOUS" ]]; then
    echo "the previous installation at $TARGET was left unchanged" >&2
  fi
  exit 1
}

trap 'cleanup "$?"' EXIT
trap 'cleanup 129' HUP
trap 'cleanup 130' INT
trap 'cleanup 143' TERM

mkdir -p -- "$PARENT"
# mkdir is atomic: the same lock directory install_skill.py takes.
if ! mkdir -m 700 -- "$LOCK" 2>/dev/null; then
  if [[ -e "$LOCK" || -L "$LOCK" ]]; then
    echo "error: another installation or stale lock exists: $LOCK (remove it if no installer is running)" >&2
  else
    echo "error: cannot create the installer lock $LOCK" >&2
  fi
  exit 1
fi
LOCK_HELD=1
if [[ -e "$TARGET" ]]; then
  PREVIOUS=1
fi

STAGE="$(mktemp -d "$PARENT/.skill-install-XXXXXX")"
NEW="$STAGE/new"
if [[ "$MODE" == "link" ]]; then
  if ! ln -s -- "$ROOT_DIR" "$NEW"; then
    echo "error: could not create the staged link to $ROOT_DIR" >&2
    unchanged
  fi
else
  mkdir -- "$NEW"
  # After the repository and virtual environments: the names that
  # scripts/install_skill.py (IGNORES) counts as generated. A test run in the
  # checkout can also change them while they are read.
  if ! tar -C "$ROOT_DIR" \
      --exclude='.git' \
      --exclude='.venv' \
      --exclude='venv' \
      --exclude='__pycache__' \
      --exclude='*.pyc' \
      --exclude='.pytest_cache' \
      --exclude='.coverage' \
      --exclude='.DS_Store' \
      --exclude='*.swp' \
      --exclude='*.swo' \
      --exclude='*~' \
      --exclude='.mypy_cache' \
      --exclude='.hypothesis' \
      --exclude='coverage.xml' \
      --exclude='htmlcov' \
      -cf - . | tar -C "$NEW" -xf -; then
    echo "error: copying $ROOT_DIR into the staging directory failed" >&2
    unchanged
  fi
fi

[[ -f "$NEW/SKILL.md" ]] || { echo "error: SKILL.md was not installed" >&2; unchanged; }
[[ -d "$NEW/references" ]] || { echo "error: references/ was not installed" >&2; unchanged; }
grep -q '^name: ros2-engineering-skills$' "$NEW/SKILL.md" || {
  echo "error: installed SKILL.md has an unexpected name" >&2
  unchanged
}
# A copy must be able to run: every bundled script imports, and every bundled
# command-line tool starts. A link points at this checkout itself. The check
# runs python3, as the hooks do (hooks/hooks.json); a python3 older than the
# bundle needs is named instead, as install.ps1 names it. The last line of the
# form X.Y.Z counts, so a wrapper's notice does not hide the version.
if [[ "$MODE" == "copy" && -d "$NEW/scripts" ]]; then
  PY_VERSION="$( { python3 -c 'import sys; print("%d.%d.%d" % tuple(sys.version_info[:3]))' 2>/dev/null || true; } |
    grep -E '^[0-9]+\.[0-9]+\.[0-9]+$' | tail -n 1 || true)"
  IFS=. read -r NEED_MAJOR NEED_MINOR <<<"$MINIMUM_PYTHON"
  if [[ "$PY_VERSION" =~ ^([0-9]+)\.([0-9]+)\. ]] &&
     (( BASH_REMATCH[1] < NEED_MAJOR || (BASH_REMATCH[1] == NEED_MAJOR && BASH_REMATCH[2] < NEED_MINOR) )); then
    echo "warning: python3 ($(command -v python3), $PY_VERSION) is older than Python $MINIMUM_PYTHON," \
      "which this skill needs: it is not supported, the hooks skip some or all of their checks" \
      "with it, and the staged copy is installed without the runtime check of its scripts." >&2
  elif ! runtime="$(python3 -B -E "$ROOT_DIR/scripts/install_skill.py" --check-runtime "$NEW" 2>&1)"; then
    echo "error: the staged copy failed the runtime check:" >&2
    printf '%s\n' "$runtime" >&2
    unchanged
  fi
  if ! problem="$(python3 -B -E "$ROOT_DIR/scripts/install_skill.py" --record-copy "$NEW" 2>/dev/null)"; then
    echo "warning: the installed files could not be recorded${problem:+ ($problem)};" \
      "the next update keeps this copy in a backup" >&2
  fi
fi

check_target
PREVIOUS=""
if [[ -e "$TARGET" ]]; then
  PREVIOUS=1
  BACKUP_ROOT="$(mktemp -d "$PARENT/.skill-backup-XXXXXX")" || {
    echo "error: could not create a directory for the previous installation" >&2
    unchanged
  }
  STEP="aside"
  if ! mv -- "$TARGET" "$BACKUP_ROOT/previous"; then
    if rmdir -- "$BACKUP_ROOT" 2>/dev/null; then
      echo "error: could not move the previous installation aside" >&2
      unchanged
    fi
    half_moved
    STEP=""
    exit 1
  fi
fi
STEP="${PREVIOUS:+swap}"
if [[ -e "$TARGET" || -L "$TARGET" ]] || ! mv -- "$NEW" "$TARGET"; then
  if [[ -n "$PREVIOUS" ]]; then
    if [[ ! -e "$TARGET" && ! -L "$TARGET" ]] && mv -- "$BACKUP_ROOT/previous" "$TARGET"; then
      rmdir -- "$BACKUP_ROOT" 2>/dev/null || true
      echo "error: could not move the new installation into place; the previous installation was restored at $TARGET" >&2
    else
      echo "error: installation and rollback failed; the previous installation is preserved at $BACKUP_ROOT/previous" >&2
      STEP=""
    fi
  else
    echo "error: could not move the new installation into place at $TARGET" >&2
  fi
  exit 1
fi

# Moves the previous installation out of the directories that clients search
# for skills: next to the outermost skills/ directory above the target, or the
# next one further in. Only a rename will do, since a copy to another file
# system can fail halfway; the backup then stays where it is.
keep_previous() {
  local above="" rest="$TARGET"
  while [[ "$rest" == */skills/* ]]; do
    above+="${rest%%/skills/*}"
    rest="/${rest#*/skills/}"
    if KEPT="$(mktemp -d "$above/.ros2-engineering-skills-backup-XXXXXX" 2>/dev/null)"; then
      if python3 -c 'import os, sys; os.rename(*sys.argv[1:])' \
          "$BACKUP_ROOT/previous" "$KEPT/previous" 2>/dev/null; then
        rmdir -- "$BACKUP_ROOT" 2>/dev/null || true
        BACKUP_ROOT="$KEPT"
        KEPT=""
        return
      fi
      rmdir -- "$KEPT" 2>/dev/null || true
    fi
    above+="/skills"
  done
}

if [[ -n "$PREVIOUS" ]]; then
  # Compared where it lies now, so a file that was saved while the new copy was
  # being built counts too.
  STEP="decide"
  warn_about_hooks "$BACKUP_ROOT/previous"
  answer="$NO_LOCAL_FILES"
  if [[ "$DISCARD" -ne 1 ]]; then
    answer="$(local_files "$BACKUP_ROOT/previous" "$TARGET")"
  fi
  if [[ "$answer" == "$NO_LOCAL_FILES" ]]; then
    STEP="delete"
    if ! rm -rf -- "$BACKUP_ROOT"; then
      echo "warning: installed, but the previous installation could not be removed: $BACKUP_ROOT" >&2
    fi
  else
    keep_previous
    echo "warning: the previous installation is kept at $BACKUP_ROOT/previous: $answer." \
      "Copy what you need from it, then delete $BACKUP_ROOT." >&2
    if [[ "$TARGET" == */skills/* && "$BACKUP_ROOT" == "$PARENT"/* ]]; then
      echo "warning: it could not be moved out of $PARENT, which clients search for skills." >&2
    fi
  fi
  STEP=""
fi

echo "installed ros2-engineering-skills at $TARGET ($MODE)"
if [[ "$MODE" == "link" || "$PARENT" == */.claude/skills ]]; then
  cat <<NOTE
note: the $([[ "$MODE" == "link" ]] && echo "linked checkout" || echo "copy") contains .claude-plugin/plugin.json and hooks/hooks.json,
so a client that scans $TARGET for plugins may register its SessionStart, PreToolUse and Stop
hooks. Whether that happens depends on the client and its version; this installer
does not configure hooks. Restart running sessions after changing the installation, and
use scripts/install_skill.py for a hook-free knowledge-only copy.
NOTE
fi

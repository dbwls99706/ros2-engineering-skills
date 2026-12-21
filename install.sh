#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# The Python the bundle's scripts need (README.md), as in install.ps1.
MINIMUM_PYTHON="3.10"
TARGET="${HOME}/.agents/skills/ros2-engineering-skills"
MODE="copy"
FORCE=0
DRY_RUN=0

usage() {
  cat <<'USAGE'
Usage: ./install.sh [OPTIONS]

Install this checkout as an Agent Skill.

Options:
  --target PATH  Installation path
  --link         Create a symbolic link instead of copying files
  --force        Replace an existing target
  --dry-run      Print the planned operation without changing files
  -h, --help     Show this help

Symbolic-link targets are never replaced; pass the resolved path instead.
--force only replaces an existing ros2-engineering-skills installation
(SKILL.md naming this skill plus references/, and an INSTALL_PROVENANCE.json,
when present, that is a regular file describing this skill); client
configuration directories such as ~/.claude or a skills/ parent are never
removed.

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
      [[ $# -ge 2 ]] || { echo "error: --target requires a path" >&2; exit 2; }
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

TARGET="$(python3 - "$TARGET" <<'PY'
import os
import sys
print(os.path.abspath(os.path.expanduser(sys.argv[1])))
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

# Decides whether TARGET may be created or replaced. It runs before --dry-run,
# so a rehearsal cannot pass where the real run would refuse, and again under
# the installer lock right before the previous installation is moved aside.
check_target() {
  local resolved manifest problem rel
  if [[ -L "$TARGET" ]]; then
    resolved="$(python3 - "$TARGET" <<'PY'
import os
import sys
print(os.path.realpath(sys.argv[1]))
PY
)"
    echo "error: target is a symbolic link to $resolved; refusing to replace it." >&2
    echo "Re-run with --target $resolved to update the linked installation, or remove the link explicitly." >&2
    exit 1
  fi
  if [[ ! -e "$TARGET" ]]; then
    return 0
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
  manifest="$TARGET/INSTALL_PROVENANCE.json"
  if [[ -e "$manifest" || -L "$manifest" ]]; then
    problem="$(python3 -B - "$manifest" "$ROOT_DIR/scripts" <<'PROVENANCE'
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
}

check_target

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "mode=$MODE"
  echo "source=$ROOT_DIR"
  echo "target=$TARGET"
  echo "force=$FORCE"
  exit 0
fi

# The replacement is a transaction, as in scripts/install_skill.py: build the
# new copy or link in a staging directory next to the target, check it, move
# the previous installation aside, move the new one into place, and only then
# delete the previous one. Every move stays inside one parent directory, so it
# is a rename(2). The exception is a previous installation in a lower layer of
# an overlayfs, such as one a container image came with: the kernel refuses to
# rename that directory (EXDEV), and mv copies it instead.
PARENT="$(dirname -- "$TARGET")"
LOCK="$PARENT/.ros2-engineering-skills.install-lock"
LOCK_HELD=""
STAGE=""
BACKUP_ROOT=""
RESTORE=""
PREVIOUS=""

cleanup() {
  local status=$?
  # RESTORE is set from just before the previous installation is moved aside
  # until the new one is in place. A signal is handled only after the running
  # mv returns, so either move may or may not have happened.
  if [[ -n "$RESTORE" ]]; then
    RESTORE=""
    if [[ ! -e "$BACKUP_ROOT/previous" ]]; then
      rmdir -- "$BACKUP_ROOT" 2>/dev/null || true
    elif [[ -e "$TARGET" || -L "$TARGET" ]]; then
      echo "warning: interrupted after the new installation was moved into place; the previous installation is kept at $BACKUP_ROOT/previous" >&2
    elif mv -- "$BACKUP_ROOT/previous" "$TARGET"; then
      rmdir -- "$BACKUP_ROOT" 2>/dev/null || true
      echo "error: interrupted; the previous installation was restored at $TARGET" >&2
    else
      echo "error: interrupted; the previous installation is preserved at $BACKUP_ROOT/previous" >&2
    fi
  fi
  if [[ -n "$STAGE" ]]; then
    rm -rf -- "$STAGE" || true
  fi
  if [[ -n "$LOCK_HELD" ]]; then
    rmdir -- "$LOCK" 2>/dev/null || true
  fi
  exit "$status"
}

unchanged() {
  if [[ -n "$PREVIOUS" ]]; then
    echo "the previous installation at $TARGET was left unchanged" >&2
  fi
  exit 1
}

trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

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
  if ! tar -C "$ROOT_DIR" \
      --exclude='.git' \
      --exclude='.venv' \
      --exclude='venv' \
      --exclude='__pycache__' \
      --exclude='.pytest_cache' \
      --exclude='.mypy_cache' \
      --exclude='.coverage' \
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
fi

check_target
PREVIOUS=""
if [[ -e "$TARGET" ]]; then
  PREVIOUS=1
  BACKUP_ROOT="$(mktemp -d "$PARENT/.skill-backup-XXXXXX")"
  RESTORE=1
  if ! mv -- "$TARGET" "$BACKUP_ROOT/previous"; then
    RESTORE=""
    rmdir -- "$BACKUP_ROOT" 2>/dev/null || true
    echo "error: could not move the previous installation aside" >&2
    unchanged
  fi
fi
if [[ -e "$TARGET" || -L "$TARGET" ]] || ! mv -- "$NEW" "$TARGET"; then
  if [[ -n "$PREVIOUS" ]]; then
    RESTORE=""
    if [[ ! -e "$TARGET" && ! -L "$TARGET" ]] && mv -- "$BACKUP_ROOT/previous" "$TARGET"; then
      rmdir -- "$BACKUP_ROOT" 2>/dev/null || true
      echo "error: could not move the new installation into place; the previous installation was restored at $TARGET" >&2
    else
      echo "error: installation and rollback failed; the previous installation is preserved at $BACKUP_ROOT/previous" >&2
    fi
  else
    echo "error: could not move the new installation into place at $TARGET" >&2
  fi
  exit 1
fi
RESTORE=""
if [[ -n "$PREVIOUS" ]] && ! rm -rf -- "$BACKUP_ROOT"; then
  echo "warning: installed, but the previous installation could not be removed: $BACKUP_ROOT" >&2
fi

echo "installed ros2-engineering-skills at $TARGET ($MODE)"
if [[ "$MODE" == "link" ]]; then
  cat <<NOTE
note: the linked checkout contains .claude-plugin/plugin.json and hooks/hooks.json,
so a client that scans $TARGET for plugins may register its SessionStart, PreToolUse and Stop
hooks. Whether that happens depends on the client and its version; this installer
does not configure hooks. Restart running sessions after changing the link, and
use scripts/install_skill.py for a hook-free knowledge-only copy.
NOTE
fi

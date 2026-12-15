# claude-profile — Claude Code subscription juggler (shell layer).
#
# Wraps the `claude` launcher with config-driven profile resolution and
# launch-time account auto-rotation, and exposes the `claude-profile` CLI
# (core logic in claude-profile.py next to this file — see README.md).
#
# Resolution order for a `claude` launch:
#   1. caller-set CLAUDE_CONFIG_DIR        (always honored, wrapper steps aside)
#   2. cwd path rule from config.json      (profile "paths" entries)
#   3. explicit toggle (claude-profile use) persisted in the state file
#   4. default_profile
# Passthrough invariant: when the resolved dir is ~/.claude (Claude's built-in
# default) CLAUDE_CONFIG_DIR is NOT set — behavior is byte-identical to
# running the binary with no wrapper installed. With no config file at all the
# wrapper is a transparent passthrough everywhere.
#
# Auto mode: if the resolved profile has "auto": true and >1 accounts, each
# launch first runs `claude-profile rotate --if-exhausted` — an exhausted
# account is swapped for the next non-exhausted one before claude starts.
# Rotation self-guards: it never swaps while live sessions run in that dir
# (it warns and launches on the exhausted account instead).
#
# Conveniences:
#   claude-profile            status (no args); `use`/`account` without a name
#                             open a selector screen — fzf when installed,
#                             a numbered prompt otherwise
#   claude-with NAME [args]   one-shot launch against profile NAME
#   claude-switch [NAME]      alias for `claude-profile use`
#   claude-default            one-shot launch with CLAUDE_CONFIG_DIR unset
#   \claude                   bypass the wrapper entirely
#
# Caffeinate: on macOS every launch through the wrapper runs under
# `caffeinate` so the Mac can't idle-sleep mid-session. Knobs in ./.env
# (see .env.example): CLAUDE_CAFFEINATE=0 opts out, CLAUDE_CAFFEINATE_FLAGS
# overrides the default `-im`. No-op on Linux. Clamshell sleep is NOT
# prevented on Apple Silicon — keep the lid open. No `-s` by default:
# macOS honours PreventSystemSleep only on AC power, and `-i` already
# stops idle sleep. "Failed to create <Type> assertion" is not a flag
# problem: it is powerd refusing assertions (see _claude_exec).

typeset -g _CLAUDE_PROFILE_HOME="${${(%):-%x}:A:h}"

_claude_profile_py() {
  python3 "$_CLAUDE_PROFILE_HOME/claude-profile.py" "$@"
}

# ── launcher ────────────────────────────────────────────────────────────────

# Refuse to launch a profile inside a tree it must never see.
# CLAUDE_FORBID_DIRS (in ./.env): space-separated "<config-dir>:<forbidden-dir>"
# pairs. Blocks when the seat being launched matches <config-dir> and either
# the working directory or any existing-path argument (e.g. --add-dir) lies
# inside <forbidden-dir>. Paths are compared physically (symlinks resolved).
_claude_forbid_check() {
  local CLAUDE_FORBID_DIRS
  source "$_CLAUDE_PROFILE_HOME/.env" 2>/dev/null
  [[ -n "$CLAUDE_FORBID_DIRS" ]] || return 0
  local seat="${CLAUDE_CONFIG_DIR:-$HOME/.claude}" pair cfg bad p a
  seat="${seat:A}"
  for pair in ${=CLAUDE_FORBID_DIRS}; do
    cfg="${${pair%%:*}:A}" bad="${${pair#*:}:A}"
    [[ "$seat" == "$cfg" ]] || continue
    for p in "$PWD" "$@"; do
      [[ -e "$p" ]] || continue
      a="${p:A}"
      if [[ "$a" == "$bad" || "$a" == "$bad"/* ]]; then
        print -u2 "claude-profile: refusing to launch ${seat/#$HOME/~} with access to ${bad/#$HOME/~} (CLAUDE_FORBID_DIRS)."
        return 1
      fi
    done
  done
  return 0
}

# Launch `command claude`, caffeinated on macOS unless opted out. Knobs live
# in ./.env (sourced function-locally); a same-invocation env assignment
# (CLAUDE_CAFFEINATE=0 claude) wins over .env.
_claude_exec() {
  _claude_forbid_check "$@" || return 1

  # Warm the statusline's caches for the seat we are about to launch into.
  # The statusline never blocks — it renders whatever is already cached and
  # refreshes behind itself. Invisible in a shell; very visible in Claude
  # Code, which paints the status line ONCE at startup and (with no
  # refreshInterval set) not again until you do something, so a cold cache
  # reads as a segment that is simply missing until your first message.
  # This function is the single choke point every launch path passes through
  # (claude / claude-with / claude-default, and every early return in
  # claude()), and by here CLAUDE_CONFIG_DIR names the seat exactly as
  # claude-usage itself would resolve it. Backgrounded, and a no-op when the
  # caches are already fresh — Claude takes far longer to boot than this
  # takes. One call covers the account label and the usage bars alike.
  if (( $+functions[claude-usage] )); then
    ( claude-usage --dir "${CLAUDE_CONFIG_DIR:-$HOME/.claude}" \
        --show-profile >/dev/null 2>&1 & ) >/dev/null 2>&1
  fi

  if [[ "$OSTYPE" == darwin* ]]; then
    local _on="${CLAUDE_CAFFEINATE-}" _flags="${CLAUDE_CAFFEINATE_FLAGS-}"
    local CLAUDE_CAFFEINATE CLAUDE_CAFFEINATE_FLAGS
    source "$_CLAUDE_PROFILE_HOME/.env" 2>/dev/null
    _on="${_on:-${CLAUDE_CAFFEINATE:-1}}"
    _flags="${_flags:-${CLAUDE_CAFFEINATE_FLAGS:--im}}"
    if [[ "$_on" != 0 ]]; then
      # macOS 15.8 bug: after days of uptime powerd can start refusing new
      # sleep assertions system-wide (io_pm_assertion_create 0xe00002bd),
      # and caffeinate prints "Failed to create <Type> assertion". A dry
      # run with the same flags spots that and names the fix.
      if [[ -n "$(caffeinate ${=_flags} true 2>&1)" ]]; then
        print -u2 "claude: macOS powerd is refusing sleep assertions; running without caffeinate. Fix: sudo killall powerd"
      else
        caffeinate ${=_flags} command claude "$@"
        return
      fi
    fi
  fi
  command claude "$@"
}

claude() {
  # Caller explicitly set CLAUDE_CONFIG_DIR → honor it as-is.
  if [[ -n "$CLAUDE_CONFIG_DIR" ]]; then
    _claude_exec "$@"
    return
  fi

  local line profile dir auto
  line="$(_claude_profile_py resolve 2>/dev/null)"
  if [[ -z "$line" ]]; then
    # No config → transparent passthrough.
    _claude_exec "$@"
    return
  fi
  profile="${line%%$'\t'*}"
  dir="${${line#*$'\t'}%%$'\t'*}"
  auto="${line##*$'\t'}"

  # Launch-time auto-rotation (never blocks or fails the launch).
  if [[ "$auto" == 1 ]]; then
    _claude_profile_py rotate --profile "$profile" --if-exhausted --quiet || true
  fi

  if [[ "$dir" == "$HOME/.claude" ]]; then
    # Claude's built-in default dir: do NOT touch CLAUDE_CONFIG_DIR.
    _claude_exec "$@"
  else
    CLAUDE_CONFIG_DIR="$dir" _claude_exec "$@"
  fi
}

# One-shot launch against a named profile (ignores toggle and path rules).
claude-with() {
  local dir
  dir="$(_claude_profile_py dir "$1")" || return 1
  shift
  if [[ "$dir" == "$HOME/.claude" ]]; then
    ( unset CLAUDE_CONFIG_DIR; _claude_exec "$@" )
  else
    CLAUDE_CONFIG_DIR="$dir" _claude_exec "$@"
  fi
}

# One-shot with CLAUDE_CONFIG_DIR unset — bit-for-bit no-wrapper behavior.
claude-default() { ( unset CLAUDE_CONFIG_DIR; _claude_exec "$@" ); }

# ── selector screen ─────────────────────────────────────────────────────────

# Shared picker behind the name-less forms of `use`/`account`/`auth`/`delete`.
# Reads porcelain `key<TAB>col<TAB>col` lines (the `list` / `accounts` output)
# on stdin, column-aligns them into one row per entry, and prints the chosen
# key on stdout. fzf drives it when installed; otherwise a numbered prompt on
# /dev/tty does the same job — so on a box without fzf the selector degrades
# rather than disappearing (previously the command just fell through to python
# and died on argparse's "argument name is required"). Every byte of the menu
# goes to stderr so the chosen key is the only thing on stdout. Non-zero exit
# = cancelled (esc, empty answer, no rows, or no tty).
_claude_profile_pick() {
  local prompt="$1" header="$2"
  # Slurp stdin whole with the builtin rather than $(cat): no fork, and — more
  # to the point — the picker then shells out to nothing but fzf, so "fzf is
  # not installed" is testable by simply emptying PATH.  `read -d ''` stops at
  # EOF and reports 1 there, which is the normal end of input, not an error.
  local raw
  IFS= read -rd '' raw
  local -a rows
  rows=("${(@f)raw}")
  rows=("${(@)rows:#}")
  (( ${#rows} )) || return 1

  # Column widths across every row (last field is never padded, and trailing
  # empty fields — e.g. the blank "active" marker — are dropped entirely).
  local -a w fs pieces keys disp
  local row i
  for row in $rows; do
    fs=("${(@ps:\t:)row}")
    for (( i = 1; i <= ${#fs}; i++ )); do
      (( ${#fs[i]} > ${w[i]:-0} )) && w[i]=${#fs[i]}
    done
  done
  for row in $rows; do
    fs=("${(@ps:\t:)row}")
    keys+=("${fs[1]}")
    while (( ${#fs} > 1 )) && [[ -z "${fs[-1]}" ]]; do fs=("${(@)fs[1,-2]}"); done
    pieces=()
    for (( i = 1; i <= ${#fs}; i++ )); do
      if (( i < ${#fs} )); then pieces+=("${(r:${w[i]}:)fs[i]}"); else pieces+=("${fs[i]}"); fi
    done
    disp+=("${(j:  :)pieces}")
  done

  # fzf: feed `display<TAB>key` and hide the key column, so a name containing
  # whitespace still round-trips intact.
  if (( $+commands[fzf] )); then
    local sel
    sel=$(for (( i = 1; i <= ${#disp}; i++ )); do print -r -- "${disp[i]}"$'\t'"${keys[i]}"; done \
          | fzf --height=~10 --reverse --prompt="$prompt" \
                --delimiter=$'\t' --with-nth=1 --header="$header") || return 1
    [[ -n "$sel" ]] || return 1
    print -r -- "${sel##*$'\t'}"
    return 0
  fi

  # Numbered fallback. Needs a terminal to prompt on — we are called inside
  # `$( … )`, so stdout is the capture pipe and stderr is what tells us whether
  # there is a user on the other end. (`-r /dev/tty` is not the test: the node
  # exists and is readable even with no controlling terminal, where the open
  # then fails with "device not configured".)
  if [[ ! -t 2 ]]; then
    print -u2 -- "claude-profile: no terminal for the selector — pass a name explicitly"
    return 1
  fi
  local n=${#disp} ans
  print -r -u2 -- "$header"
  for (( i = 1; i <= n; i++ )); do printf '  %*d) %s\n' ${#n} $i "$disp[i]" >&2; done
  while true; do
    print -n -u2 -- "$prompt"
    read -r ans < /dev/tty 2>/dev/null || return 1
    [[ -z "$ans" || "$ans" == [qQ] ]] && return 1
    if [[ "$ans" == <-> ]] && (( ans >= 1 && ans <= n )); then
      print -r -- "${keys[ans]}"
      return 0
    fi
    print -u2 -- "  enter 1-${n} (empty or q to cancel)"
  done
}

# One-time nudge when the selector is about to fall back to the numbered
# prompt. fzf is optional — nothing here needs it — but the fuzzy picker is
# enough of an upgrade to mention once per shell. Lives out here rather than
# in the picker itself because the picker runs inside `$( … )`, a subshell
# where a "already said this" flag could never survive to the next call.
typeset -g _claude_profile_fzf_hinted
_claude_profile_fzf_hint() {
  (( $+commands[fzf] )) && return
  [[ -n "$_claude_profile_fzf_hinted" || -n "$CLAUDE_PROFILE_NO_FZF_HINT" ]] && return
  _claude_profile_fzf_hinted=1
  print -u2 -- "tip: install fzf for a searchable picker (CLAUDE_PROFILE_NO_FZF_HINT=1 hides this)"
}

# ── CLI (with pickers) ──────────────────────────────────────────────────────

claude-profile() {
  # Selector screen when a selection command is given without a name.
  case "$1" in
    use)
      if [[ -z "$2" ]]; then
        local sel
        _claude_profile_fzf_hint
        sel=$(_claude_profile_py list 2>/dev/null \
              | _claude_profile_pick 'profile> ' 'select active profile (esc/empty to cancel)') || return
        set -- use "$sel"
      fi
      ;;
    account|auth|delete)
      if [[ -z "$2" || "$2" == --* ]]; then
        local _cmd="$1" sel
        _claude_profile_fzf_hint
        sel=$(_claude_profile_py accounts 2>/dev/null \
              | _claude_profile_pick "${_cmd}> " "select account for '${_cmd}' (esc/empty to cancel)") || return
        set -- "$_cmd" "$sel" "${@:2}"
      fi
      ;;
  esac
  _claude_profile_py "$@"
  local _rc=$?
  # A serial account swap changes the credential under the SAME config dir, so
  # claude-usage's dir-keyed cache keeps serving the previous account's numbers
  # until its TTL lapses. On a successful swap, force an immediate background
  # refresh so the statusline catches up within ~a second. (Only one account is
  # live per dir, so the dir-keyed cache is correct once refreshed — no need to
  # pay a per-tick .claude.json read to key the cache per account.)
  if (( _rc == 0 )) && [[ "$1" == (account|toggle|rotate) && "$*" != *--dry-run* ]] \
     && (( ${+functions[claude-usage]} )); then
    ( claude-usage --fresh >/dev/null 2>&1 & )
  fi
  return $_rc
}

# claude-switch survives as muscle-memory alias for the profile toggle.
claude-switch() { claude-profile use "$@" }

# ── claude-usage routing ────────────────────────────────────────────────────
# Point the standalone `claude-usage` CLI (and thus the statusline) at the
# profile `claude` would launch here, via CLAUDE_USAGE_DIR. Hooked on precmd
# so toggles made in other terminals are picked up at the next prompt, but
# python only runs when something relevant changed (cwd, config or state
# mtime) — otherwise the hook is two zstat calls. Only ever overwrites a
# value it set itself; a user-exported CLAUDE_USAGE_DIR is left alone.
zmodload -F zsh/stat b:zstat 2>/dev/null
autoload -Uz add-zsh-hook
typeset -g _claude_profile_route_sig _claude_profile_route_set
_claude_profile_route() {
  local cfg="${XDG_CONFIG_HOME:-$HOME/.config}/claude-profile/config.json"
  local st="${XDG_STATE_HOME:-$HOME/.local/state}/claude-profile/state.json"
  local m1 m2
  m1=$(zstat +mtime "$cfg" 2>/dev/null) || m1=0
  m2=$(zstat +mtime "$st" 2>/dev/null) || m2=0
  local sig="$PWD|$m1|$m2"
  [[ "$sig" == "$_claude_profile_route_sig" ]] && return
  _claude_profile_route_sig="$sig"

  local line dir=""
  line="$(_claude_profile_py resolve 2>/dev/null)"
  [[ -n "$line" ]] && dir="${${line#*$'\t'}%%$'\t'*}"
  if [[ -n "$dir" && "$dir" != "$HOME/.claude" ]]; then
    if [[ -z "$CLAUDE_USAGE_DIR" || "$CLAUDE_USAGE_DIR" == "$_claude_profile_route_set" ]]; then
      CLAUDE_USAGE_DIR="$dir"
      _claude_profile_route_set="$dir"
    fi
  else
    if [[ -n "$_claude_profile_route_set" && "$CLAUDE_USAGE_DIR" == "$_claude_profile_route_set" ]]; then
      unset CLAUDE_USAGE_DIR
    fi
    _claude_profile_route_set=
  fi
}
add-zsh-hook precmd _claude_profile_route
_claude_profile_route

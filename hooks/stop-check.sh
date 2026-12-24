#!/bin/sh
# prior-art stop check. `mark` records that code, or a document that may be a plan or spec, was written;
# `shell` records the files a shell command names, before it runs; `stop` and `subagent-stop` hand Claude the
# matching check once before it finishes. Shell builtins plus cat, mkdir and rm only.
input=$(cat)

# field NAME: the string value of a key in the hook input. Keys quoted inside written code arrive
# escaped (\"name\"), so they never match.
field() {
  case $input in *"\"$1\""*) ;; *) return ;; esac
  value=${input#*"\"$1\""}
  case $value in :\"*|:\ \"*) ;; *) return ;; esac
  value=${value#*\"}
  printf %s "${value%%\"*}"
}

# A subagent answers for its own code; everything else belongs to the session.
who=$(field agent_id)
[ "$1" = stop ] && who=
[ -n "$who" ] || who=$(field session_id)
case $who in ''|*[!A-Za-z0-9_-]*) exit 0 ;; esac
dir=${CLAUDE_PLUGIN_DATA:-${TMPDIR:-/tmp}/prior-art}/wrote
wrote=$dir/$who
planned=$wrote.plan
asked=$wrote.asked
named=$wrote.named
began=$wrote.began
cwd=$(field cwd)

# wrote_file PATH: record it as code, as a document that may be a plan, or not at all.
wrote_file() {
  case $1 in
    *.md|*.mdx)
      # Markdown under a hidden folder is a tool's own notes (memory, research). The path is read from the
      # project root, and from inside a worktree, so those can sit under a hidden folder themselves.
      doc=${1#"$cwd"/}
      case $doc in */worktrees/*) doc=${doc##*/worktrees/}; doc=${doc#*/} ;; esac
      case /$doc in */.[!./]*|*\\.*) ;; *) : > "$planned" ;; esac ;;
    *.txt|*.rst|*.json|*.yaml|*.yml|*.toml|*.lock|*.csv) ;;
    *) : > "$wrote" ;;
  esac
}

in_temp() {
  case $1/ in /tmp/*|/private/tmp/*|/var/folders/*|/private/var/folders/*) ;; *) return 1 ;; esac
}

if [ "$1" = mark ]; then
  mkdir -p "$dir" || exit 0
  path=$(field file_path)
  if [ -n "$path" ]; then wrote_file "$path"; exit 0; fi
  # Codex sends a patch instead, which can write several files.
  printf '%b\n' "$input" | while IFS= read -r line; do
    case $line in '*** Add File: '*|'*** Update File: '*) wrote_file "${line#*File: }" ;; esac
  done
  exit 0
fi

if [ "$1" = shell ]; then
  # A command can write a file in any language, so nothing here reads the command for writes: it lists the code and
  # documents the command names, and the stop check looks at which of them changed since the turn's first command.
  # shortcut: misses names built from variables ($dir/app.py) or holding spaces; diff the project if those matter.
  mkdir -p "$dir" || exit 0
  [ -f "$began" ] || : > "$began"
  words=$(printf %b "$input")
  base=$cwd
  previous=
  set -f
  IFS=" 	
\"'\\;|&<>()=,:\`[]{}"
  for word in $words; do
    case $word in \~/*) word=$HOME/${word#??} ;; esac
    if [ "$previous" = cd ]; then
      case $word in *\$*|-*) ;; /*) base=$word ;; *) base=$base/$word ;; esac
    fi
    previous=$word
    case $word in
      *\$*) ;;
      *.md|*.mdx|*.py|*.pyi|*.js|*.jsx|*.mjs|*.cjs|*.ts|*.tsx|*.mts|*.cts|*.vue|*.svelte|*.astro|*.html|*.css|*.scss|*.sass|*.less|\
      *.c|*.h|*.cc|*.cpp|*.cxx|*.hpp|*.m|*.mm|*.mc|*.metal|*.glsl|*.wgsl|*.cs|*.swift|*.java|*.kt|*.kts|*.scala|*.go|*.rs|*.zig|\
      *.rb|*.php|*.pl|*.lua|*.r|*.R|*.jl|*.wl|*.wls|*.dart|*.ex|*.exs|*.hs|*.ml|*.clj|*.sh|*.bash|*.zsh|*.ps1|*.sql|*.v|*.sv)
        case $word in
          /*) printf '%s\n' "$word" ;;
          # A cd may have run in a subshell, so the name is also read from where the command started.
          *) printf '%s\n%s\n' "$base/$word" "$cwd/$word" ;;
        esac ;;
    esac
  done >> "$named"
  exit 0
fi

if [ -f "$named" ]; then
  while IFS= read -r path; do
    [ -f "$path" ] || continue
    # Some shells compare whole seconds, so a file as old as the turn's first command counts as changed.
    [ "$began" -nt "$path" ] && continue
    # A script in a temp folder is scratch, unless the project itself lives there.
    in_temp "$path" && ! in_temp "$cwd" && continue
    wrote_file "$path"
  done < "$named"
fi
rm -f "$named" "$began"

if [ -f "$asked" ]; then
  rm -f "$asked"
  # Claude is answering the check: what it wrote since then is the fix, not new work to check.
  case $input in *'"stop_hook_active":true'*|*'"stop_hook_active": true'*) rm -f "$wrote" "$planned"; exit 0 ;; esac
fi
# A turn that wrote code gets the code check, even if it also touched a plan: that plan was checked when written.
if [ -f "$wrote" ]; then check=$1
elif [ -f "$planned" ]; then check=$1-plan
else exit 0
fi
rm -f "$wrote" "$planned"
: > "$asked"
# Only Codex sets PLUGIN_ROOT, and it takes a stop check only as a block decision.
cat "${0%/*}/$check${PLUGIN_ROOT:+.codex}.json"

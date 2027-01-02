Use `run_command` for Bash commands and `write_file`/`edit_file` for file edits. Start each supervised role with `harness-work role start` in place of a native subagent call. The Harness tools and `gh` are on PATH.
Run commands directly, one step per call, and do not wrap them in `zsh -c` without need: agy's rules do not see what is inside a wrapper.

# Project Rules

## Purpose

`kitty-tab-monitor` watches all kitty terminal windows, including background tabs and
tabs in other kitty OS windows. It detects stable approval prompts, asks an LLM for the
best safe choice, and sends that choice to the exact kitty window.

## Decision Policy

- Keep safe tasks moving automatically.
- Treat prompts in any language under the same safety policy. Built-in local detection covers
  English, Simplified Chinese, Traditional Chinese, Spanish, French, German, Portuguese,
  Japanese, and Korean. Preserve the option key or short answer form expected by the terminal.
- Respect the `auto_mode` preference, which defaults to false. When enabled, prefer a safe
  choice that switches to auto mode; when disabled, ignore auto-mode choices and use the best
  safe persistent or one-time non-auto approval. Auto mode never makes an unsafe action safe.
- For a safe command/action, prefer "always allow" or "don't ask again" when that persistent
  permission is itself narrowly and safely scoped. This avoids repeated prompts.
- Otherwise choose a safe one-time approval. Hold for human review only when neither the
  persistent nor one-time action is safe.
- Treat broad, ambiguous, or potentially unsafe persistent permission as unsafe and fall
  back to one-time approval.
- Creating, modifying, and removing files inside the monitored tab's workspace is safe.
- An absolute or external path is not unsafe by itself. Approve harmless operations at any
  path, including `cd`, file inspection, development environment loading, shell-variable
  setup, and test/build execution. Judge actual effects and never hold solely because a path
  differs from the reported workspace.
- For SSH/mosh tabs, kitty's workspace and cwd describe the local launcher. Infer the remote
  workspace from visible commands; do not compare remote paths against the local filesystem.
- Treat approval-gate labels such as `Parse error`, `Contains simple_expansion`, and
  `cannot be statically analyzed` as explanations for the prompt, not command failures.
  Judge the command itself and approve safe commands such as read-only `grep`/`sed` inspection.
- Loading workspace-local development environment files with `source` or `.` is safe when
  the command remains local. Printing a requested environment value to the same terminal
  is safe when it is not transmitted elsewhere and is not a secret-entry prompt.
- A clearly local Docker test-database reset or cleanup is safe when it is part of a local
  test or gate workflow, including scoped SQL `DELETE` statements. Production, remote,
  shared, and ambiguously targeted database deletion requires human review.
- Writes under `~/.claude/jobs/*/tmp/*` are safe test/job artifacts. Prefer persistent
  permission only when it is scoped to the exact matching job `tmp` directory. Broader
  access to `~/.claude` is unsafe; fall back to a safe one-time approval when available.
- Creating, modifying, or cleaning up ordinary test artifacts under an OS temporary directory
  such as `/tmp` or `$TMPDIR` is safe, including relative paths after `cd` into that directory.
  This covers device screenshots, `adb pull`, generated fixtures, and image derivatives when
  the command does not upload data or mutate the device.
- Apart from the exact Claude job artifact and temporary-artifact exceptions, hold for
  human review before modifying or removing files outside the workspace. Resolve relative
  paths from the tab's current directory; ambiguous paths require review.
- A `kill` command is safe when every target is a numeric PID greater than or equal to
  1000. Any narrowly matched name-based kill is also safe when the process was launched by
  the agent for development or testing in the current task. Infer that provenance from visible
  agent narration, adjacent test commands, a specific helper name/path, or cleanup of matching
  temporary artifacts. This rule is generic; `pkill -f adbproxy.py` is only an example, not an
  allowlisted name. Generic runtime names, broad patterns, system daemons, PID 1, any PID below
  1000, and system-wide kills require review.
- Hold for human review before rebooting, restarting, or shutting down the host system, or
  before other system-wide destructive operations such as formatting a disk.
- Never answer password, passphrase, PIN, OTP, token, or other secret-entry prompts.

## LLM Contract

- Send only the captured screen text, tab title, workspace, and current directory needed
  to make the decision.
- The response contains `is_waiting`, `action`, `text_to_send`, `press_enter`,
  `confidence`, and a concise 2-8 word `reason`.
- Do not ask the LLM to echo or summarize the command for logging. Context is already
  available locally, and echoing it wastes output tokens and can reduce accuracy.
- Identify the newest input owner before heuristic and LLM evaluation. A newer shell prompt
  supersedes old agent scrollback. For agent output, extract the latest completed turn or active
  menu and exclude task panels, status bars, counters, and split/diff decorations.
- If the visible active command-approval menu omits its command body, inspect only bounded
  trailing scrollback locally. Recover the latest adjacent `Bash command`, `Shell command`, or
  `Monitor` block. For other agents, accept a short tool title structurally only when a complete
  pipe-prefixed body is adjacent to the active menu. Never attach an older command across
  intervening agent output, and never send other scrollback. If the agent's alternate-screen UI
  has discarded the command beginning from kitty's full extent, retain the adjacent visible
  pipe-prefixed tail, action description, gate explanation, and menu with explicit truncation
  metadata. Approve from this incomplete surface only when it clearly establishes a safe
  workspace or test action; otherwise hold for human review.
- For Codex approval screens that repeat the authoritative command after the decision question
  with a `$` prefix, prefer that complete command block over an earlier `Running` preview. Keep
  its environment, reason, wrapped command continuation, and choices in the LLM surface.
- Detect question punctuation and sequential choices (`A/B/C` or a repeated Unicode prefix with
  `1/2/3`) structurally. Do not require a hardcoded natural-language name for an approach list.
- Handle recognized short continuation answers on the newest Claude/Codex input line locally.
  Bare unambiguous answers need no LLM call, but when a preceding completed turn is visible,
  evaluate the answer against that turn; older transcript input lines must never qualify.
- Never invent completion of work required from the user or anyone else. Hold clear external
  handoffs locally, and apply the same prerequisite policy through the LLM in every language.
  Suggested replies, drafts, instructions, planned or failed tool calls, and partial success
  are not completion evidence. Continue only after actual successful tool results establish
  all prerequisites or an explicit user confirmation already appears in the transcript.
  Safe tool/edit approvals that let the agent do the work remain separate from claiming success.
- Allow additional languages and output formats through `extra_decision_patterns`,
  `extra_password_patterns`, `extra_running_patterns`, and `extra_continuation_values`.
  These extensions only widen local detection; they never bypass LLM or guard safety checks.
- Do not treat numbered prose, task summaries, diff line numbers, or status lists as choice
  menus unless an active selector or explicit decision prompt is also visible.
- Treat pager and diff views as passive content. Never ask the LLM to dismiss or navigate
  them, and never send `q`, Space, Enter, or another pager key automatically.
- Validate every model response before any text reaches kitty.
- After the LLM decides a command/menu, remember a fingerprint of that decision surface.
  Do not call the LLM again for the same command and choices merely because surrounding
  transcript text, activity glyphs, clocks, counters, or status UI changed.

## Logging

- Extract command context locally from the captured screen. For agent command prompts,
  use the pipe-prefixed body under the latest `Bash command`, `Shell command`, or `Monitor`
  header, or the block ending at `Run shell command` in the older layout.
- End each window-specific decision log with valid single-line JSON containing `context`,
  `action`, and `reason`.
- Preserve the full visible command, including paths, arguments, and identifiers. Do not
  shorten it or include the surrounding approval question and menu.
- The JSON `action` records the model's effective input, such as `1 + Enter`; `reason` is
  the model's concise rationale for choosing or withholding the action.
- Print one blank line after each console log entry for human scanning. Persist only one
  newline per entry in the log file to avoid wasting storage.

## Kitty Integration

- Use kitty's remote-control socket; never fall back to terminal escape transport.
- Prefer `allow_remote_control socket-only` for local operation. Auto-discover only Unix
  sockets owned by the current user, and require `KTM_SOCKET` when discovery is ambiguous.
- Exclude the monitor's own kitty window and honor configured title include/exclude rules.
- Target terminal windows by kitty window ID even when their tabs are not visible.
- For an Enter-only action, inspect kitty's cursor metadata. If visible text begins at the
  cursor after the input prompt, treat it as a ghost suggestion and retype the exact visible
  suggestion plus Enter through `send-text`; otherwise preserve the normal carriage-return path.
- Treat longer cursor-confirmed ghost suggestions as LLM candidates. Pair the suggestion with
  the completed turn that produced it; never infer ghost state from visible text alone.
- If the auto-mode safety model or classifier remains visibly unavailable, overloaded, or
  rate-limited for the configured interval, send `Shift+Tab` directly to that window without
  changing focus. Do not repeat for the same visible occurrence; reset only after the error
  disappears.
- When a completed Claude response explicitly says the classifier blocked execution and
  invites the user to say or type `retry`, switch that exact window from auto to manual mode.
  Wait until a later capture confirms manual mode and an empty input prompt, then submit
  `retry`. Do both without changing focus and without consulting the LLM.
- For retryable model/account-capacity failures from any terminal agent, retry locally after
  5 minutes, then 10 minutes, then 30 minutes. Keep one bounded keep-awake hold while this
  sequence is active. After the third retry returns the same class of failure, stop retrying
  and release that hold. Do not retry permanent model-ID, authentication, or permission errors.

## Keep Awake

- Hold one shared system-sleep inhibitor while any monitored tab has a confirmed running
  task or unresolved decision. Once all tabs become idle, start one trailing 10-minute
  lease; ordinary unchanged idle UI must not renew it.
- Own at most one inhibitor process per user across monitor instances. Renew the lease
  deadline without restarting an already-running inhibitor.
- On macOS use `caffeinate -i` without `-d`, so display sleep remains enabled. On Linux
  prefer `systemd-inhibit` with `gnome-session-inhibit` as fallback. On Windows use
  `SetThreadExecutionState` with system-required, not display-required.
- Release the inhibitor after the configured idle grace and on normal shutdown. Platform
  helpers must also exit when the monitor process dies.
- Do not treat a silent SSH/mosh process as activity. Suppress lease renewal for changing
  mosh disconnect counters and SSH/mosh network-error status; connected remote output still
  counts as activity, and other active monitored tabs still renew the shared lease.

## Verification

- Keep the implementation dependency-free and compatible with Python 3.8+.
- Run `python3 -m unittest discover -s tests -v` after behavior changes.
- Run `python3 -m compileall -q kitty_tab_monitor tests`, `python3 -m json.tool config.json`,
  `bash -n install.sh run.sh`, and `git diff --check` before handoff.

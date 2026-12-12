# Project Rules

## Purpose

`kitty-tab-monitor` watches all kitty terminal windows, including background tabs and
tabs in other kitty OS windows. It detects stable approval prompts, asks an LLM for the
best safe choice, and sends that choice to the exact kitty window.

## Decision Policy

The monitor's approval policy is in [approval-rules.md](kitty_tab_monitor/approval-rules.md).
Never answer password, passphrase, PIN, OTP, token, or other secret-entry prompts.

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
- For a clipboard image sent to Claude Code on this machine, send Claude's Ctrl+V instead of
  pasting the uploaded path, and confirm a new `[Image #N]`. Claude Code attaches the macOS
  clipboard image on every paste, so a pasted path adds the picture twice. Fall back to the path
  only when no new image appears. Remote agents, Codex, and copied files keep the path paste.
- Never use kitty's `launch --wait-for-child-to-exit`: kitty 0.48 does not answer after the
  child exits, which blocks the caller. The lightbox opens without waiting, owns a copy of
  temporary preview files, and deletes it on exit.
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
- After typing `retry`, press Enter only if the draft, transcript, tmux target, model/workspace
  line, and mode still match. Ignore footer hints that agents show, hide, or tick as the
  composer gains text (shortcut/agent hints, warnings, goal status, task counts).

## Assistant Pane

- The pane (`assistant_pane.py`) runs in a kitty split beside its target window, titled
  `tab-monitor assistant` with user var `ktm_assistant_target`. It reads the target only
  through `ls` and `get-text`. Never send text, keys, or focus to the target from the pane.
- The shortcut and automatic failure help hand work to the pane through a per-window inbox.
  Automatic delivery opens the pane without taking focus, and only while the failed command's
  window still has keyboard focus and no draft. The shortcut takes focus.
- Without `KTM_ASSISTANT_API_KEY`, share the monitor's `KTM_API_KEY`, `KTM_BASE_URL`, and
  model. Pick the key and address as a pair: an assistant key never goes to the monitor's
  gateway, and the monitor's key never goes to a different `KTM_ASSISTANT_BASE_URL`. With its
  own key, the assistant defaults to OpenAI and `gpt-6.2-sol`. `KTM_ASSISTANT_MODEL` overrides
  the model either way. Without a usable key, send nothing: the pane shows the setup message and
  automatic failure help pauses.
- Redact secrets from screen and earlier output before any request. Each request carries only
  the newest screen; history keeps earlier questions and answers, not earlier screens.
- Leave the agent's input box out of requests: it can hold a placeholder or the agent's guess at
  the next step. Send agent mode and key-hint footers, Codex's model line, and tmux's status line
  apart from the content, for use only when asked. Accept an input line only between Claude's
  rules or above Codex's model line or a footer, never a menu row or a transcript line.
- `/more` reads tmux history from the visible pane that matches the screen by content, locally
  or remotely through `ssh -o BatchMode=yes` and `sh -c`, and otherwise kitty scrollback. Refuse
  ambiguous matches, and never run tmux commands that change state. Processes kitty launches
  inherit kitty's PATH, which lacks Homebrew when kitty starts from the Dock, so append the
  common tool directories before running local tmux. Match tmux's physical rows against kitty
  text read with wrap markers; plain `get-text` joins lines that wrapped in a narrowed pane.
- Retry a model request once only when nothing has streamed yet and the failure is transient
  (empty reply, error inside the stream, HTTP 429/5xx). Never retry over streamed text, and
  never replace a partial answer with a local hint.
- Switch a non-`splits` tab to `splits` while a pane is open. Restore the previous layout after
  the tab's last pane closes. Record the tab at startup, because a closed window leaves `ls`.
- On shutdown, ignore SIGHUP/SIGTERM, then save history before restoring the terminal. Kitty's
  hangup must not interrupt the save, and terminal writes fail after kitty closes the window.
- Keep per-window histories in a 0700 `assistant/` directory with 0600 files. Prune them after
  7 days.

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
- After changing clipboard upload, the lightbox, or kitty launches, run
  `KTM_LIVE_KITTY_TEST=1 python3 -m unittest tests.test_live_kitty -v` with an image on the
  clipboard. It drives real kitty, tmux, Claude Code, and Codex in background tabs; mocked kitty
  and agents cannot show how those programs actually respond.

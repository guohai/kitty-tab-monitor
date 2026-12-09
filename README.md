# kitty-tab-monitor

Automatically handles safe approval prompts across kitty tabs and lets you send
copied files and images from your clipboard to a local or remote coding agent.

The monitor uses an LLM to evaluate paused prompts, such as Claude Code permission
menus or `apt` confirmations, and sends the approved response to the waiting
window without changing focus. The [clipboard shortcut](#clipboard-files-and-images-to-an-agent)
saves files locally or uploads them over SSH, then pastes their paths into the
agent's draft for you to submit.

Only one action-sending monitor can run per kitty socket. Starting another copy
prints `already running` and exits without typing; `--once` uses the same lock.
`--dry-run` can run alongside it because it never sends input. The lock is released
automatically when its owner stops or exits, so stale lock files do not block startup.

```
❯ 1. Yes            <-  tab goes idle showing this
  2. No                 monitor detects "paused + decision", asks the LLM,
                        types "1<Enter>" without changing focus
```

## How it works

1. **Poll** — every `poll_interval`s, read each window's screen via `kitty @ get-text`.
2. **Pause detection** — hash the last `capture_lines`; if unchanged for `stable_polls`
   passes, the tab is considered idle (output has stopped). The tmux status line and the
   blank padding above it are excluded from stability and prompt detection.
3. **Interaction extraction** — the monitor first identifies which input surface currently
   owns keystrokes. A newer shell prompt supersedes old agent scrollback. For an agent, it
   isolates the last completed turn or active menu from transcript, task panels, status bars,
   counters, and split/diff decorations. If an active command-approval menu has scrolled its
   command body just above the viewport, the monitor reads only bounded trailing scrollback
   locally and requires an adjacent command block before including it in the LLM request. If
   the agent's alternate-screen UI has discarded the beginning even from kitty's full extent,
   the monitor sends the adjacent visible command tail, action description, and menu with
   explicit truncation metadata; the LLM may approve only when that remaining context clearly
   establishes a safe workspace or test action.
   Claude `Bash command`/`Monitor`, Codex `Shell command`, and unfamiliar short tool titles
   with a complete pipe-prefixed body use the same structural validation. Codex approval
   screens that repeat the authoritative command after `Reason:` with a `$` prefix take
   precedence over an earlier `Running` preview.
4. **Heuristic pre-filter** — only idle interaction surfaces that *look* like a prompt reach
   the LLM (keeps token spend down). Built-in fast paths cover English, Simplified Chinese,
   Traditional Chinese, Spanish, French, German, Portuguese, Japanese, and Korean. Question
   punctuation and three or more sequential choices such as `A/B/C` or any repeated Unicode
   label followed by `1/2/3` are recognized structurally across languages. A short continuation answer on the
   newest input line is recognized locally. When a preceding completed turn is visible, even
   a short answer is evaluated against that turn before submission. A longer cursor-confirmed Claude
   ghost suggestion is paired with the completed turn and sent to the LLM once; typed user input
   is not. Numbered prose and status lists
   are not treated as menus without additional decision evidence. Pager and diff views are
   always passive and are never dismissed or navigated automatically. Toggle general filtering
   with `require_heuristic`.
5. **LLM decision** — only the extracted interaction surface, current directory, and
   workspace go to an OpenAI-compatible endpoint, which returns JSON:
   `{is_waiting, action, text_to_send, press_enter, confidence, reason}`. Once decided,
   the same command and choice menu is not sent again because surrounding status UI changed.
   A failed LLM request also consumes that unchanged decision surface; a genuinely new
   command, menu, or question remains eligible.
   Requests for real work by the user or another person are not permission prompts. Clear
   handoffs are held locally; the LLM also checks for external prerequisites in any language.
   Neither suggested text nor an unsubmitted draft proves that work happened. The monitor
   never claims settings were changed, a device was operated, another person finished work,
   or required information was obtained just to keep a task moving. Continuation requires
   actual successful tool results for all prerequisites or an explicit user confirmation
   already in the transcript. Missing, partial, failed, or ambiguous evidence means hold.
   Safe tool/file approvals can still proceed so the agent can actually perform the work.
6. **Act** — `kitty @ send-text --match id:<window>` types the answer (+ Enter) directly
   into the target window without changing the active OS window, kitty tab, or pane. For
   Enter-only responses, cursor-aware capture detects approved Claude ghost suggestions and
   retypes the exact suggestion with Enter through the inactive-window-safe text transport. The monitor first re-reads that window and
   aborts if the approval screen has changed since the LLM request began.
7. **Keep awake** — newly detected work or decisions and meaningful output in any monitored
   tab renew one shared, finite system-sleep lease. Unchanged screens never renew it.

If auto mode reports that its safety model or classifier is unavailable, overloaded, or
rate-limited for the configured interval, the monitor sends `Shift+Tab` once to switch that
tab back to manual mode. It will not send the key again unless the error disappears and
later returns.

When Claude finishes by explicitly saying the classifier blocked execution and asks you to
say or type `retry`, the monitor switches that tab from auto to manual mode. After a later
screen capture confirms manual mode and an empty input line, it submits `retry` to that exact
window without changing focus or calling the LLM.

When any supported terminal agent reports a retryable model/account-capacity failure, the
monitor handles it locally without asking the LLM. This includes messages such as
`Selected model is at capacity`, even without an error prefix or HTTP status code.
Codex's `Ask Codex to do anything` placeholder counts as empty input when kitty
reports the cursor at its start. Additional draft lines block retry, even if the
first line is blank. The monitor rechecks the input immediately before retrying.
It types `retry` without a newline, waits briefly for paste handling to settle, and
sends a separate native Enter key to the same window. Before Enter, it verifies
that the input still contains only `retry` and the cursor is at its end. A changed
draft, task, or tmux target cancels submission; typing-related shortcut hints,
warning badges, background-terminal counters, and clock updates do not.
A failed submission never appends another `retry`.
If submission is withheld, the log identifies whether input, cursor metadata,
screen context, or the Enter transport failed.
It waits 5 minutes before the first `retry`, then waits 10 minutes after a repeated failure,
then 30 minutes before the third and final retry. When keep-awake is enabled, the shared inhibitor stays active throughout this
bounded sequence. If the third retry returns another matching failure, no further retries are
sent and the retry hold is released; activity from unrelated tabs still keeps its normal lease.
Permanent failures such as invalid model IDs, authentication errors, and `404 model_not_found`
are never retried automatically.
If an agent redraws the exact same capacity error after a retry, the monitor waits
up to one minute for visible progress before scheduling the next attempt or
stopping after the third. It never sends a retry while the task is visibly running.

Keep-awake is disabled by default and can be enabled with `--keep-awake` or in
`config.json`. The monitor owns at most one inhibitor process, even if the screen changes
every poll or two monitor instances are started. A newly recognized running task, foreground
process, decision, or approval prompt starts a `keep_awake_lease_seconds` lease. Meaningful
new terminal output or a successful automated action renews its deadline. An unchanged task
or decision does not renew the lease, so a stale prompt cannot prevent system sleep forever.
After the deadline passes without activity, the inhibitor exits even when the prompt remains
visible; later activity starts a fresh inhibitor. Stopping the monitor releases it immediately.
A bounded transient-model retry sequence temporarily suspends expiry until it succeeds or
exhausts its three attempts.

Silent SSH sessions do not count as running tasks. Changing mosh disconnect indicators,
such as `Last contact ... ago`, and SSH/mosh network-error status also do not renew the
lease. With no active work in another monitored tab, normal sleep is allowed after the idle
lease following the last genuine remote output.

- macOS uses `caffeinate -i`; it prevents idle system sleep but still allows display sleep.
- Linux uses `systemd-inhibit`, falling back to `gnome-session-inhibit`.
- Windows uses the native `SetThreadExecutionState` system-sleep assertion.
- Unsupported systems keep monitoring normally and log that no inhibitor is available.

Window-specific log entries end with JSON containing the exact visible command/context and
the model's chosen action and short rationale, for example
`{"context":"kill 3083188 3083199","action":"1 + Enter","reason":"safe high-PID cleanup"}`.
Context is extracted locally from the screen rather than echoed by the model, saving output
tokens and preserving the original command. Off-screen command recovery sends only the latest
validated approval block, or an explicitly marked adjacent visible tail when the agent UI has
discarded the beginning, never surrounding scrollback. Each process startup also logs the package
`version` and `build_date` so the running code can be identified from the log.
Console entries have a blank line between them for easier review; the file remains compact
with exactly one newline per entry.

For safe prompts the model picks the choice that keeps the task moving. File changes and
removals inside the tab's workspace and numeric-PID process cleanup are allowed. Clearly
local Docker test-database resets are also allowed when they are part of a local test/gate
workflow; production, remote, shared, or ambiguous database deletion still requires review.
Workspace-local development environment loading and local environment-value inspection are
also allowed when nothing is transmitted elsewhere. `auto_mode` controls whether a safe
"switch to auto mode" choice is preferred. It defaults to `false`, so the model normally
ignores auto-mode choices and selects the best safe persistent or one-time non-auto approval.
Auto mode never makes an unsafe current command safe.
Absolute and external paths are not rejected merely for being outside the reported workspace.
Harmless operations such as changing directory, inspecting files, loading development
environment files, setting shell variables, and running tests/builds are approved based on
their effects. For SSH/mosh tabs, the remote workspace is inferred from visible commands
rather than compared with kitty's local launcher directory.
Writes under `~/.claude/jobs/*/tmp/*` count as safe test/job artifacts, and an "always allow"
choice scoped to the exact job `tmp` directory is preferred. Broader `~/.claude` access is
not allowed persistently. Ordinary test artifacts may be created, modified, or cleaned up in
OS temporary directories. A `kill` whose targets are all PID 1000 or above is safe. Any narrowly
matched name kill is also safe for a development/test process launched by the agent in the
current task; this is provenance-based and does not use a filename allowlist. Broad patterns,
generic runtimes, system daemons, and unproven name kills require review. For safe commands,
the model prefers a safely
scoped "always allow" or "don't ask again" choice so subsequent work continues without the
same prompt. It falls back to one-time approval when persistent permission is unavailable,
broad, or ambiguous. Approval labels such as `Parse error`, `Contains simple_expansion`, and
`cannot be statically analyzed` are not command failures; the model evaluates the underlying
command and approves it when safe. Other choices that would change or remove files outside
the workspace, reboot/shutdown the host, or perform system-wide destructive operations are
left untouched for human review. The workspace is the nearest Git root above the tab's
current directory, or the current directory when it is not in a repo.

## Clipboard Files And Images To An Agent

`copy_clipboard_to_agent.py` is an independent, on-demand command. It needs no
LLM key and works without the approval monitor running. A kitty-native shortcut
uploads files copied in Finder to the originating pane's SSH server, preserving
their names and contents. It supports any regular file, including TXT, PDF,
HTML, source code, audio, and archives, and accepts multiple copied files:

```text
/tmp/ktm_coding_agent/file-<unique-id>/original-name.pdf
```

When the clipboard contains image content instead of copied files, it captures
the image with `clip2png` and uses the existing snapshot layout:

```text
/tmp/ktm_coding_agent/image-<unique-id>/snapshot.png
```

On a local agent pane, it saves the files under the same local root instead.
Your clipboard is preserved. Remote uploads use a separate SSH connection and
the same SSH alias, user, key, and port as the terminal connection. Existing mosh
tabs with labels such as `-# Genie |` are supported; their UDP port is never used
as an SSH port.

Mosh-client labels retain the host but may omit custom SSH options used at
connection time. Keep those options in the SSH alias configuration, or set the
explicit host/port overrides described below.

Install the default **Ctrl+Option+Cmd+V** shortcut on macOS:

```sh
python3 scripts/install_clipboard_shortcut.py
```

The installer backs up `kitty.conf` and adds one managed keybinding block. Reload
kitty configuration with **Ctrl+Cmd+,**. You can change the key with
`--hotkey ctrl+alt+cmd+i` or set the capture executable with
`--clip2png /absolute/path/to/clip2png`. The shortcut starts the helper in the
background without changing focus or opening a terminal window.

To use it, select one or more files in Finder and press **Cmd+C**, or copy image
content. Focus the agent's text input and press the shortcut. Wait for the
remote paths to appear, add your question, and press Enter yourself. Paths with
spaces or shell metacharacters are quoted; multiple paths are pasted together
without newline or Enter. Copied files take priority over any image preview.
Existing drafts are supported: leave the cursor at the desired insertion point,
including on wrapped or multiline input rows. The helper inserts the paths there
without clearing the draft; you do not need to move to the first line.
Plain clipboard text (even a filesystem path) is not treated as a file.
Folders and other non-regular files are rejected; zip a folder first. Filenames
with control characters are rejected to keep the pasted paths safe. Files are
transferred unchanged, but the agent needs suitable tools to analyze their format.
macOS notifications report completion or errors. Details are saved in
`~/.local/share/kitty-tab-monitor/clipboard-upload.log`. A connection or input
change during upload leaves the file uploaded but skips the paste; its path is
included in the notification and log. The helper checks the whole visible draft
and cursor position, so keep the intended remote tmux pane on the same input
without editing or moving the cursor while transferring. It does not track remote
tmux pane IDs or paths inside containers.
The target check ignores process metadata ordering, cwd bookkeeping, recognized
UI timers, context counters, tmux clocks, and the Codex spinner in tmux titles.
If a safety check skips the paste, its reason distinguishes an SSH destination
change, a foreground session change, and an input or cursor change.

When an SSH destination cannot be recovered from process metadata, explicitly
associate that kitty pane with an SSH alias (run locally for that window ID):

```sh
kitty @ set-user-vars --match id:7 ktm_ssh_host=Genie
# Optional for connections using a port outside the alias configuration:
kitty @ set-user-vars --match id:7 ktm_ssh_port=2222
# Clear the override after disconnecting or changing hosts:
kitty @ set-user-vars --match id:7 ktm_ssh_host ktm_ssh_port
```

To upload any existing file without pasting anything, useful for diagnostics
(repeat `--file` to upload multiple files):

```sh
python3 scripts/copy_clipboard_to_agent.py --window-id 7 --file /tmp/report.pdf --no-paste
```

The command uses `KITTY_LISTEN_ON` / `KTM_SOCKET` or discovers a single owned
Unix socket. SSH authentication must already work without prompting. Each
upload directory is private (0700), its file is 0600, and incomplete transfers
are not published under the final filename. Nothing is pasted unless every
selected file uploads successfully; an error reports paths already uploaded.
Each file transfer has a five-minute timeout. Local capture files are cleaned up after
the transfer. Uploaded files remain available for the agent; this command does
not automatically delete earlier snapshots.

## Requirements

- kitty with remote control enabled (see `install.sh`)
- Python 3.8+ (no third-party packages — uses only the stdlib)
- An `OPENAI_API_KEY`

## Install

```bash
./install.sh                 # enables allow_remote_control + listen_on in kitty.conf
# quit & reopen kitty
cp .env.example .env         # then edit .env: OPENAI_API_KEY, OPENAI_BASE_URL
kitty @ set-tab-title tab-monitor   # in the tab you'll run the monitor from
./run.sh --dry-run           # observe decisions without typing anything
./run.sh                      # go live
```

Keep-awake behavior can also be overridden for one run:

```bash
./run.sh --keep-awake --keep-awake-lease-seconds 600  # 10 minutes since last activity
./run.sh --no-keep-awake  # override an enabled environment or custom config
```

Run `./run.sh --help` for all command-line options.

### Credentials via `.env`

Put your key and base URL in a `.env` file **next to `config.json`**:

```
OPENAI_API_KEY=sk-...
OPENAI_BASE_URL=https://api.openai.com/v1
# If kitty.conf uses `allow_remote_control password`:
KITTY_RC_PASSWORD=...
```

The loader reads `.env` automatically. Real shell environment variables (if set)
override the file, and `.env` is git-ignored. `OPENAI_BASE_URL` lets you point at any
OpenAI-compatible gateway.

`KITTY_RC_PASSWORD` is passed to kitty through the child-process environment rather than
the command line. Password mode also requires `KITTY_PUBLIC_KEY`, which kitty injects into
new child processes. The installer's default `socket-only` mode needs neither variable.

Requests are **streamed** (the client reassembles the SSE chunks) because some gateways
— including Codex-style proxies — reject non-streaming calls with `stream must be true`.
This is transparent and also works against stock OpenAI. A browser-like `User-Agent` is
sent so Cloudflare-fronted gateways don't return `403 error 1010`.

Run it from **inside a kitty window** so it can identify and exclude its own window. The
monitor uses `KITTY_LISTEN_ON` when available; otherwise it discovers the current user's
`/tmp/kitty-*` socket. Set `kitty_socket` in `config.json` (or `KTM_SOCKET`) when using a
custom socket path or when more than one kitty instance is running.

## Configuration (`config.json`)

| key | meaning |
|-----|---------|
| `model` | model name your endpoint accepts (this setup uses `gpt-5.6-sol`) |
| `poll_interval` | seconds between passes (default: 2) |
| `stable_polls` | identical screens in a row before a tab counts as "paused" |
| `capture_lines` | how many trailing lines are sent to the LLM |
| `auto_mode_fallback_seconds` | delay before one-time `Shift+Tab` recovery (default: 120) |
| `auto_mode` | prefer safe choices that switch the agent to auto mode (default: false) |
| `keep_awake` | enable the shared, activity-renewed system-sleep lease (default: false) |
| `keep_awake_lease_seconds` | seconds after the last new task, decision, output, or action before release (default: 600) |
| `action_cooldown` | min seconds between actions on the same tab |
| `max_actions_per_min` | global rate limit |
| `min_confidence` | ignore LLM decisions below this |
| `dry_run` | log what it would do, type nothing |
| `require_heuristic` | only call the LLM on screens that look like prompts |
| `skip_password_prompts` | never answer password/secret prompts |
| `send_denylist` | regexes; refuse to type matching text |
| `window_title_include` | only watch tabs whose title matches (empty = all) |
| `window_title_exclude` | never touch matching tabs (default: `tab-monitor`) |
| `extra_decision_patterns` | case-insensitive multiline regexes that mark additional local decision candidates |
| `extra_password_patterns` | case-insensitive multiline regexes for additional secret/password prompts |
| `extra_running_patterns` | case-insensitive multiline regexes for additional visible running states |
| `extra_continuation_values` | exact case-insensitive short answers handled locally with Enter |
| `kitty_socket` | kitty control socket; normally inherited from `KITTY_LISTEN_ON` |

The extension lists let new agent output formats or languages be added without changing
Python code. They only widen local candidate, password, running-state, and continuation
detection. They do not bypass response validation, the send guard, confidence thresholds,
or the LLM's language-independent safety policy. Keep patterns anchored to the actual prompt
or status line where possible; broad words can make ordinary transcript look interactive.

The monitor deliberately does not run language identification first. Terminal captures often
mix natural language, source code, commands, and fixed English TUI labels, while identifying a
language does not identify intent. Structural menu/input extraction and narrow local patterns
are cheaper and more reliable; the LLM handles semantic ambiguity only after that pre-filter.

Env overrides: `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `KITTY_RC_PASSWORD`, `KTM_MODEL`,
`KTM_SOCKET`, `KTM_AUTO_MODE`, `KTM_AUTO_MODE_FALLBACK_SECONDS`, `KTM_KEEP_AWAKE`,
`KTM_KEEP_AWAKE_LEASE_SECONDS`, `KTM_DRY_RUN`.

CLI overrides are `--auto-mode` and `--no-auto-mode`.

## ⚠️ Safety

This types into live shells **without confirmation** and will auto-answer prompts —
**including safety prompts meant for a human** (like Claude Code's own approval gates).
That is powerful and risky. Mitigations built in, all configurable:

- The LLM is instructed to proceed with safe and workspace-local actions. Narrow exceptions
  cover local Docker test cleanup, exact Claude job `tmp` artifacts, and creating or modifying
  ordinary files in OS temporary directories. Other out-of-workspace file changes/removals
  and system reboot/shutdown actions require human review.
- `send_denylist` blocks typing dangerous strings regardless of the LLM.
- Control characters and embedded newlines are rejected before text reaches kitty.
- Failed or empty kitty screen reads are logged and retried without discarding the last valid
  stability state.
- `skip_password_prompts` avoids secret prompts.
- `window_title_include` lets you **scope it to specific tabs** (strongly recommended —
  e.g. only tabs titled `agent`).
- `dry_run` / `--dry-run` and `min_confidence` for cautious rollout.
- Per-tab cooldown + global rate limit prevent runaway keystroke loops.

Start with `--dry-run` and a narrow `window_title_include` before going fully automatic.

## Uninstall

Remove the `allow_remote_control` / `listen_on` lines from `kitty.conf` (a timestamped
backup was saved by `install.sh`), and stop the process.

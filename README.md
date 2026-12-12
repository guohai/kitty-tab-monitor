# kitty-tab-monitor

Automate safe coding-agent approvals across Kitty tabs, upload clipboard files and images with a preview lightbox, and get copyable help for shell commands. Works with local shells, SSH, mosh, and tmux.

## Quick start

You need Kitty, Python 3.8+, and an OpenAI-compatible endpoint with an API key for model-backed features.

1. From the checkout, run `./install.sh` to enable Kitty remote control. Quit and reopen Kitty.
2. Copy `.env.example` to `.env` if you haven't configured it yet. Set `OPENAI_API_KEY` and `OPENAI_BASE_URL`. Set `KTM_MODEL` if your endpoint uses a different model than `config.json`.
3. From a dedicated local Kitty tab, run `./run.sh --dry-run` to preview approval decisions. Stop with Ctrl+C, then start the monitor:

   ```sh
   ./run.sh --keep-awake --shell-failure-help
   ```

`--keep-awake` prevents system sleep during detected work and for a 10-minute grace period. `--shell-failure-help` enables automatic hints for shell failures. Run one monitor per Kitty socket. Use `KTM_SOCKET` to select a specific socket.

## macOS shortcuts

Install **Ctrl+Option+Cmd+V** for clipboard uploads with `clip2png` installed:

```sh
python3 scripts/install_clipboard_shortcut.py
```

Use `--clip2png /path/to/clip2png` if the installer can't find it, or `--hotkey` to choose a different binding.

- **Ctrl+Option+Cmd+E** explains the last completed shell command and its output.
- **Ctrl+Option+Cmd+B** shows or hides the tab bar in the current Kitty window.
- **Ctrl+Option+Cmd+S** saves the current Kitty OS window's tabs to `~/.config/kitty/sessions/kitty-tab-monitor.kitty-session`.
- **Ctrl+Option+Cmd+L** restores that saved Kitty session.

Add these bindings to `~/.config/kitty/kitty.conf`, using the absolute path to your checkout:

```conf
map ctrl+alt+cmd+e kitten /absolute/path/to/kitty-tab-monitor/kittens/explain_shell_command.py
map ctrl+alt+cmd+b kitten /absolute/path/to/kitty-tab-monitor/kittens/toggle_tab_bar.py
map ctrl+alt+cmd+s save_as_session --save-only --use-foreground-process ~/.config/kitty/sessions/kitty-tab-monitor.kitty-session
map ctrl+alt+cmd+l goto_session ~/.config/kitty/sessions/kitty-tab-monitor.kitty-session
```

The save mapping uses Kitty's native `save_as_session` action with a fixed path. It records the current tabs, layouts, working directories, and foreground processes when Kitty shell integration can report them. Kitty's SSH kitten connections can be restored. Existing remote SSH, mosh, or tmux processes must still be available when the session is restored. Press **Ctrl+Cmd+,** in Kitty to reload the bindings.

## Clipboard files and images

Copy one or more regular files in Finder or copy an image. Place the cursor in the agent's draft and press **Ctrl+Option+Cmd+V**. The helper saves each file under `/tmp/ktm_coding_agent/<unique-directory>/` on the target machine and pastes its path at the cursor. Files keep their names and bytes. Images copied as pixels become `snapshot.png`. Zip folders before copying them.

The local lightbox previews the batch after the paste. It shows image thumbnails, first PDF pages, text excerpts, ZIP listings, and file details. With `ffmpeg` or `ffprobe` installed locally, it can also show MP4/MOV frames and audio metadata. Use **Up/Down** to page through a large batch and **Enter** to close the lightbox. Press **Enter** again when you're ready to submit the draft.

Clipboard uploads run independently of the monitor and model key. Remote destinations use non-interactive SSH. On Linux, run `python3 scripts/copy_clipboard_to_agent.py --window-id 7 --file /path/to/file` from a separate local shell. Use `kitty @ ls` to find the agent's window ID and repeat `--file` for a batch.

If a connection or draft changes during upload, the notification and `~/.local/share/kitty-tab-monitor/clipboard-upload.log` report the saved paths. If the helper can't infer a remote destination, set the Kitty window's SSH alias:

```sh
kitty @ set-user-vars --match id:7 ktm_ssh_host=Genie
```

Replace `7` with the target window ID. Put any custom port or identity in the SSH alias.

## Shell command help

**Manual help** reads the last completed command and its full available output from Kitty shell integration or the terminal transcript. It gives a short fix for straightforward errors and a fuller explanation for substantial output. If the model rejects a request for length, the shortcut retries with an excerpt and labels the result.

**Automatic help** runs with `--shell-failure-help`. It waits one second after detecting a failure, then sends the visible command and a short output excerpt to the model. If the model is unavailable, common errors get a local hint. Automatic hints appear when the original shell is focused and idle.

The overlay wraps text in a centered column and keeps **Enter: close** near the bottom. Shell help works with recognizable prompts in Kitty, SSH, mosh, and visible tmux panes. It skips coding-agent screens and ambiguous splits. Remote output and exit codes are limited to what Kitty can see.

## Approval controls

The monitor can type replies into live terminals, including background tabs. Use `window_title_include` in `config.json` to restrict it to specific tabs, and start with `--dry-run` to check its decisions. The configured model receives the relevant visible prompt and basic tab and workspace context. Secret prompts and unfinished human prerequisites are held for review.

### Add personal approval rules

1. Create or open `approval-rules.local.md` beside `config.json`. If you start the monitor with `--config /path/to/custom.json`, put the rules file beside `custom.json`.
2. Write one `rule_id: value` line for each bundled rule you want to tighten. Add Markdown bullets for restrictions specific to your workflow. This example allows one-time approvals and requires manual review for test database changes and deployments.

   ```text
   approval.preference: one_time
   approval.test_database: manual_review

   - Require human review before running a deployment command.
   ```

3. Stop the running monitor and start it with `./run.sh --dry-run`. Check a matching prompt for the expected approval or hold in the monitor log. When you're satisfied, stop the dry run and restart with your usual flags. The monitor loads rules at startup.

| Rule ID | Accepted value | Effect |
| --- | --- | --- |
| `approval.preference` | `one_time` | Allow safe one-time approvals. Hold menus that only offer persistent permission or auto mode. |
| `approval.preference` | `manual_review` | Require review for every approval or continuation. |
| `approval.workspace_edits` | `manual_review` | Require review for workspace file edits. |
| `approval.test_database` | `manual_review` | Require review for local test database resets and cleanup. |
| `approval.claude_job_artifacts` | `manual_review` | Require review for writes to Claude job artifacts. |
| `approval.temporary_artifacts` | `manual_review` | Require review for temporary artifact writes and cleanup. |
| `approval.process_stop` | `manual_review` | Require review for stopping processes. |
| `approval.user_service_restart` | `manual_review` | Require review for restarting a user-scoped service. |

The monitor replaces the matching [bundled rule](kitty_tab_monitor/approval-rules.md) before sending the effective policy to the model. Each ID can appear once. An unknown ID or invalid value is reported in the monitor log and blocks the model request. Markdown bullets add restrictions alongside the effective rules and external prerequisites.

For a user's personal rule, edit `approval-rules.local.md`. Git ignores this file in the checkout. Edit the bundled policy to change the defaults for everyone. The configured model receives the personal rules, so keep credentials out of the file. If you use a custom `system_prompt`, include `{approval_rules}` where the merged rules should appear.

### Retries and logs

Retryable agent capacity errors can trigger retries after 5, 10, and 30 minutes when the input is clear. The monitor logs decisions in `~/.local/share/kitty-tab-monitor/monitor.log`.

Run `./run.sh --help` for configuration options.

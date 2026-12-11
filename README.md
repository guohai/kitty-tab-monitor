# kitty-tab-monitor

Automatically handle safe approval prompts in Kitty, send clipboard files and images to coding agents, and explain shell commands in a copyable overlay. Works with local tabs and visible SSH, mosh, and tmux sessions.

## Quick start

You need Kitty, Python 3.8+, and an OpenAI-compatible endpoint with an API key for model-backed features.

1. From the checkout, run `./install.sh` to enable Kitty remote control. Quit and reopen Kitty.
2. Copy `.env.example` to `.env` if you haven't configured it yet. Set `OPENAI_API_KEY` and `OPENAI_BASE_URL`. Set `KTM_MODEL` if your endpoint uses a different model than `config.json`.
3. In a dedicated local Kitty tab, preview approval decisions with `./run.sh --dry-run`. Stop the preview with Ctrl+C, then start the monitor:

   ```sh
   ./run.sh --keep-awake --shell-failure-help
   ```

`./run.sh` enables automatic approvals. `--keep-awake` keeps the system awake during detected work and for a 10-minute grace period by default. `--shell-failure-help` enables automatic shell suggestions. Run one action-sending monitor per Kitty socket. Restart the existing monitor to change its flags.

## macOS shortcuts

**Ctrl+Option+Cmd+V** sends copied Finder files or an image to the active agent. With `clip2png` installed, run:

```sh
python3 scripts/install_clipboard_shortcut.py
```

Use `--clip2png /path/to/clip2png` if the installer can't find it, or `--hotkey` to choose a different binding.

**Ctrl+Option+Cmd+E** explains the latest completed shell command, including successful ones. Add this line to `~/.config/kitty/kitty.conf` with the absolute path to your checkout:

```conf
map ctrl+alt+cmd+e kitten /absolute/path/to/kitty-tab-monitor/kittens/explain_shell_command.py
```

Run `kitty @ load-config` from a local Kitty tab after setting the bindings.

## Clipboard files and images

Copy one or more regular files in Finder, or copy an image. Focus the agent's input at the desired insertion point and press **Ctrl+Option+Cmd+V**. The helper saves the files under `/tmp/ktm_coding_agent/` and pastes their paths into the draft for you to submit.

Finder files keep their original names and bytes, with any extension or none. Clipboard image content is saved as `snapshot.png`. Zip folders first. Remote tabs transfer over SSH and require non-interactive SSH authentication. Clipboard uploads work independently of the monitor and its model key.

If a connection or draft changes during upload, the notification and `~/.local/share/kitty-tab-monitor/clipboard-upload.log` report the saved paths. If the helper can't infer a remote destination, set the Kitty window's SSH alias:

```sh
kitty @ set-user-vars --match id:7 ktm_ssh_host=Genie
```

Replace `7` with the target window ID. Put any custom port or identity in the SSH alias.

## Shell command help

Automatic help waits one second after it detects a regular shell failure. It sends the visible command, recognized exit status, and a bounded output excerpt to the configured model. Common tmux, Git, directory, npm, Python, and PATH errors have local hints when the model is unavailable.

The suggestion opens in a copyable overlay if the original window still has focus and the prompt is idle. If you move away, use **Ctrl+Option+Cmd+E** when you return to the same completed command. Press Enter to close the overlay. You choose whether to run a suggestion.

Shell help reads the rendered pane locally and skips interactive AI agents. SSH and mosh hosts need no extra tools or hooks. It needs a recognizable shell prompt and visible command output or status. Hidden tmux windows and ambiguous splits are skipped.

## Approval controls

The monitor can type replies into live terminals, including background tabs. Use `window_title_include` in `config.json` to restrict it to specific tabs, and start with `--dry-run` to check its decisions. The configured model receives the relevant visible prompt and basic tab and workspace context. Secret prompts and unfinished human prerequisites are held for review.

Retryable agent capacity errors can trigger retries after 5, 10, and 30 minutes when the input is clear. The monitor logs decisions in `~/.local/share/kitty-tab-monitor/monitor.log`.

Run `./run.sh --help` for options. Use `KTM_SOCKET` to select a specific Kitty socket and `--keep-awake-lease-seconds` to adjust the grace period.

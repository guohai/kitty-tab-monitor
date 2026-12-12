"""Configuration: defaults, JSON file overlay, and environment overrides."""
from __future__ import annotations

import dataclasses
import json
import os
from dataclasses import dataclass, field
from pathlib import Path


def _parse_dotenv(path: Path) -> dict:
    """Minimal .env parser: KEY=value, optional `export`, # comments, quotes."""
    result: dict[str, str] = {}
    try:
        text = path.read_text()
    except OSError:
        return result
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        result[key] = val
    return result


DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-6.2-sol"  # for the monitor and the assistant

# Setting names the monitor no longer reads, with their replacements.
RENAMED_ENV = {"OPENAI_API_KEY": "KTM_API_KEY", "OPENAI_BASE_URL": "KTM_BASE_URL"}
RENAMED_FIELDS = {"openai_api_key": "api_key", "openai_base_url": "base_url"}


@dataclass
class Config:
    # --- LLM (OpenAI-compatible) ---
    api_key: str = ""                           # usually from KTM_API_KEY in .env
    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL                  # usually from KTM_MODEL in .env

    # --- polling / pause detection ---
    poll_interval: float = 2.0                  # seconds between passes
    stable_polls: int = 2                       # identical screens in a row => "paused"
    capture_lines: int = 40                     # last N lines sent to the LLM
    auto_mode_fallback_seconds: float = 120.0    # switch to manual after classifier outage
    shell_failure_help: bool = False           # opt in to sending failed shell commands to the model

    # --- assistant pane (shell explain and screen questions) ---
    assistant_api_key: str = ""                 # KTM_ASSISTANT_API_KEY, else the monitor's key
    assistant_base_url: str = DEFAULT_BASE_URL
    assistant_model: str = DEFAULT_MODEL
    assistant_pane_percent: int = 40            # share of the split given to the pane
    assistant_shared: bool = field(default=False, init=False)  # uses the monitor's key and URL

    # --- system sleep lease ---
    keep_awake: bool = False                    # opt in to preventing idle system sleep
    keep_awake_lease_seconds: float = 600.0     # idle grace after pending work clears

    # --- acting ---
    action_cooldown: float = 8.0                # min seconds between actions on one tab
    max_actions_per_min: int = 6                # global rate limit
    min_confidence: float = 0.55                # ignore LLM decisions below this
    dry_run: bool = False                       # log what it *would* do, type nothing
    auto_mode: bool = False                     # prefer choices that enable agent auto mode

    # --- gating / safety ---
    require_heuristic: bool = True              # only call LLM when a screen looks like a prompt
    skip_password_prompts: bool = True          # never answer password/secret prompts
    max_send_len: int = 120                     # refuse to type anything longer
    send_denylist: list[str] = field(default_factory=lambda: [
        r"rm\s+-rf", r"mkfs", r"dd\s+if=", r"drop\s+table",
        r"git\s+push\b.*--force", r"shutdown", r"reboot", r":\(\)\s*\{", r">\s*/dev/sd",
    ])
    window_title_include: list[str] = field(default_factory=list)   # empty = all tabs
    window_title_exclude: list[str] = field(default_factory=lambda: ["tab-monitor"])
    extra_decision_patterns: list[str] = field(default_factory=list)
    extra_password_patterns: list[str] = field(default_factory=list)
    extra_running_patterns: list[str] = field(default_factory=list)
    extra_continuation_values: list[str] = field(default_factory=list)

    # --- plumbing ---
    kitty_socket: str = ""                      # e.g. unix:/tmp/kitty-1234; "" = inherit KITTY_LISTEN_ON
    kitty_rc_password: str = ""                 # usually from KITTY_RC_PASSWORD env
    log_file: str = "~/.local/share/kitty-tab-monitor/monitor.log"

    # --- prompts (may be given as a list of lines in config.json; joined on load) ---
    system_prompt: str = ""                     # legacy override for the bundled approval prompt
    local_approval_rules: str = field(default="", init=False)
    config_path: str = field(default="", init=False)   # where this config was loaded from
    renamed_settings: list = field(default_factory=list, init=False)  # old names still in use
    # Default template tokens: {tab_title}, {workspace}, {cwd}, and {screen_text}.
    user_prompt_template: str = ""

    @classmethod
    def load(cls, path: str | None = None) -> "Config":
        data: dict = {}
        cfg_path = Path(path).expanduser() if path else None
        if cfg_path and cfg_path.exists():
            data = json.loads(cfg_path.read_text() or "{}")
        known = {f.name for f in dataclasses.fields(cls) if f.init}
        cfg = cls(**{k: v for k, v in data.items() if k in known})
        cfg.config_path = str(cfg_path) if cfg_path and cfg_path.exists() else ""

        # Prompts are authored as line arrays in config.json for readability; join them.
        if isinstance(cfg.system_prompt, list):
            cfg.system_prompt = "\n".join(cfg.system_prompt)
        if isinstance(cfg.user_prompt_template, list):
            cfg.user_prompt_template = "\n".join(cfg.user_prompt_template)

        config_dir = cfg_path.parent if cfg_path else Path(__file__).resolve().parent.parent
        try:
            cfg.local_approval_rules = (config_dir / "approval-rules.local.md").read_text(encoding="utf-8")
        except FileNotFoundError:
            pass

        # Overlay a sibling .env file (next to config.json); a real shell
        # environment variable still wins over the .env file.
        dotenv = _parse_dotenv(cfg_path.parent / ".env") if cfg_path else {}
        env = {**dotenv, **os.environ}

        cfg.api_key = env.get("KTM_API_KEY", cfg.api_key)
        cfg.base_url = env.get("KTM_BASE_URL", cfg.base_url)
        cfg.renamed_settings = _stale(RENAMED_FIELDS, data, data, cfg_path.name if cfg_path else "")
        cfg.renamed_settings += _stale(RENAMED_ENV, dotenv, env, ".env")
        cfg.model = env.get("KTM_MODEL", cfg.model)
        _resolve_assistant(cfg, env.get("KTM_ASSISTANT_API_KEY", cfg.assistant_api_key),
                           env.get("KTM_ASSISTANT_BASE_URL", data.get("assistant_base_url", "")),
                           env.get("KTM_ASSISTANT_MODEL", data.get("assistant_model", "")))
        cfg.kitty_socket = env.get("KTM_SOCKET", env.get("KITTY_LISTEN_ON", cfg.kitty_socket))
        cfg.kitty_rc_password = env.get("KITTY_RC_PASSWORD", cfg.kitty_rc_password)
        if "KTM_KEEP_AWAKE" in env:
            cfg.keep_awake = str(env["KTM_KEEP_AWAKE"]).strip().lower() in (
                "1", "true", "yes", "on"
            )
        if "KTM_KEEP_AWAKE_LEASE_SECONDS" in env:
            try:
                cfg.keep_awake_lease_seconds = float(
                    env["KTM_KEEP_AWAKE_LEASE_SECONDS"]
                )
            except ValueError:
                pass
        if "KTM_AUTO_MODE_FALLBACK_SECONDS" in env:
            try:
                cfg.auto_mode_fallback_seconds = float(
                    env["KTM_AUTO_MODE_FALLBACK_SECONDS"]
                )
            except ValueError:
                pass
        if "KTM_AUTO_MODE" in env:
            cfg.auto_mode = str(env["KTM_AUTO_MODE"]).strip().lower() in (
                "1", "true", "yes", "on"
            )
        if "KTM_DRY_RUN" in env:
            cfg.dry_run = str(env["KTM_DRY_RUN"]).strip().lower() in ("1", "true", "yes", "on")
        if "KTM_SHELL_FAILURE_HELP" in env:
            cfg.shell_failure_help = env["KTM_SHELL_FAILURE_HELP"].strip().lower() in (
                "1", "true", "yes", "on"
            )
        return cfg

    def log_path(self) -> Path:
        p = Path(self.log_file).expanduser()
        p.parent.mkdir(parents=True, exist_ok=True)
        return p


def _resolve_assistant(cfg: Config, key: str, url: str, model: str) -> None:
    """Pick the assistant's key and address together, never pairing one with another's.

    Sharing the monitor's endpoint also shares its model unless one is named, since the
    assistant's default model may not exist on that endpoint.
    """
    same_address = url.rstrip("/") in ("", cfg.base_url.rstrip("/"))
    cfg.assistant_shared = not key and bool(cfg.api_key) and same_address
    if cfg.assistant_shared:
        key, url, model = cfg.api_key, cfg.base_url, model or cfg.model
    cfg.assistant_api_key, cfg.assistant_base_url = key, url or DEFAULT_BASE_URL
    cfg.assistant_model = model or DEFAULT_MODEL


def _stale(renames: dict, found: dict, current: dict, where: str) -> list:
    pairs = [f"{old} to {new}" for old, new in renames.items() if old in found and new not in current]
    return [", ".join(pairs) + f" in {where}"] if pairs else []


def monitor_key_problem(cfg: Config, environ=None) -> str:
    """Why the monitor's model settings stop it from starting, or ""."""
    environ = os.environ if environ is None else environ
    if cfg.renamed_settings:
        # A stale base URL would otherwise send the gateway key to the default address.
        return "rename " + "; ".join(cfg.renamed_settings) + "; the old names are no longer read"
    if not cfg.api_key:
        hint = "; OPENAI_API_KEY is no longer read" if "OPENAI_API_KEY" in environ else ""
        return f"KTM_API_KEY not set (.env, env, or config){hint}"
    return ""

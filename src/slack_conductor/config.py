import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv


@dataclass
class Config:
    mode: str = "client"
    runtime_adapter: str = "conductor"
    conductor_control: str = "native"
    engine: str = "claude"
    claude_binary: str = "claude"
    client_guidance: dict[str, str] = field(default_factory=dict)
    codex_binary: str = "codex"
    agy_binary: str = "agy"
    engine_model: str = ""
    engine_effort: str = ""
    engine_permission_policy: str = "read-only"
    headless_reserve_bytes: int = 1024**3
    headless_reserve_inodes: int = 4096
    archive_env_source: Path | None = None
    archive_claude_subagent_caches: bool = False
    archive_cache_dirs: list[str] = field(default_factory=list)
    server_url: str = ""
    server_host: str = "127.0.0.1"
    server_port: int = 8765
    client_id: str = "mac"
    pairing_allowed_users: list[str] = field(default_factory=list)
    pairing_allow_workspace_members: bool = False
    remote_token_file: Path | None = None
    repo: Path = field(default_factory=Path.cwd)
    worktree_base: str = ""
    workspace_root: Path | None = None
    conductor_db: Path = Path.home() / "Library/Application Support/com.conductor.app/conductor.db"
    state_dir: Path = Path.home() / "Library/Application Support/slack-conductor"
    model: str = "Fable 5.2"
    effort: str = "high"
    send_mode: str = "steer"
    models: dict = field(
        default_factory=lambda: {
            "opus": "Opus 5.5",
            "sonnet": "Sonnet 5.5",
            "haiku": "Haiku 5.5",
            "fable": "Fable 5.2",
            "astra": "GPT-6.2 Astra",
            "sol": "GPT-6.2 Sol",
            "terra": "GPT-6.1 Terra",
            "luna": "GPT-6 Luna",
            "alpha": "Union Alpha Free",
        }
    )

    def __post_init__(self):
        if self.workspace_root is None:
            self.workspace_root = Path.home() / "conductor/workspaces" / self.repo.name

    @classmethod
    def load(cls, root: Path):
        path = root / "config.toml"
        data = tomllib.loads(path.read_text()) if path.exists() else {}
        for key in (
            "repo",
            "workspace_root",
            "conductor_db",
            "state_dir",
            "remote_token_file",
            "archive_env_source",
        ):
            if key in data:
                path_value = Path(data[key]).expanduser()
                if key == "remote_token_file" and not path_value.is_absolute():
                    path_value = root / path_value
                data[key] = path_value.resolve()
        cfg = cls(**data)
        if not isinstance(cfg.client_guidance, dict) or cfg.client_guidance.keys() - {"claude"}:
            raise ValueError("client_guidance must be a table with only a claude entry")
        if cfg.client_guidance:
            guidance = cfg.client_guidance["claude"]
            if not isinstance(guidance, str) or "\x00" in guidance:
                raise ValueError("client_guidance.claude must be text without NUL characters")
            if cfg.mode != "client" or cfg.runtime_adapter != "headless":
                raise ValueError("client_guidance requires a headless client")
        if cfg.send_mode not in {"queue", "steer"}:
            raise ValueError("send_mode must be queue or steer")
        if cfg.mode not in {"server", "client"}:
            raise ValueError("mode must be server or client")
        if cfg.runtime_adapter not in {"conductor", "headless"}:
            raise ValueError("runtime_adapter must be conductor or headless")
        if not isinstance(cfg.worktree_base, str):
            raise TypeError("worktree_base must be a remote branch such as origin/main")
        if cfg.worktree_base and (cfg.mode != "client" or cfg.runtime_adapter != "headless"):
            raise ValueError("worktree_base requires a headless client")
        if cfg.conductor_control not in {"native", "accessibility"}:
            raise ValueError("conductor_control must be native or accessibility")
        for name in ("headless_reserve_bytes", "headless_reserve_inodes"):
            value = getattr(cfg, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a nonnegative integer")
        if cfg.engine not in {"claude", "codex", "agy"}:
            raise ValueError("engine must be claude, codex or agy")
        if cfg.engine_permission_policy not in {"read-only", "workspace-write", "external-sandbox"}:
            raise ValueError(
                "engine_permission_policy must be read-only, workspace-write or external-sandbox"
            )
        if not isinstance(cfg.archive_claude_subagent_caches, bool):
            raise TypeError("archive_claude_subagent_caches must be a boolean")
        if not isinstance(cfg.archive_cache_dirs, list) or any(
            not isinstance(name, str)
            or not re.fullmatch(r"[a-zA-Z0-9_.-]+", name)
            or name in {".", "..", ".git"}
            for name in cfg.archive_cache_dirs
        ):
            raise ValueError("archive_cache_dirs must be a list of directory basenames")
        if not 1 <= cfg.server_port <= 65535:
            raise ValueError("server_port must be between 1 and 65535")
        if not cfg.client_id:
            raise ValueError("client_id must not be empty")
        if not isinstance(cfg.pairing_allowed_users, list) or any(
            not isinstance(user_id, str) or not re.fullmatch(r"[UW][A-Z0-9]+", user_id)
            for user_id in cfg.pairing_allowed_users
        ):
            raise ValueError("pairing_allowed_users must be a list of Slack user IDs")
        if not isinstance(cfg.pairing_allow_workspace_members, bool):
            raise TypeError("pairing_allow_workspace_members must be a boolean")
        cfg.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        return cfg


def validate_server_url(server_url: str):
    url = urlsplit(server_url)
    localhost = url.hostname in {"localhost", "127.0.0.1", "::1"}
    if url.scheme != "wss" and not (url.scheme == "ws" and localhost):
        raise ValueError("server_url must use wss (ws is allowed only for localhost)")
    if not url.netloc or url.username or url.password or url.fragment:
        raise ValueError("server_url must be a websocket URL without credentials or fragment")
    return url


def remote_credentials(config: Config) -> str:
    """Read the private remote bearer."""
    if config.mode not in {"server", "client"}:
        raise ValueError("remote credentials require server or client mode")
    if config.mode == "client":
        validate_server_url(config.server_url)
    if config.remote_token_file is None:
        raise RuntimeError("remote_token_file is required")
    path = config.remote_token_file
    if not path.is_file() or path.stat().st_mode & 0o077:
        raise RuntimeError("remote_token_file must exist with permissions 600")
    token = path.read_text().strip()
    if len(token) < 32:
        raise RuntimeError("remote_token_file must contain at least 32 characters")
    return token


def credentials(root: Path):
    env = root / ".env"
    if env.exists():
        if env.stat().st_mode & 0o077:
            raise RuntimeError(".env must have permissions 600 (chmod 600 .env)")
        load_dotenv(env, override=False)
    patterns = {
        "SLACK_BOT_TOKEN": r"xoxb-.+",
        "SLACK_APP_TOKEN": r"xapp-.+",
        "OWNER_SLACK_USER_ID": r"[UW][A-Z0-9]+",
        "SLACK_TEAM_ID": r"T[A-Z0-9]+",
    }
    values = {key: os.environ.get(key, "") for key in patterns}
    for key, pattern in patterns.items():
        if not re.fullmatch(pattern, values[key]):
            raise RuntimeError(f"Missing or invalid {key} in .env")
    return values

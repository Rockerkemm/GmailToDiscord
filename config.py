"""Configuration loaded from environment variables (see .env.example)."""

import os
from dataclasses import dataclass
from typing import Mapping


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    bot_token: str
    channel_id: int
    data_dir: str = "data"
    check_interval: int = 10
    log_level: str = "INFO"

    @property
    def client_secret_path(self) -> str:
        return os.path.join(self.data_dir, "client_secret.json")

    @property
    def token_path(self) -> str:
        return os.path.join(self.data_dir, "token.json")

    @property
    def state_path(self) -> str:
        return os.path.join(self.data_dir, "state.json")

    @property
    def pending_path(self) -> str:
        return os.path.join(self.data_dir, "pending.json")

    @property
    def alerts_path(self) -> str:
        return os.path.join(self.data_dir, "alerts.json")

    @property
    def commands_path(self) -> str:
        return os.path.join(self.data_dir, "commands.json")


def _int(env: Mapping[str, str], name: str, errors: list, default: int | None = None) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        if default is None:
            errors.append(f"{name} is not set")
            return 0
        return default
    try:
        return int(raw)
    except ValueError:
        errors.append(f"{name} must be a number, got {raw!r}")
        return 0


def load_config(env: Mapping[str, str] = os.environ) -> Config:
    errors: list[str] = []

    token = env.get("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        errors.append("DISCORD_BOT_TOKEN is not set")

    channel_id = _int(env, "DISCORD_CHANNEL_ID", errors)
    check_interval = _int(env, "CHECK_INTERVAL", errors, default=10)
    if check_interval < 5:
        errors.append("CHECK_INTERVAL must be at least 5 seconds")

    log_level = env.get("LOG_LEVEL", "INFO").strip().upper() or "INFO"
    if log_level not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
        errors.append(f"LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR, got {log_level!r}")

    if errors:
        raise ConfigError("Invalid configuration:\n  - " + "\n  - ".join(errors))

    return Config(
        bot_token=token,
        channel_id=channel_id,
        data_dir=env.get("DATA_DIR", "data").strip() or "data",
        check_interval=check_interval,
        log_level=log_level,
    )

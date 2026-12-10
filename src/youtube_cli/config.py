from __future__ import annotations

import configparser
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path

APP_NAME = "youtube-cli"
CONFIG_FILE_ENV = "YOUTUBE_CLI_CONFIG_FILE"


def config_path(environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    explicit_path = env.get(CONFIG_FILE_ENV, "").strip()
    if explicit_path:
        return Path(explicit_path).expanduser()

    config_home = env.get("XDG_CONFIG_HOME", "").strip()
    base_dir = Path(config_home).expanduser() if config_home else Path.home() / ".config"
    return base_dir / APP_NAME / "config.ini"


def load_config(path: Path | None = None) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(path or config_path())
    return parser


def clear_lastfm_api_key(path: Path | None = None) -> bool:
    destination = path or config_path()
    parser = load_config(destination)
    if not parser.has_section("lastfm"):
        return False
    removed = parser.remove_option("lastfm", "api_key")
    if not removed:
        return False
    if parser.has_section("lastfm") and not parser.items("lastfm"):
        parser.remove_section("lastfm")
    _write_config(parser, destination)
    return True


def _write_config(parser: configparser.ConfigParser, destination: Path) -> None:
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=destination.parent,
            prefix=f".{destination.name}.",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            os.chmod(temporary_path, 0o600)
            parser.write(handle)
        temporary_path.replace(destination)
        os.chmod(destination, 0o600)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()

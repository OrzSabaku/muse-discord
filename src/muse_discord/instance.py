"""Explicit Linux service layout; legacy checkout paths are used only outside this mode."""

import os
import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Instance:
    state: Path
    config: Path
    runtime: Path

    @classmethod
    def configured(cls):
        name = os.environ.get("MUSE_DISCORD_INSTANCE")
        if name is None:
            return None
        if not re.fullmatch("[a-zA-Z0-9_-]{1,48}", name):
            raise ValueError("invalid monitor instance name")
        suffix = Path("muse-discord") / name
        home = Path.home()
        run = os.environ.get("MUSE_DISCORD_RUNTIME_DIR")
        if not run and not os.environ.get("XDG_RUNTIME_DIR"):
            raise ValueError("isolated monitor requires a runtime directory")
        paths = cls(
            Path(
                os.getenv("MUSE_DISCORD_STATE_DIR")
                or Path(os.getenv("XDG_STATE_HOME") or home / ".local/state") / suffix
            ),
            Path(
                os.getenv("MUSE_DISCORD_CONFIG")
                or Path(os.getenv("XDG_CONFIG_HOME") or home / ".config") / suffix / "config.yaml"
            ),
            Path(run or Path(os.environ["XDG_RUNTIME_DIR"]) / suffix),
        )
        if not all(p.is_absolute() for p in (paths.state, paths.config, paths.runtime)):
            raise ValueError("isolated monitor paths must be absolute")
        return paths

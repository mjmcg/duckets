"""Runtime settings. Duckets' data always lives outside the source tree."""

from __future__ import annotations

from pathlib import Path

import platformdirs
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

SOURCE_ROOT = Path(__file__).resolve().parents[2]


def _work_tree_root() -> Path | None:
    """The git work tree that holds the package source, if there is one."""
    for parent in (SOURCE_ROOT, *SOURCE_ROOT.parents):
        if (parent / ".git").exists():
            return parent
    return None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DUCKETS_")

    data_dir: Path = Field(default_factory=lambda: Path(platformdirs.user_data_dir("duckets")))
    host: str = "127.0.0.1"
    port: int = 8423
    prices_enabled: bool = True
    finnhub_api_key: str | None = None
    timezone: str = "America/New_York"
    quicken_path: Path | None = None
    denylist: Path = Field(
        default_factory=lambda: Path.home() / ".config" / "duckets" / "denylist.txt"
    )

    @field_validator("quicken_path", "denylist")
    @classmethod
    def _expand_home(cls, value: Path | None) -> Path | None:
        return value.expanduser() if value is not None else None

    @field_validator("data_dir")
    @classmethod
    def _outside_source_tree(cls, value: Path) -> Path:
        value = value.expanduser().resolve()
        root = _work_tree_root()
        if root is not None and value.is_relative_to(root):
            raise ValueError(
                f"data_dir {value} is inside the source tree {root}; "
                "household data must live outside the repository"
            )
        return value

    @property
    def db_path(self) -> Path:
        return self.data_dir / "duckets.sqlite3"

    @property
    def households_dir(self) -> Path:
        return self.data_dir / "households"

    @property
    def list_path(self) -> Path:
        return self.data_dir / "households.json"

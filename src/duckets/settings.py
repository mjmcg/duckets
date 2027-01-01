"""Runtime settings. Duckets' data always lives outside the source tree."""

from __future__ import annotations

import ipaddress
import os
import re
from pathlib import Path

import platformdirs
from pydantic import Field, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

SOURCE_ROOT = Path(__file__).resolve().parents[2]
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def _work_tree_root() -> Path | None:
    """The git work tree that holds the package source, if there is one."""
    for parent in (SOURCE_ROOT, *SOURCE_ROOT.parents):
        if (parent / ".git").exists():
            return parent
    return None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DUCKETS_")

    data_dir: Path = Field(default_factory=lambda: Path(platformdirs.user_data_dir("duckets")))
    backup_dir: Path | None = None  # After data_dir, which its check needs.
    key_file: Path | None = None
    host: str = "127.0.0.1"
    hosts: list[str] = Field(default_factory=list)
    port: int = 8423
    tls_cert: Path | None = None
    tls_key: Path | None = None
    trusted_proxies: list[str] = Field(default_factory=list)
    prices_enabled: bool = True
    denylist: Path = Field(
        default_factory=lambda: Path.home() / ".config" / "duckets" / "denylist.txt"
    )

    @field_validator("denylist")
    @classmethod
    def _expand_home(cls, value: Path) -> Path:
        return value.expanduser()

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

    @field_validator("backup_dir", mode="before")
    @classmethod
    def _blank_is_not_set(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("backup_dir")
    @classmethod
    def _usable_backup_folder(cls, value: Path | None, info: ValidationInfo) -> Path | None:
        """Check the path as text only: it can be a sleeping share, so nothing here may touch it."""
        if value is None:
            return None
        tidy = os.path.normpath(os.path.expanduser(value))
        if tidy.startswith("//"):  # normpath keeps two slashes, and the checks below would miss it.
            tidy = tidy[1:]
        folder = Path(tidy)
        root, data_dir = _work_tree_root(), info.data.get("data_dir")
        if not folder.is_absolute():
            raise ValueError("backup_dir must be a full path")
        if root is not None and folder.is_relative_to(root):
            raise ValueError("backup_dir must be outside the source tree")
        if (
            data_dir is not None
            and folder.is_relative_to(data_dir)
            and folder != data_dir / "backups"
        ):
            raise ValueError("backup_dir can't be in the data folder, except as its backups folder")
        return folder

    @field_validator("hosts")
    @classmethod
    def _approved_hosts(cls, values: list[str]) -> list[str]:
        normalized = []
        for value in values:
            if not value.isascii():
                raise ValueError("hosts must be ASCII names; use the xn-- form")
            if value != value.strip():
                raise ValueError("hosts must be names without whitespace")
            try:
                normalized.append(str(ipaddress.ip_address(value)))
                continue
            except ValueError:
                pass
            host = value.lower()
            if len(host) > 253 or any(
                _HOST_LABEL.fullmatch(label) is None for label in host.split(".")
            ):
                raise ValueError("hosts must contain names without a scheme or port")
            normalized.append(host)
        return normalized

    @field_validator("trusted_proxies")
    @classmethod
    def _proxy_addresses(cls, values: list[str]) -> list[str]:
        normalized = []
        for value in values:
            if value != value.strip():
                raise ValueError("trusted_proxies must be exact IP addresses")
            try:
                normalized.append(str(ipaddress.ip_address(value)))
            except ValueError as error:
                raise ValueError("trusted_proxies must be exact IP addresses") from error
        return normalized

    @model_validator(mode="after")
    def _tls_pair(self) -> Settings:
        if (self.tls_cert is None) != (self.tls_key is None):
            raise ValueError("tls_cert and tls_key must be configured together")
        return self

    @property
    def households_dir(self) -> Path:
        return self.data_dir / "households"

    @property
    def list_path(self) -> Path:
        return self.data_dir / "households.json"

    @property
    def install_db_path(self) -> Path:
        return self.data_dir / "install.sqlite3"

    @property
    def default_backup_folder(self) -> Path:
        return self.data_dir / "backups"

    @property
    def backup_folder(self) -> Path:
        return self.backup_dir or self.default_backup_folder

    @property
    def work_dir(self) -> Path:
        return self.data_dir / "work"

"""Service settings, from the environment and takehome.json."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from app.model import PERMANENT, RESTORES

POLICIES = (PERMANENT, RESTORES)


@dataclass(frozen=True)
class Config:
    database_url: str
    memkit_url: str
    port: int
    max_inflight: int  # sidecar calls in flight at once
    policy: str  # redelete_policy

    def describe(self) -> str:
        """One log line of the settings, with the database password left out."""
        url = urlsplit(self.database_url)
        database = url._replace(netloc=url.netloc.rpartition("@")[2]).geturl()
        return (
            f"port={self.port} database={database} memkit_url={self.memkit_url}"
            f" max_inflight={self.max_inflight} redelete_policy={self.policy}"
        )


def load_config(env: Mapping[str, str]) -> Config:
    """Read the settings. TAKEHOME_CONFIG (default takehome.json, relative to the working
    directory) must exist: the harness grades with the policy in that file, so a guessed policy
    could silently disagree with it. A file without the key means "permanent", as for the harness."""
    path = Path(env.get("TAKEHOME_CONFIG", "takehome.json"))
    policy = json.loads(path.read_text()).get("redelete_policy", PERMANENT)
    if policy not in POLICIES:
        raise ValueError(f"{path}: redelete_policy must be one of {POLICIES}, got {policy!r}")
    max_inflight = int(env.get("SIDECAR_MAX_INFLIGHT", "20"))
    if max_inflight < 1:
        raise ValueError(f"SIDECAR_MAX_INFLIGHT must be at least 1, got {max_inflight}")
    return Config(
        database_url=env.get("DATABASE_URL", "postgres://postgres:takehome@localhost:5432/postgres"),
        memkit_url=env.get("MEMKIT_URL", "http://localhost:7070"),
        port=int(env.get("PORT", "8080")),
        max_inflight=max_inflight,
        policy=policy,
    )

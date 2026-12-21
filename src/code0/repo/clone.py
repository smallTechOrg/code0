"""Service-side clone of a repository into ``base.bundle`` (R3-E). R3-B: stub."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from code0.config import Settings
    from code0.export.github import GitHubClient, RepoInfo
    from code0.storage.base import Storage


@dataclass(frozen=True)
class CloneResult:
    base_branch: str
    base_sha: str
    size_bytes: int


def clone_to_bundle(client: GitHubClient, repo: RepoInfo, build_id: str, storage: Storage,
                    settings: Settings) -> CloneResult:
    raise NotImplementedError("R3-E")

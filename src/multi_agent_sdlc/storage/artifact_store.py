from pathlib import Path
from typing import Protocol


class ArtifactStore(Protocol):
    def put(self, key: str, content: bytes) -> None: ...

    def get(self, key: str) -> bytes: ...


class LocalArtifactStore:
    """Content-addressed local store with path confinement and write-once objects."""

    def __init__(self, root: Path):
        self.root = root.resolve()

    def _path(self, key: str) -> Path:
        path = (self.root / key).resolve()
        if self.root not in path.parents:
            raise ValueError("Artifact key escapes the configured storage root")
        return path

    def put(self, key: str, content: bytes) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with path.open("xb") as stream:
                stream.write(content)
        except FileExistsError:
            if path.read_bytes() != content:
                raise ValueError("Artifact content is immutable once written") from None

    def get(self, key: str) -> bytes:
        return self._path(key).read_bytes()

"""Path containment for disposable fixture runs."""
from pathlib import Path


class Workspace:
    def __init__(self, home: Path, environment: str = "dev", *, project_root=None):
        if environment not in {"dev", "prod"}:
            raise ValueError("Environment must be dev or prod.")
        self.home = Path(home).resolve()
        self.project_root = Path(project_root).resolve() if project_root is not None else self.home
        self.environment = environment
        self.root = self.home / environment
        # Refuse links/junctions which could join environments or point into V1.
        if self.root.resolve() != self.root:
            raise ValueError("Environment root must not be a symlink or junction.")

    def path(self, *parts: str) -> Path:
        path = self.root.joinpath(*parts)
        if not path.resolve().is_relative_to(self.root):
            raise ValueError("Runtime path escapes its environment.")
        # Even an internal junction is forbidden for mutable runtime paths.
        current = path
        while current != self.root:
            if current.exists() and current.resolve() != current:
                raise ValueError("Runtime paths must not contain symlinks or junctions.")
            current = current.parent
        return path

    def initialize(self):
        self.root.mkdir(parents=True, exist_ok=True)
        for directory in ("profiles", "evidence", "applications"):
            self.path(directory).mkdir(exist_ok=True)

    @property
    def database(self):
        return self.path("fixture.sqlite3")

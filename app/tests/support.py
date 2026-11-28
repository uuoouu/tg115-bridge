"""Test helpers: temporary directories that also work under the DSH sandbox.

``tempfile.mkdtemp`` creates directories the Windows sandbox refuses to write
into; a plain ``mkdir`` under the workspace does not have that problem. In a
normal container/Linux environment this is equivalent to a temp directory.
"""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path


class TempDir:
    def __init__(self, root: str | Path = ".testwork") -> None:
        base = Path(root)
        base.mkdir(parents=True, exist_ok=True)
        self.name = str(base / uuid.uuid4().hex)
        Path(self.name).mkdir()

    @property
    def path(self) -> Path:
        return Path(self.name)

    def cleanup(self) -> None:
        shutil.rmtree(self.name, ignore_errors=True)

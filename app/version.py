"""Build information baked into the image by the CI workflow.

The workflow passes ``APP_VERSION`` (the commit SHA) and ``APP_BUILD`` (the
GitHub Actions run number) as Docker build arguments; they are exposed as
environment variables and shown in the admin header.
"""

from __future__ import annotations

import os


def build_info() -> dict[str, str]:
    commit = (os.environ.get("APP_VERSION") or "").strip()
    build = (os.environ.get("APP_BUILD") or "").strip()
    return {
        "commit": commit or "dev",
        "short": (commit or "dev")[:7],
        "build": build,
    }

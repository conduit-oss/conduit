from __future__ import annotations

import os
from typing import Literal

ENV_APPLY_MODE = "CONDUIT_APPLY_MODE"


def apply_mode() -> Literal["legacy", "loop"]:
    raw = (os.environ.get(ENV_APPLY_MODE) or "").strip().lower()
    if raw == "loop":
        return "loop"
    return "legacy"

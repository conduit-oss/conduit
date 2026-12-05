from __future__ import annotations

import os
from typing import Literal

ENV_APPLY_MODE = "CONDUIT_APPLY_MODE"
ApplyMode = Literal["legacy", "loop"]


def apply_mode() -> ApplyMode:
    raw = (os.environ.get(ENV_APPLY_MODE) or "").strip().lower()
    if raw == "legacy":
        return "legacy"
    if raw == "loop":
        return "loop"
    return "loop"

"""Print the sole Alembic head from the backend checkout or runtime image (no DB)."""

import re

from alembic.config import Config
from alembic.script import ScriptDirectory


def release_revision() -> str:
    heads = ScriptDirectory.from_config(Config("alembic.ini")).get_heads()
    if len(heads) != 1 or not re.fullmatch(r"[0-9A-Za-z._-]{4,128}", heads[0]):
        raise SystemExit(f"expected exactly one valid Alembic head, got {heads!r}")
    return heads[0]


if __name__ == "__main__":
    print(release_revision())

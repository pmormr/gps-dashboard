"""The api.data.gov key — one key shared by many federal APIs.

The FBI crime pull, the GSA per-diem rates and the College Scorecard all take
the same key. It never lives in the repo: a tool passes it explicitly, the
environment carries it, or the Pi's hand-maintained secret file does
(``/etc/default/gps-datagov``, readable by the service user — the
``gps-attractions`` shape).
"""

from __future__ import annotations

import os
from pathlib import Path

DEFAULT_ENV_FILE = Path('/etc/default/gps-datagov')
KEY_NAME = 'DATA_GOV_API_KEY'


def find_api_key(cli_key: str | None = None, env_file: Path = DEFAULT_ENV_FILE) -> str | None:
    """Look for the api.data.gov key: explicit → ``$DATA_GOV_API_KEY`` → the env file.

    Args:
        cli_key: A key given on the command line, if any.
        env_file: The secret file to fall back to (a ``DATA_GOV_API_KEY=...`` line).

    Returns:
        The key, or None when it is nowhere.
    """
    if cli_key:
        return cli_key
    env_key = os.environ.get(KEY_NAME)
    if env_key and env_key.strip():
        return env_key.strip()
    try:
        lines = env_file.read_text().splitlines()
    except OSError:
        return None
    for line in lines:
        name, _, value = line.strip().partition('=')
        if name == KEY_NAME and value:
            return value.strip('\'"')
    return None


def resolve_api_key(cli_key: str | None = None, env_file: Path = DEFAULT_ENV_FILE) -> str:
    """Resolve the api.data.gov key or stop with how to supply one.

    Args:
        cli_key: A key given on the command line, if any.
        env_file: The secret file to fall back to.

    Returns:
        The key.

    Raises:
        SystemExit: When no key can be found anywhere.
    """
    key = find_api_key(cli_key, env_file)
    if key is None:
        raise SystemExit(
            f'No api.data.gov key: pass --api-key, set {KEY_NAME}, '
            f'or add {KEY_NAME}=... to {env_file}'
        )
    return key

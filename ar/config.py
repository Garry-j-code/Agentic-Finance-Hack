"""Settings from the environment, with a local .env file (never committed) loaded first."""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv(ROOT / ".env")


def set_in_dotenv(name: str, value: str) -> None:
    """Write NAME=value into .env (creating it from .env.example if needed) and into this process."""
    import re

    path = ROOT / ".env"
    if not path.exists():
        example = ROOT / ".env.example"
        path.write_text(example.read_text(encoding="utf-8") if example.exists() else "", encoding="utf-8")
    text = path.read_text(encoding="utf-8")
    line = f"{name}={value}"
    if re.search(rf"^{re.escape(name)}=", text, flags=re.M):
        text = re.sub(rf"^{re.escape(name)}=.*$", lambda m: line, text, flags=re.M)
    else:
        text = text.rstrip("\n") + "\n" + line + "\n"
    path.write_text(text, encoding="utf-8")
    os.environ[name] = value


def get(name: str, default: str | None = None, required: bool = False) -> str:
    value = os.environ.get(name, default)
    if required and not value:
        raise SystemExit(f"{name} is not set. Add it to {ROOT / '.env'} (see .env.example).")
    return value or ""

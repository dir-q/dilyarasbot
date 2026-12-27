"""Для запуска на своём компьютере: читаем ключи из файла .env, если он есть. На Render ключи уже в Environment."""
import os
from pathlib import Path

_env = Path(__file__).parent.parent / ".env"
if _env.exists():
    for _line in _env.read_text("utf-8").splitlines():
        _name, _equals, _value = _line.partition("=")
        if _equals and _value.strip() and not _line.startswith("#"):
            os.environ.setdefault(_name.strip(), _value.strip())

"""Tests for the cowork workflow engine."""

from importlib.util import find_spec
from pathlib import Path

__all__ = ()


def pilot_scripts():
    scripts = Path(__file__).resolve().parents[1] / ".agents" / "skills" / "code-first-ops" / "scripts"
    if not (scripts / "delivery_eval.py").exists():
        spec = find_spec("delivery_eval")
        if spec and spec.origin:
            return Path(spec.origin).resolve().parent
    return scripts

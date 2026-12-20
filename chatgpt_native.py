"""Optional Rust reqwest/rustls transport loader.

The release build places ``codex_tls.pyd`` next to the gateway. Development
builds can use ``scripts/build_codex_tls.ps1`` first. The Python path remains
importable before the native artifact exists so tests can exercise protocol
translation independently.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path


def load_native():
    try:
        import codex_tls
        return codex_tls
    except ImportError:
        pass
    path = Path(__file__).resolve().with_name("codex_tls.pyd")
    if not path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location("codex_tls", path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except (ImportError, OSError):
        return None

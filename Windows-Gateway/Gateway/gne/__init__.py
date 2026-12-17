from __future__ import annotations

import importlib
import importlib.abc
import importlib.util
import sys

_pkg = sys.modules[__name__]
sys.modules.setdefault("gne", _pkg)
sys.modules.setdefault("Gateway.gne", _pkg)


class _CanonicalGneLoader(importlib.abc.Loader):
    def __init__(self, target_name: str) -> None:
        self._target_name = target_name

    def create_module(self, spec):  # type: ignore[override]
        mod = sys.modules.get(self._target_name)
        if mod is None:
            mod = importlib.import_module(self._target_name)
        sys.modules[spec.name] = mod
        return mod

    def exec_module(self, module) -> None:  # type: ignore[override]
        pass


class _CanonicalGneFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname: str, path=None, target=None):  # type: ignore[override]
        if fullname.startswith("Gateway.gne."):
            sub = fullname[len("Gateway.gne."):]
            target_name = f"gne.{sub}"
            if importlib.util.find_spec(target_name) is None:
                return None
            return importlib.util.spec_from_loader(fullname, _CanonicalGneLoader(target_name))
        return None


if not any(isinstance(f, _CanonicalGneFinder) for f in sys.meta_path):
    sys.meta_path.insert(0, _CanonicalGneFinder())

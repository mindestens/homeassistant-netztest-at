"""Make custom_components/netztest_at importable without Home Assistant.

Only the modules without Home Assistant imports (client.py, const.py) are tested here. The package's __init__.py
imports Home Assistant, so the package is registered as a plain namespace without running it.
"""

from __future__ import annotations

from pathlib import Path
import sys
import types

PACKAGE_DIR = Path(__file__).resolve().parent.parent / "custom_components" / "netztest_at"

package = types.ModuleType("netztest_at")
package.__path__ = [str(PACKAGE_DIR)]
sys.modules.setdefault("netztest_at", package)

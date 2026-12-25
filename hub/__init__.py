"""Self-hosted smart-home hub: one place to control, name, group and schedule devices."""
import sys

# orjson has critical holes with no fixed release (Trail of Bits, 10 Dec 2026). The hub doesn't need it, but some
# libraries use it whenever it happens to be installed. Blocked here, before any of them load, they fall back to
# Python's own json.
sys.modules["orjson"] = None  # type: ignore[assignment]

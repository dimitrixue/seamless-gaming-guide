"""Files shared by the source checkout and the portable Windows folder."""
from pathlib import Path
import sys

ROOT = (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parents[1])
RUNTIME = ROOT / "data" / "runtime"

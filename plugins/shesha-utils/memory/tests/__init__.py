"""Test package. Puts the engine on sys.path so `import shmem` works without installing anything."""
import sys
from pathlib import Path

ENGINE = Path(__file__).resolve().parents[1] / "engine"
if str(ENGINE) not in sys.path:
    sys.path.insert(0, str(ENGINE))

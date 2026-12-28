"""Makes the scripts importable. Every table in these tests is SYNTHETIC: made-up stops, trips and delays."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

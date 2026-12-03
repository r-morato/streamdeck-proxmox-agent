import sys
from pathlib import Path

# agent.py lives in agent/ and is run as a script, so make it importable.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent"))

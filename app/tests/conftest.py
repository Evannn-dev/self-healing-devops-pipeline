import sys
from pathlib import Path

# Make ``import main`` work when pytest is invoked from the repository root.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

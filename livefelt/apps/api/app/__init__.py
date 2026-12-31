"""LiveFelt Blackjack API package."""

# Support uvicorn app.main:app from apps/api, alongside the monorepo vision package.
import sys
from pathlib import Path

root = Path(__file__).resolve().parent.parent.parent.parent
if (root / "services/vision").is_dir() and str(root) not in sys.path:
    sys.path.append(str(root))

import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT.parent / ".env")  # repo root
load_dotenv(ROOT / ".env")  # live tests use the real SARVAM_API_KEY if it is set
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

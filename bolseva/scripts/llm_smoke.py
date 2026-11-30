"""Live check of the LLM layer against the real Gemini API.

    cd backend
    uv run python ../scripts/llm_smoke.py          # 2 calls (English + Tamil JSON); 0 on re-runs (cached)
    uv run python ../scripts/llm_smoke.py --list   # list models your key can use (no generate quota)
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from pydantic import BaseModel  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.llm import get_llm  # noqa: E402

SYSTEM = (
    "You are BolSeva, a patient helper for people in India. Reply in the user's language, "
    "in short simple sentences under 15 words."
)


class Objective(BaseModel):
    goal: str
    language: str
    entities: dict[str, str]
    missing_info: list[str]
    confidence: float


def list_models() -> None:
    from google import genai

    client = genai.Client(api_key=get_settings().gemini_key())
    for m in client.models.list():
        if "generateContent" in (m.supported_actions or []):
            print(m.name)


async def main() -> None:
    llm = get_llm()

    t = time.perf_counter()
    r = await llm.generate("My electricity bill is too high. What can I do?", system=SYSTEM)
    print(f"[EN] {r.model} cached={r.cached} {int((time.perf_counter() - t) * 1000)} ms\n{r.text}\n")

    t = time.perf_counter()
    obj = await llm.generate_json(
        "என் கரண்ட் பில் ரொம்ப அதிகமா வந்திருக்கு, complaint பண்ணணும்",
        Objective,
        system="Extract the user's objective. language is an ISO code (en, ta).",
        temperature=0,
    )
    print(f"[TA -> JSON] {int((time.perf_counter() - t) * 1000)} ms\n{obj.model_dump_json(indent=2)}\n")

    print("Budget:", llm.usage_report())


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")  # Windows console can't print Tamil otherwise
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if "--list" in sys.argv:
        list_models()
    else:
        asyncio.run(main())

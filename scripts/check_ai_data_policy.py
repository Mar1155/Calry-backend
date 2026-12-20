"""Check that every model still answers with AI_DATA_COLLECTION=deny.

Sends one harmless prompt per model, and an optional short WAV to the
transcription model. No user data. Run with the production OpenRouter key:

    OPENROUTER_API_KEY=... python scripts/check_ai_data_policy.py [sample.wav]
"""

import base64
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.ai.providers.openrouter import OPENROUTER_TRANSCRIPTIONS_URL, OPENROUTER_URL  # noqa: E402
from app.core.config import settings  # noqa: E402

DENY = {"data_collection": "deny"}


def main() -> int:
    headers = {"Authorization": f"Bearer {settings.OPENROUTER_API_KEY}"}
    checks = [
        (model, OPENROUTER_URL, {"messages": [{"role": "user", "content": "Reply OK"}], "max_tokens": 20})
        for model in sorted(
            {
                settings.OPENROUTER_TEXT_MODEL,
                settings.OPENROUTER_IMAGE_MODEL,
                settings.OPENROUTER_DETECTION_MODEL,
                settings.PROACTIVE_INSIGHT_MODEL,
            }
        )
    ]
    if len(sys.argv) > 1:
        audio = base64.b64encode(Path(sys.argv[1]).read_bytes()).decode()
        checks.append(
            (
                settings.OPENROUTER_TRANSCRIPTION_MODEL,
                OPENROUTER_TRANSCRIPTIONS_URL,
                {"input_audio": {"data": audio, "format": "wav"}},
            )
        )
    else:
        print(f"SKIP {settings.OPENROUTER_TRANSCRIPTION_MODEL}: pass a WAV file to test voice")
    failed = False
    for model, url, body in checks:
        response = httpx.post(url, headers=headers, json={"model": model, "provider": DENY, **body}, timeout=60)
        failed |= response.status_code != 200
        print(f"{'OK  ' if response.status_code == 200 else 'FAIL'} {model} {response.status_code}")
        if response.status_code != 200:
            print("     ", response.text[:300])
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())

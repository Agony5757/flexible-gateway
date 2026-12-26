#!/usr/bin/env python3
"""Directly test multimodal (image) support for each upstream provider, bypassing Flexgate."""

import asyncio
import base64
import sys
from pathlib import Path

import httpx

from flexgate.config import ProviderConfig, get_default_config_path, is_placeholder_key, load_config

IMAGE_PATH = Path(__file__).parent / "test.png"

# Provider names and models only. Credentials stay in the local config.
PROVIDERS = [
    ("xiaomi", "mimo-v2.5-pro"),
    ("minimax", "MiniMax-M3"),
    ("zai", "glm-5.1"),
]


def _load_providers() -> list[tuple[ProviderConfig, str]]:
    config_path = get_default_config_path()
    config = load_config(config_path)
    providers = []
    for name, model in PROVIDERS:
        entry = config.providers.get(name)
        if entry is None:
            print(f"Skipping {name}: not found in {config_path}")
            continue
        if entry.wire != "anthropic" or is_placeholder_key(entry.api_key):
            print(f"Skipping {name}: requires a configured Messages API key")
            continue
        providers.append((entry, model))
    if not providers:
        print(f"No testable providers found in {config_path}")
        sys.exit(1)
    return providers


async def probe_provider(
    client: httpx.AsyncClient, provider: ProviderConfig, model: str, image_b64: str,
) -> None:
    url = f"{provider.base_url}/v1/messages"
    headers = {
        "x-api-key": provider.api_key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    body = {
        "model": model,
        "max_tokens": 256,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": image_b64,
                        },
                    },
                    {
                        "type": "text",
                        "text": "Describe this image in one sentence.",
                    },
                ],
            }
        ],
    }

    print(f"\n{'='*60}")
    print(f"Testing: {provider.name} ({model})")

    try:
        resp = await client.post(url, headers=headers, json=body, timeout=120)
        status = resp.status_code
        if status == 200:
            data = resp.json()
            content = data.get("content", [])
            print(f"  OK (200) — {len(content)} content blocks")
        else:
            print(f"  FAIL ({status})")
    except httpx.TimeoutException:
        print("  TIMEOUT after 120s")
    except Exception as e:
        print(f"  ERROR: {type(e).__name__}")


async def main():
    if not IMAGE_PATH.exists():
        print(f"Image not found: {IMAGE_PATH}")
        sys.exit(1)

    image_b64 = base64.b64encode(IMAGE_PATH.read_bytes()).decode()
    print(f"Image: {IMAGE_PATH} ({IMAGE_PATH.stat().st_size} bytes, base64 len={len(image_b64)})")

    async with httpx.AsyncClient(trust_env=False) as client:
        tasks = [probe_provider(client, p, model, image_b64) for p, model in _load_providers()]
        await asyncio.gather(*tasks)

    print(f"\n{'='*60}")
    print("Done.")


if __name__ == "__main__":
    asyncio.run(main())

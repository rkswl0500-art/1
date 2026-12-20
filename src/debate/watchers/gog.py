"""Read-only gog JSON transport."""

import asyncio
import json
import subprocess


async def read(field, *args):
    result = await asyncio.to_thread(
        subprocess.run,
        ["gog", "--readonly", "--json", "--no-input", *args, "--all"],
        capture_output=True,
        encoding="utf8",
        check=True,
        timeout=90,
    )
    payload = json.loads(result.stdout)
    if isinstance(payload, dict):
        if payload.get("ok") is False:
            raise ValueError("gog read failed")
        payload = payload.get("data", payload)
    if isinstance(payload, dict):
        if payload.get("nextPageToken"):
            raise ValueError("incomplete gog response")
        payload = payload[field]
    if payload is None:
        return []
    if not isinstance(payload, list):
        raise ValueError("unexpected gog response")
    return payload

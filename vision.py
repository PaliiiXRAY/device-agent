"""Vision: screenshot understanding + action verification via a multimodal LLM.
Degrades gracefully: if no vision model is reachable, callers just skip checks."""

import base64
import json
import os

import agent_brain
import config


def _vision_model() -> str:
    explicit = os.getenv("VISION_MODEL", "").strip()
    if explicit:
        return explicit
    if "11434" in os.getenv("OPENAI_BASE_URL", ""):
        return config.LLM_MODEL
    return "gpt-4o"


def _image_data_url(path: str) -> str:
    with open(path, "rb") as f:
        return f"data:image/png;base64,{base64.b64encode(f.read()).decode()}"


def describe_screenshot(path: str, question: str) -> str | None:
    """Ask a vision-capable model about a screenshot. Returns None on failure."""
    try:
        client = agent_brain.get_client()
        model = _vision_model()
        resp = client.chat.completions.create(
            model=model,
            messages=[{
                "role": "user",
                "content": [
                    {"type": "text", "text": question},
                    {"type": "image_url", "image_url": {"url": _image_data_url(path)}},
                ],
            }],
            max_tokens=500,
        )
        return resp.choices[0].message.content
    except Exception:
        return None


def verify_action(before_path: str, after_path: str, expected: str) -> dict | None:
    """Compare before/after screenshots to decide whether `expected` happened.
    Returns {'success': bool, 'reason': str} or None if vision unavailable."""
    try:
        client = agent_brain.get_client()
        model = _vision_model()
        resp = client.chat.completions.create(
            model=model,
            messages=[{
                "role": "user",
                "content": [
                    {"type": "text",
                     "text": f"Two screenshots of the same device, taken before and "
                             f"after an automated action. Expected result: \"{expected}\". "
                             f"Did the action succeed? Answer ONLY with JSON: "
                             f'{{"success": true/false, "reason": "<short>"}}'},
                    {"type": "image_url", "image_url": {"url": _image_data_url(before_path)}},
                    {"type": "image_url", "image_url": {"url": _image_data_url(after_path)}},
                ],
            }],
            max_tokens=150,
        )
        text = resp.choices[0].message.content or ""
        start, end = text.find("{"), text.rfind("}") + 1
        if start >= 0 < end:
            return json.loads(text[start:end])
    except Exception:
        pass
    return None


def find_element(path: str, target: str) -> dict | None:
    """Locate a UI element on screen. Returns {'found': bool, 'x': int, 'y': int,
    'reason': str} with pixel coordinates for click_screen/mobile_tap, or None."""
    try:
        client = agent_brain.get_client()
        model = _vision_model()
        resp = client.chat.completions.create(
            model=model,
            messages=[{
                "role": "user",
                "content": [
                    {"type": "text",
                     "text": f"Screenshot of a device screen (origin = top-left). "
                             f"Find: \"{target}\". Reply ONLY JSON: "
                             f'{{"found": true/false, "x": <center pixel x>, '
                             f'"y": <center pixel y>, "reason": "<short>"}}'},
                    {"type": "image_url", "image_url": {"url": _image_data_url(path)}},
                ],
            }],
            max_tokens=120,
        )
        text = resp.choices[0].message.content or ""
        start, end = text.find("{"), text.rfind("}") + 1
        if start >= 0 < end:
            return json.loads(text[start:end])
    except Exception:
        pass
    return None

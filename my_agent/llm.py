"""Gemini adapter. Never include SDK exceptions or credentials in the trace."""

import os

from google import genai


def ask_gemini_structured(prompt: str, schema: dict):
    key = os.getenv("GEMINI_API_KEY")
    if not key:
        raise ValueError("Missing GEMINI_API_KEY")
    try:
        with genai.Client(api_key=key) as client:
            response = client.interactions.create(
                model=os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite"),
                input=prompt,
                timeout=30,
                response_format={"type": "text", "mime_type": "application/json", "schema": schema},
            )
            usage = getattr(response, "usage", None)
            if hasattr(usage, "model_dump"):
                usage = usage.model_dump(mode="json", exclude_none=True)
            return response.output_text, usage
    except Exception as exc:  # noqa: BLE001
        # Provider exceptions can contain request headers. Expose only the failure class.
        raise ValueError(f"Gemini request failed ({type(exc).__name__})") from None

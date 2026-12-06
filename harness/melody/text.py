import re

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")


def plain_text(value: str, limit: int = 0) -> str:
    text = _WS.sub(" ", _TAG.sub(" ", value or "")).strip()
    if limit and len(text) > limit:
        return text[:limit].rstrip() + "…"
    return text

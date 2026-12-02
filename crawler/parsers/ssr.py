"""Extractor for JSON payloads embedded in Facebook SSR <script type="application/json"> tags."""

from __future__ import annotations

import json
import logging
from html.parser import HTMLParser
from typing import Any

logger = logging.getLogger(__name__)


class _JsonScriptCollector(HTMLParser):
    """Collect raw text contents of <script type="application/json"> elements."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._in_json_script = False
        self._buffer: list[str] = []
        self.raw_scripts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "script":
            return
        attr_map = {k.lower(): (v or "").lower() for k, v in attrs}
        script_type = attr_map.get("type", "")
        if script_type == "application/json":
            self._in_json_script = True
            self._buffer = []

    def handle_data(self, data: str) -> None:
        if self._in_json_script:
            self._buffer.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._in_json_script:
            content = "".join(self._buffer).strip()
            if content:
                self.raw_scripts.append(content)
            self._in_json_script = False
            self._buffer = []


def parse_ssr_blobs(html: str) -> list[dict[str, Any]]:
    """Extract dict JSON payloads from <script type="application/json"> tags in HTML."""
    if not html:
        return []

    collector = _JsonScriptCollector()
    collector.feed(html)
    collector.close()

    blobs: list[dict[str, Any]] = []
    for idx, raw in enumerate(collector.raw_scripts):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            logger.debug("Skipping non-JSON script blob #%d: %s", idx, exc)
            continue

        if isinstance(parsed, dict):
            blobs.append(parsed)
        elif isinstance(parsed, list):
            for item in parsed:
                if isinstance(item, dict):
                    blobs.append(item)

    return blobs


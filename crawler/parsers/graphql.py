"""Parser for intercepted Facebook /api/graphql/ and SSR response payloads."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from crawler.models import (
    AboutSection,
    MediaAsset,
    OwnerRef,
    PageInfo,
    Photo,
    Post,
    Profile,
    SharedPost,
    Video,
)
from crawler.parsers.diagnostics import (
    DEFAULT_DIAGNOSTICS_DIR,
    write_zero_item_diagnostic,
)
from crawler.parsers.ssr import parse_ssr_blobs

logger = logging.getLogger(__name__)

_XSSI_PREFIX = "for (;;);"
_COMPACT_COUNT_RE = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*([KMB])?\b", re.IGNORECASE)
_MULTIPLIERS = {"K": 1_000, "M": 1_000_000, "B": 1_000_000_000}
_QUALITY_RANK = {"HD": 3, "SD": 1}

PayloadInput = Sequence[dict[str, Any]] | str


def parse_response(text: str) -> list[dict[str, Any]]:
    """Parse single-JSON or newline-delimited multi-JSON GraphQL response text."""
    if not text or not text.strip():
        return []

    cleaned = _strip_xssi(text)
    if not cleaned:
        return []

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        parsed = None

    if parsed is not None:
        if isinstance(parsed, dict):
            return [parsed]
        if isinstance(parsed, list):
            return [item for item in parsed if isinstance(item, dict)]
        logger.warning("Unexpected top-level JSON type %s in GraphQL response", type(parsed).__name__)
        return []

    objects: list[dict[str, Any]] = []
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        candidate = _strip_xssi(raw_line)
        if not candidate:
            continue
        try:
            obj = json.loads(candidate)
        except json.JSONDecodeError as exc:
            logger.warning("Skipping malformed JSON line %d: %s", line_no, exc)
            continue
        if isinstance(obj, dict):
            objects.append(obj)
        else:
            logger.warning("Skipping non-object JSON on line %d", line_no)
    return objects


def _strip_xssi(text: str) -> str:
    """Remove Facebook's anti-XSSI prefix if present."""
    stripped = text.lstrip()
    if stripped.startswith(_XSSI_PREFIX):
        return stripped[len(_XSSI_PREFIX) :].lstrip()
    return stripped


def _looks_like_html(text: str) -> bool:
    head = text.lstrip()[:2048].lower()
    return head.startswith("<!doctype") or head.startswith("<html") or "<script" in head


def _ensure_objects(payload: PayloadInput) -> list[dict[str, Any]]:
    """Normalize HTML, raw GraphQL string, or pre-parsed list into a list of dicts."""
    if isinstance(payload, str):
        if _looks_like_html(payload):
            return parse_ssr_blobs(payload)
        return parse_response(payload)
    return [obj for obj in payload if isinstance(obj, dict)]


def iter_dicts(root: Any, *, exclude_keys: frozenset[str] = frozenset()) -> Iterator[dict[str, Any]]:
    """Iteratively yield every dict inside an arbitrary nested JSON structure."""
    stack: list[Any] = [root]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            yield current
            for key, value in reversed(list(current.items())):
                if key in exclude_keys:
                    continue
                if isinstance(value, (dict, list)):
                    stack.append(value)
        elif isinstance(current, list):
            for item in reversed(current):
                if isinstance(item, (dict, list)):
                    stack.append(item)


def find_nodes(
    root: Any,
    *,
    typename: str | None = None,
    required_keys: Iterable[str] = (),
    predicate: Callable[[dict[str, Any]], bool] | None = None,
    exclude_keys: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Find all dicts in root matching __typename, required_keys, and/or predicate."""
    req = tuple(required_keys)
    matches: list[dict[str, Any]] = []
    for node in iter_dicts(root, exclude_keys=exclude_keys):
        if typename is not None and node.get("__typename") != typename:
            continue
        if req and not all(key in node for key in req):
            continue
        if predicate is not None and not predicate(node):
            continue
        matches.append(node)
    return matches


def to_utc_datetime(raw_ts: Any) -> datetime | None:
    """Convert a Unix epoch timestamp (seconds or ms) to timezone-aware UTC datetime."""
    if raw_ts is None or isinstance(raw_ts, bool):
        return None
    try:
        value = float(raw_ts)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    if value > 1e12:
        value /= 1000.0
    try:
        return datetime.fromtimestamp(value, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def parse_compact_count(raw_value: Any) -> int | None:
    """Parse an int or compact Facebook count string (e.g. '1.7K friends', '236K') into int."""
    if raw_value is None or isinstance(raw_value, bool):
        return None
    if isinstance(raw_value, (int, float)):
        return int(raw_value)
    if not isinstance(raw_value, str):
        return None
    match = _COMPACT_COUNT_RE.search(raw_value)
    if not match:
        return None
    number_str = match.group(1).replace(",", "")
    suffix = (match.group(2) or "").upper()
    try:
        base = float(number_str)
    except ValueError:
        return None
    return int(round(base * _MULTIPLIERS.get(suffix, 1)))


def _iter_dicts_with_key(root: Any) -> Iterator[tuple[str | None, dict[str, Any]]]:
    """Yield (enclosing_key, dict_node) iteratively across nested dicts and lists."""
    for key_name, _, current in _iter_dicts_with_path(root):
        yield key_name, current


def _iter_dicts_with_path(root: Any) -> Iterator[tuple[str | None, tuple[str, ...], dict[str, Any]]]:
    """Yield (enclosing_key, path_parts, dict_node) iteratively across nested dicts and lists."""
    stack: list[tuple[str | None, tuple[str, ...], Any]] = [(None, (), root)]
    while stack:
        key_name, path_parts, current = stack.pop()
        if isinstance(current, dict):
            yield key_name, path_parts, current
            for k, value in reversed(list(current.items())):
                if isinstance(value, (dict, list)):
                    stack.append((k, (*path_parts, str(k)), value))
        elif isinstance(current, list):
            for idx, item in reversed(list(enumerate(current))):
                if isinstance(item, (dict, list)):
                    stack.append((key_name, (*path_parts, str(idx)), item))


def _infer_connection_key(path_parts: Sequence[str], prefer_keys: Sequence[str]) -> str | None:
    """Choose the canonical connection key from a JSON path."""
    for key in prefer_keys:
        if key in path_parts:
            return key
    known = (
        "timeline_list_feed_units",
        "aggregated_fb_shorts",
        "video_feed_unit_feed",
        "all_videos",
        "videos",
        "pageItems",
        "profile_tile_sections",
    )
    for key in known:
        if key in path_parts:
            return key
    for token in reversed(path_parts):
        if token not in ("data", "node", "edges", "page_info") and not token.isdigit():
            return token
    return None


def extract_all_page_infos(
    objs: Sequence[dict[str, Any]],
    *,
    prefer_keys: tuple[str, ...] = (),
    friendly_name: str | None = None,
) -> list[PageInfo]:
    """Extract all tagged PageInfo candidates ordered from highest to lowest relevance."""
    candidates: list[tuple[int, PageInfo]] = []

    for obj in objs:
        raw_path = obj.get("path")
        obj_path_parts = tuple(str(part) for part in raw_path) if isinstance(raw_path, list) else ()
        path_tokens = set(obj_path_parts)
        label = str(obj.get("label") or "")

        data = obj.get("data")
        if isinstance(data, dict) and isinstance(data.get("page_info"), dict):
            pi = data["page_info"]
            score = 30
            if prefer_keys and any(k in path_tokens or k in label for k in prefer_keys):
                score += 50
            if "timeline_nav_app_sections" in path_tokens and not any(
                k in path_tokens for k in ("pageItems", "aggregated_fb_shorts")
            ):
                score -= 25
            if "stars_send_payments" in path_tokens:
                score -= 35
            full_path = (*obj_path_parts, "page_info") if obj_path_parts else ("data", "page_info")
            candidates.append(
                (
                    score,
                    PageInfo(
                        end_cursor=_as_str(pi.get("end_cursor")),
                        has_next_page=bool(pi.get("has_next_page", False)),
                        friendly_name=friendly_name,
                        json_path=".".join(full_path),
                        connection_key=_infer_connection_key(obj_path_parts, prefer_keys),
                    ),
                )
            )

        for parent_key, sub_path, parent in _iter_dicts_with_path(obj):
            pi = parent.get("page_info")
            if not isinstance(pi, dict):
                continue
            if not ("has_next_page" in pi or "end_cursor" in pi):
                continue
            score = 10
            if prefer_keys and parent_key in prefer_keys:
                score += 60
            if parent_key in (
                "aggregated_fb_shorts",
                "timeline_list_feed_units",
                "pageItems",
                "profile_tile_sections",
                "video_feed_unit_feed",
            ):
                score += 30
            if parent_key == "timeline_nav_app_sections":
                score -= 25
            if parent_key == "stars_send_payments":
                score -= 35
            if parent_key == "items" and "end_cursor" not in pi:
                score -= 20
            if pi.get("end_cursor"):
                score += 5

            combined_parts = (*obj_path_parts, *sub_path) if obj_path_parts else sub_path
            full_parts = (*combined_parts, "page_info")
            conn_key = parent_key or _infer_connection_key(combined_parts, prefer_keys)
            candidates.append(
                (
                    score,
                    PageInfo(
                        end_cursor=_as_str(pi.get("end_cursor")),
                        has_next_page=bool(pi.get("has_next_page", False)),
                        friendly_name=friendly_name,
                        json_path=".".join(full_parts),
                        connection_key=conn_key,
                    ),
                )
            )

    if not candidates:
        return []

    candidates.sort(key=lambda item: item[0], reverse=True)
    deduped: list[PageInfo] = []
    seen_sigs: set[tuple[str | None, str | None, str | None, bool]] = set()
    for _, model in candidates:
        sig = (model.connection_key, model.json_path, model.end_cursor, model.has_next_page)
        if sig not in seen_sigs:
            seen_sigs.add(sig)
            deduped.append(model)
    return deduped


def extract_page_info(
    objs: Sequence[dict[str, Any]],
    *,
    prefer_keys: tuple[str, ...] = (),
    friendly_name: str | None = None,
) -> PageInfo:
    """Extract the most relevant tagged PageInfo across primary and deferred GraphQL objects."""
    all_infos = extract_all_page_infos(objs, prefer_keys=prefer_keys, friendly_name=friendly_name)
    return all_infos[0] if all_infos else PageInfo()


def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _edge_index_from_path(path: Any, *, after_key: str | None = None) -> int | None:
    """Extract the edge index from a Relay deferred-chunk path after after_key (or innermost edge)."""
    if not isinstance(path, list):
        return None
    if after_key is not None and after_key in path:
        start = path.index(after_key) + 1
        for idx in range(start, len(path) - 1):
            if path[idx] == "edges" and isinstance(path[idx + 1], int):
                return path[idx + 1]
    for idx in range(len(path) - 2, -1, -1):
        if path[idx] == "edges" and isinstance(path[idx + 1], int):
            return path[idx + 1]
    return None


def _group_deferred_by_edge(
    objs: Sequence[dict[str, Any]],
    *,
    path_contains: str | None = None,
) -> dict[int, list[dict[str, Any]]]:
    """Group deferred JSON objects by their parent edge index after path_contains."""
    grouped: dict[int, list[dict[str, Any]]] = {}
    for obj in objs[1:]:
        path = obj.get("path")
        if path_contains is not None:
            if not isinstance(path, list) or path_contains not in path:
                continue
        edge_idx = _edge_index_from_path(path, after_key=path_contains)
        if edge_idx is not None:
            grouped.setdefault(edge_idx, []).append(obj)
    return grouped


def _group_deferred_by_id(objs: Sequence[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Index deferred chunks by matching video.id, post_id, story id, or feedback.id."""
    by_id: dict[str, list[dict[str, Any]]] = {}
    for obj in objs[1:]:
        data = obj.get("data")
        if not isinstance(data, dict):
            continue
        keys: list[str] = []
        video = data.get("video")
        if isinstance(video, dict) and video.get("id"):
            keys.append(str(video["id"]))
        if data.get("post_id"):
            keys.append(str(data["post_id"]))
        if data.get("id"):
            keys.append(str(data["id"]))
        fb = data.get("feedback")
        if isinstance(fb, dict) and fb.get("id"):
            keys.append(str(fb["id"]))
        for k in keys:
            by_id.setdefault(k, []).append(obj)
    return by_id


def _chunks_for_reel_node(
    reel_node: dict[str, Any],
    edge_chunks: list[dict[str, Any]],
    deferred_by_id: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Combine edge-correlated and ID-correlated deferred chunks without duplicates."""
    merged: list[dict[str, Any]] = []
    seen_obj_ids: set[int] = set()
    for ch in edge_chunks:
        if id(ch) not in seen_obj_ids:
            seen_obj_ids.add(id(ch))
            merged.append(ch)
    lookup_ids: list[str] = []
    vid = (reel_node.get("video") or {}).get("id") if isinstance(reel_node.get("video"), dict) else None
    for candidate in (vid, reel_node.get("post_id"), reel_node.get("id")):
        if candidate:
            lookup_ids.append(str(candidate))
    for vn in find_nodes([reel_node], typename="Video"):
        if vn.get("id"):
            lookup_ids.append(str(vn["id"]))
    fb = reel_node.get("feedback")
    if isinstance(fb, dict) and fb.get("id"):
        lookup_ids.append(str(fb["id"]))
    for key in lookup_ids:
        for ch in deferred_by_id.get(key, ()):
            if id(ch) not in seen_obj_ids:
                seen_obj_ids.add(id(ch))
                merged.append(ch)
    return merged


def _extract_uri(node: Any) -> str | None:
    if isinstance(node, dict):
        return _as_str(node.get("uri") or node.get("url"))
    return _as_str(node)


def _extract_text(node: Any) -> str | None:
    if isinstance(node, str):
        return _as_str(node)
    if isinstance(node, dict):
        return _as_str(node.get("text"))
    return None


def _vanity_from_url(url: str | None) -> str | None:
    """Extract profile vanity slug from a canonical Facebook profile URL."""
    if not url:
        return None
    parsed = urlparse(url)
    path = parsed.path.strip("/")
    if not path:
        return None
    first = path.split("/", 1)[0]
    if first.lower() in ("profile.php", "people", "pages", "reel", "watch", "photo", "photo.php"):
        return None
    if first.isdigit():
        return None
    return first


def _extract_intro_card_section(user: dict[str, Any]) -> AboutSection | None:
    """Extract profile_intro_card context_items into an AboutSection if present."""
    card = user.get("profile_intro_card")
    if not isinstance(card, dict):
        return None
    edges = (card.get("context_items") or {}).get("edges") or []
    if not isinstance(edges, list) or not edges:
        return None
    values: list[str] = []
    fields: list[dict[str, str | None]] = []
    for edge in edges:
        if not isinstance(edge, dict) or not isinstance(edge.get("node"), dict):
            continue
        node = edge["node"]
        val = _extract_text(node.get("title")) or _extract_text(node.get("short_title"))
        ftype = _as_str(node.get("profile_field_type"))
        link_url = _as_str(node.get("page_uri") or node.get("url"))
        if val:
            values.append(val)
        if val or link_url:
            fields.append(
                {
                    "id": _as_str(node.get("id")),
                    "field_type": ftype,
                    "value": val,
                    "link_url": link_url,
                    "detail": None,
                }
            )
    if not values and not fields:
        return None
    return AboutSection(
        id=_as_str(card.get("id")) or f"intro_{user.get('id', 'unknown')}",
        section_type="profile_intro_card",
        title="Intro",
        values=values,
        fields=fields,
    )


def _extract_header_bio_and_category(user: dict[str, Any]) -> tuple[str | None, str | None]:
    """Extract bio and category across personal, Page, and delegate_page header shapes."""
    bio = _as_str(user.get("bio")) or _extract_text(user.get("profile_status_text"))
    category = _as_str(user.get("category_name"))

    header_top = user.get("header_top_row")
    if isinstance(header_top, dict) and isinstance(header_top.get("profile_user"), dict):
        pu = header_top["profile_user"]
        ps = pu.get("profile_status")
        if not bio and isinstance(ps, dict):
            bio = _extract_text(ps.get("profile_status_text"))
        if not category:
            category = _as_str(pu.get("category_name"))

    dp = user.get("delegate_page")
    if isinstance(dp, dict):
        if not bio:
            bio = _extract_text(dp.get("best_description"))
        if not category:
            category = _as_str(dp.get("category_name"))

    return bio, category


def parse_header(
    payload: PayloadInput,
    *,
    diagnostics_dir: Path | None = DEFAULT_DIAGNOSTICS_DIR,
) -> tuple[list[Profile], PageInfo]:
    """Parse GraphQL or SSR profile header payloads into (list[Profile], PageInfo)."""
    objs = _ensure_objects(payload)
    page_info = extract_page_info(objs)
    profiles_by_id: dict[str, Profile] = {}

    fallback_profile_photo: str | None = None
    for pp_node in find_nodes(objs, required_keys=("profile_photo",)):
        pp = pp_node.get("profile_photo")
        if isinstance(pp, dict):
            uri = _extract_uri(pp.get("viewer_image")) or _extract_uri(pp.get("image"))
            if uri:
                fallback_profile_photo = uri
                break

    candidate_users: list[dict[str, Any]] = []
    for node in find_nodes(objs, required_keys=("profile_header_renderer",)):
        phr = node.get("profile_header_renderer")
        if isinstance(phr, dict) and isinstance(phr.get("user"), dict):
            candidate_users.append(phr["user"])
    for node in find_nodes(
        objs,
        predicate=lambda d: bool(
            d.get("id")
            and (
                "profilePicLarge" in d
                or "cover_photo" in d
                or "profile_social_context" in d
                or "delegate_page" in d
                or d.get("__isProfile") in ("User", "Page")
            )
        ),
    ):
        candidate_users.append(node)

    for user in candidate_users:
        raw_id = _as_str(user.get("id"))
        if not raw_id:
            logger.debug("Skipping header candidate without id")
            continue

        profile_pic = (
            _extract_uri(user.get("profilePicLarge"))
            or _extract_uri(user.get("profilePicMedium"))
            or _extract_uri(user.get("profilePic160"))
            or fallback_profile_photo
        )
        cover_url = None
        cover_obj = user.get("cover_photo")
        if isinstance(cover_obj, dict) and isinstance(cover_obj.get("photo"), dict):
            cover_url = _extract_uri(cover_obj["photo"].get("image"))

        follower_count = None
        follower_text = None
        friend_count = None
        friend_text = None

        social_ctx = user.get("profile_social_context")
        if isinstance(social_ctx, dict):
            for entry in social_ctx.get("content") or []:
                if not isinstance(entry, dict):
                    continue
                txt = _extract_text(entry.get("text"))
                if not txt:
                    continue
                lower = txt.lower()
                if "follower" in lower:
                    follower_text = follower_text or txt
                    follower_count = follower_count if follower_count is not None else parse_compact_count(txt)
                elif "friend" in lower:
                    friend_text = friend_text or txt
                    friend_count = friend_count if friend_count is not None else parse_compact_count(txt)

        profile_url = _as_str(user.get("url"))
        username = _as_str(user.get("username_for_profile")) or _vanity_from_url(profile_url)
        bio, category = _extract_header_bio_and_category(user)
        intro_section = _extract_intro_card_section(user)

        candidate = Profile(
            id=raw_id,
            name=_as_str(user.get("name")),
            username=username,
            url=profile_url,
            bio=bio,
            category=category,
            follower_count=follower_count,
            follower_count_text=follower_text,
            friend_count=friend_count,
            friend_count_text=friend_text,
            profile_photo_url=profile_pic,
            cover_photo_url=cover_url,
            about=[intro_section] if intro_section is not None else [],
        )

        existing = profiles_by_id.get(raw_id)
        if existing is None:
            profiles_by_id[raw_id] = candidate
        else:
            profiles_by_id[raw_id] = _merge_models(existing, candidate)

    if not profiles_by_id:
        write_zero_item_diagnostic("parse_header", objs, diagnostics_dir=diagnostics_dir)

    return list(profiles_by_id.values()), page_info


def parse_about(
    payload: PayloadInput,
    *,
    diagnostics_dir: Path | None = DEFAULT_DIAGNOSTICS_DIR,
) -> tuple[list[AboutSection], PageInfo]:
    """Parse About tab and ProfileTileSection payloads into (list[AboutSection], PageInfo)."""
    objs = _ensure_objects(payload)
    page_info = extract_page_info(
        objs,
        prefer_keys=("profile_tile_sections", "about_app_sections", "timeline_nav_app_sections"),
    )
    sections_by_id: dict[str, AboutSection] = {}

    for container in find_nodes(objs, required_keys=("profile_field_sections",)):
        for sec in container.get("profile_field_sections") or []:
            if not isinstance(sec, dict):
                continue
            sec_id = _as_str(sec.get("id"))
            if not sec_id:
                logger.debug("Skipping profile_field_section without id")
                continue
            fields: list[dict[str, str | None]] = []
            values: list[str] = []

            field_nodes = (sec.get("profile_fields") or {}).get("nodes") or []
            for fnode in field_nodes:
                if not isinstance(fnode, dict):
                    continue
                val = _extract_text(fnode.get("title"))
                ftype = _as_str(fnode.get("field_type"))
                link_url = _as_str(fnode.get("link_url"))
                list_items: list[str] = []
                for grp in fnode.get("list_item_groups") or []:
                    if not isinstance(grp, dict):
                        continue
                    for li in grp.get("list_items") or []:
                        if not isinstance(li, dict):
                            continue
                        li_txt = _extract_text(li.get("text"))
                        if li_txt:
                            list_items.append(li_txt)
                field_entry: dict[str, str | None] = {
                    "id": _as_str(fnode.get("id")),
                    "field_type": ftype,
                    "value": val,
                    "link_url": link_url,
                    "detail": "; ".join(list_items) if list_items else None,
                }
                fields.append(field_entry)
                if val:
                    values.append(val)
                for item in list_items:
                    if item not in values:
                        values.append(item)

            section = AboutSection(
                id=sec_id,
                section_type=_as_str(sec.get("field_section_type")),
                title=_extract_text(sec.get("title")),
                subtitle=_extract_text(sec.get("subtitle")),
                values=values,
                fields=fields,
            )
            sections_by_id[sec_id] = section

    for tile in find_nodes(objs, typename="ProfileTileSection"):
        tile_id = _as_str(tile.get("id"))
        if not tile_id:
            continue
        tile_type = _as_str(tile.get("profile_tile_section_type"))
        if tile_type == "PHOTOS":
            continue
        values = []
        fields = []
        views = (tile.get("profile_tile_views") or {}).get("nodes") or []
        for view_wrap in views:
            if not isinstance(view_wrap, dict):
                continue
            renderer = view_wrap.get("view_style_renderer") or {}
            items = ((renderer.get("view") or {}).get("profile_tile_items") or {}).get("nodes") or []
            for item in items:
                if not isinstance(item, dict):
                    continue
                target = item
                dtir = item.get("directory_tile_item_renderer")
                if isinstance(dtir, dict) and isinstance(dtir.get("tile_item"), dict):
                    target = dtir["tile_item"]

                node_obj = target.get("node") if isinstance(target.get("node"), dict) else {}
                item_title = target.get("item_title") if isinstance(target.get("item_title"), dict) else {}
                item_subtitle = target.get("item_subtitle") if isinstance(target.get("item_subtitle"), dict) else {}
                title_inner = item_title.get("text") if isinstance(item_title.get("text"), dict) else item_title

                item_text = (
                    _extract_text(title_inner)
                    or _extract_text(target.get("text"))
                    or _extract_text(target.get("title"))
                    or _extract_text(node_obj.get("name"))
                )
                item_url = _as_str(target.get("url") or target.get("link_url") or node_obj.get("url"))
                if not item_url and isinstance(title_inner, dict):
                    for rng in title_inner.get("ranges") or []:
                        if isinstance(rng, dict) and isinstance(rng.get("entity"), dict):
                            item_url = _as_str(rng["entity"].get("url"))
                            if item_url:
                                break
                detail = _extract_text(
                    item_subtitle.get("text") if isinstance(item_subtitle.get("text"), dict) else item_subtitle
                ) or _extract_text(target.get("subtitle"))
                if item_text:
                    values.append(item_text)
                if item_text or item_url:
                    fields.append(
                        {
                            "id": _as_str(target.get("id") or node_obj.get("id")),
                            "field_type": tile_type,
                            "value": item_text,
                            "link_url": item_url,
                            "detail": detail,
                        }
                    )

        sections_by_id[tile_id] = AboutSection(
            id=tile_id,
            section_type=tile_type,
            title=_extract_text(tile.get("title")),
            subtitle=_extract_text(tile.get("subtitle")),
            url=_as_str(tile.get("url")),
            values=values,
            fields=fields,
        )

    if not sections_by_id:
        write_zero_item_diagnostic("parse_about", objs, diagnostics_dir=diagnostics_dir)

    return list(sections_by_id.values()), page_info


def extract_about_tab_urls(payload: PayloadInput) -> list[str]:
    """Extract sub-tab About directory URLs from about_app_sections.all_collections."""
    objs = _ensure_objects(payload)
    urls: list[str] = []
    seen: set[str] = set()
    for node in find_nodes(objs, required_keys=("all_collections",)):
        ac = node.get("all_collections")
        if not isinstance(ac, dict):
            continue
        for entry in ac.get("nodes") or []:
            if not isinstance(entry, dict):
                continue
            raw_url = _as_str(entry.get("url"))
            if raw_url and "facebook.com/" in raw_url and raw_url not in seen:
                seen.add(raw_url)
                urls.append(raw_url)
    return urls


def parse_posts_page(
    payload: PayloadInput,
    *,
    diagnostics_dir: Path | None = DEFAULT_DIAGNOSTICS_DIR,
) -> tuple[list[Post], PageInfo]:
    """Parse timeline feed and refetch payloads into (list[Post], PageInfo)."""
    objs = _ensure_objects(payload)
    page_info = extract_page_info(objs, prefer_keys=("timeline_list_feed_units",))
    deferred_by_edge = _group_deferred_by_edge(objs)
    posts_by_id: dict[str, Post] = {}

    story_sources: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    seen_story_obj_ids: set[int] = set()

    for feed in find_nodes(objs, required_keys=("timeline_list_feed_units",)):
        units = feed.get("timeline_list_feed_units")
        if not isinstance(units, dict):
            continue
        for edge_idx, edge in enumerate(units.get("edges") or []):
            if not isinstance(edge, dict):
                continue
            node = edge.get("node")
            if isinstance(node, dict) and node.get("__typename") == "Story":
                seen_story_obj_ids.add(id(node))
                story_sources.append((node, deferred_by_edge.get(edge_idx, [])))

    for obj in objs:
        data = obj.get("data")
        if isinstance(data, dict) and isinstance(data.get("node"), dict):
            node = data["node"]
            if node.get("__typename") == "Story" and id(node) not in seen_story_obj_ids:
                seen_story_obj_ids.add(id(node))
                edge_idx = _edge_index_from_path(obj.get("path"))
                extra = deferred_by_edge.get(edge_idx, []) if edge_idx is not None else []
                story_sources.append((node, extra))

    for story in find_nodes(objs, typename="Story"):
        if id(story) in seen_story_obj_ids:
            continue
        if story.get("post_id") and (story.get("creation_time") or story.get("permalink_url")):
            seen_story_obj_ids.add(id(story))
            story_sources.append((story, []))

    for story_node, extra_chunks in story_sources:
        post = _extract_post(story_node, extra_chunks)
        if post is None:
            continue
        existing = posts_by_id.get(post.id)
        if existing is None:
            posts_by_id[post.id] = post
        else:
            posts_by_id[post.id] = _merge_posts(existing, post)

    if not posts_by_id:
        write_zero_item_diagnostic("parse_posts_page", objs, diagnostics_dir=diagnostics_dir)

    return list(posts_by_id.values()), page_info


def _extract_post(story: dict[str, Any], extra_chunks: list[dict[str, Any]]) -> Post | None:
    """Build a Post from a Story node and any correlated deferred chunks."""
    if story.get("sponsored_data") is not None:
        logger.debug("Skipping sponsored Story node %s", story.get("post_id") or story.get("id"))
        return None
    roots: list[Any] = [story, *extra_chunks]
    raw_id = _as_str(story.get("post_id"))
    if not raw_id:
        for candidate in iter_dicts(roots):
            raw_id = _as_str(candidate.get("post_id"))
            if raw_id:
                break
    if not raw_id:
        raw_id = _as_str(story.get("id"))
    if not raw_id:
        logger.debug("Skipping Story node with missing post_id/id")
        return None

    node_id = _as_str(story.get("id"))
    permalink = _as_str(story.get("permalink_url") or story.get("url"))
    created_at = to_utc_datetime(story.get("creation_time"))

    text = _extract_story_message(roots)
    owner_id, owner_name = _extract_story_owner(story, roots)
    image_urls, video_urls, media_assets = _extract_story_media(roots)
    reactions, breakdown, comments, shares = _extract_story_counts(roots)
    shared_post = _extract_shared_post(roots)

    return Post(
        id=raw_id,
        node_id=node_id if node_id != raw_id else None,
        owner_id=owner_id,
        owner_name=owner_name,
        permalink=permalink,
        text=text,
        created_at=created_at,
        image_urls=image_urls,
        video_urls=video_urls,
        media=media_assets,
        reaction_count=reactions,
        reaction_breakdown=breakdown,
        comment_count=comments,
        share_count=shares,
        shared_post=shared_post,
    )


def _extract_story_message(roots: list[Any]) -> str | None:
    for node in iter_dicts(roots, exclude_keys=frozenset({"attached_story"})):
        msg = node.get("message")
        txt = _extract_text(msg)
        if txt:
            return txt
    return None


def _extract_story_owner(story: dict[str, Any], roots: list[Any]) -> tuple[str | None, str | None]:
    oid, oname, _ = _extract_story_owner_full(story, roots)
    return oid, oname


def _extract_story_owner_full(
    story: dict[str, Any],
    roots: list[Any],
) -> tuple[str | None, str | None, str | None]:
    """Extract (owner_id, owner_name, owner_url) from actors/owner/owning_profile."""
    owner_id: str | None = None
    owner_name: str | None = None
    owner_url: str | None = None

    for source in [story, *roots]:
        for node in iter_dicts(source, exclude_keys=frozenset({"attached_story"})):
            actors = node.get("actors")
            if isinstance(actors, list) and actors and isinstance(actors[0], dict):
                a0 = actors[0]
                owner_id = owner_id or _as_str(a0.get("id"))
                owner_name = owner_name or _as_str(a0.get("name"))
                owner_url = owner_url or _as_str(a0.get("url") or a0.get("profile_url"))
            owner_obj = node.get("owner")
            if isinstance(owner_obj, dict):
                owner_id = owner_id or _as_str(owner_obj.get("id"))
                owner_name = owner_name or _as_str(owner_obj.get("name"))
                owner_url = owner_url or _as_str(owner_obj.get("url") or owner_obj.get("profile_url"))
            fb = node.get("feedback")
            if isinstance(fb, dict) and isinstance(fb.get("owning_profile"), dict):
                op = fb["owning_profile"]
                owner_id = owner_id or _as_str(op.get("id"))
                owner_name = owner_name or _as_str(op.get("name"))
                owner_url = owner_url or _as_str(op.get("url"))
            if owner_id and owner_name and owner_url:
                return owner_id, owner_name, owner_url

    return owner_id, owner_name, owner_url


def _extract_shared_post(roots: list[Any]) -> SharedPost | None:
    """Extract reshared post metadata from attached_story subtrees."""
    attached_roots: list[dict[str, Any]] = []
    for node in iter_dicts(roots):
        att = node.get("attached_story")
        if isinstance(att, dict) and att:
            attached_roots.append(att)
    if not attached_roots:
        return None

    shared_id: str | None = None
    fallback_id: str | None = None
    author_name: str | None = None
    text: str | None = None
    permalink: str | None = None
    fallback_url: str | None = None

    for sub in iter_dicts(attached_roots):
        if shared_id is None and sub.get("post_id"):
            shared_id = _as_str(sub.get("post_id"))
        if fallback_id is None and sub.get("id"):
            fallback_id = _as_str(sub.get("id"))
        if author_name is None:
            actors = sub.get("actors")
            if isinstance(actors, list) and actors and isinstance(actors[0], dict):
                author_name = _as_str(actors[0].get("name"))
        if text is None:
            txt = _extract_text(sub.get("message"))
            if txt:
                text = txt
        for url_key in ("permalink_url", "wwwURL", "url"):
            candidate_url = _as_str(sub.get(url_key))
            if not candidate_url:
                continue
            if url_key in ("permalink_url", "wwwURL") or any(
                seg in candidate_url for seg in ("/posts/", "/reel/", "/videos/", "/photo", "pfbid")
            ):
                if permalink is None:
                    permalink = candidate_url
            elif fallback_url is None:
                fallback_url = candidate_url

    resolved_id = shared_id or fallback_id
    resolved_url = permalink or fallback_url
    if not resolved_id and not (author_name or text or resolved_url):
        return None
    return SharedPost(
        id=resolved_id or (resolved_url or "unknown"),
        author_name=author_name,
        text=text,
        url=resolved_url,
    )


def _extract_story_media(roots: list[Any]) -> tuple[list[str], list[str], list[MediaAsset]]:
    image_urls: list[str] = []
    video_urls: list[str] = []
    media_assets: list[MediaAsset] = []
    seen_asset_keys: set[tuple[str, str]] = set()

    for node in iter_dicts(roots):
        typename = node.get("__typename")
        if typename == "Photo":
            img_info = node.get("photo_image") or node.get("viewer_image") or node.get("image")
            uri = _extract_uri(img_info)
            if uri:
                if uri not in image_urls:
                    image_urls.append(uri)
                asset_id = _as_str(node.get("id")) or uri
                if ("image", asset_id) not in seen_asset_keys:
                    seen_asset_keys.add(("image", asset_id))
                    dims = img_info if isinstance(img_info, dict) else {}
                    media_assets.append(
                        MediaAsset(
                            id=asset_id,
                            media_type="image",
                            url=uri,
                            width=_as_int(dims.get("width")),
                            height=_as_int(dims.get("height")),
                            accessibility_caption=_as_str(node.get("accessibility_caption")),
                        )
                    )
        elif typename == "Video":
            prog_urls, _ = _extract_ranked_progressive_urls(node)
            for purl in prog_urls:
                if purl not in video_urls:
                    video_urls.append(purl)
            primary = prog_urls[0] if prog_urls else None
            if primary or node.get("id"):
                asset_id = _as_str(node.get("id")) or (primary or "")
                if asset_id and ("video", asset_id) not in seen_asset_keys:
                    seen_asset_keys.add(("video", asset_id))
                    media_assets.append(
                        MediaAsset(
                            id=asset_id,
                            media_type="video",
                            url=primary,
                            width=_as_int(node.get("width")),
                            height=_as_int(node.get("height")),
                            duration_ms=_as_int(node.get("playable_duration_in_ms")),
                        )
                    )
    return image_urls, video_urls, media_assets


def _detect_dash_info(roots: Sequence[Any]) -> tuple[bool, str | None, str | None]:
    """Detect DASH-only manifests and extract separate video/audio track URLs when present."""
    has_dash = False
    dash_video: str | None = None
    dash_audio: str | None = None
    for sub in iter_dicts(roots):
        if any(k in sub for k in ("dash_manifest", "dash_manifest_xml_string", "dash_manifests")) and (
            sub.get("dash_manifest") or sub.get("dash_manifest_xml_string") or sub.get("dash_manifests")
        ):
            has_dash = True
        if dash_video is None and sub.get("dash_video_url"):
            dash_video = _as_str(sub.get("dash_video_url"))
            has_dash = True
        if dash_audio is None and sub.get("dash_audio_url"):
            dash_audio = _as_str(sub.get("dash_audio_url"))
            has_dash = True
    return has_dash, dash_video, dash_audio


def _extract_ranked_progressive_urls(video_node: dict[str, Any]) -> tuple[list[str], str | None]:
    """Extract progressive_urls ranked highest quality first (HD > SD > unlabelled)."""
    candidates: list[tuple[int, int, str | None, str]] = []
    seq = 0
    for sub in iter_dicts(video_node):
        prog_list = sub.get("progressive_urls")
        if isinstance(prog_list, list):
            for entry in prog_list:
                if not isinstance(entry, dict):
                    continue
                url = _as_str(entry.get("progressive_url"))
                if not url:
                    continue
                meta = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
                raw_q = _as_str(meta.get("quality"))
                q_norm = raw_q.upper() if raw_q else None
                rank = _QUALITY_RANK.get(q_norm or "", 2 if q_norm else 0)
                candidates.append((rank, -seq, q_norm, url))
                seq += 1
        single = _as_str(sub.get("progressive_url"))
        if single:
            candidates.append((0, -seq, None, single))
            seq += 1

    if not candidates:
        return [], None

    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    ordered_urls: list[str] = []
    best_quality: str | None = None
    for _, _, q_label, url in candidates:
        if url not in ordered_urls:
            ordered_urls.append(url)
            if best_quality is None and q_label is not None:
                best_quality = q_label
    return ordered_urls, best_quality


def _extract_story_counts(roots: list[Any]) -> tuple[int | None, dict[str, int], int | None, int | None]:
    reactions: int | None = None
    breakdown: dict[str, int] = {}
    comments: int | None = None
    shares: int | None = None

    for node in iter_dicts(roots, exclude_keys=frozenset({"attached_story"})):
        if reactions is None:
            rc = node.get("reaction_count")
            if isinstance(rc, dict) and "count" in rc:
                reactions = _as_int(rc.get("count"))
            elif isinstance(rc, (int, float)):
                reactions = _as_int(rc)
        if not breakdown:
            tr = node.get("top_reactions")
            if isinstance(tr, dict):
                for edge in tr.get("edges") or []:
                    if not isinstance(edge, dict):
                        continue
                    r_node = edge.get("node") if isinstance(edge.get("node"), dict) else {}
                    r_name = _as_str(r_node.get("localized_name"))
                    r_count = _as_int(edge.get("reaction_count"))
                    if r_count is None:
                        r_count = parse_compact_count(edge.get("i18n_reaction_count"))
                    if r_name and r_count is not None:
                        breakdown[r_name] = r_count
        if comments is None:
            cri = node.get("comment_rendering_instance")
            if isinstance(cri, dict) and isinstance(cri.get("comments"), dict):
                comments = _as_int(cri["comments"].get("total_count"))
            elif "total_comment_count" in node:
                comments = _as_int(node.get("total_comment_count"))
        if shares is None:
            sc = node.get("share_count")
            if isinstance(sc, dict) and "count" in sc:
                shares = _as_int(sc.get("count"))
            elif isinstance(sc, (int, float)):
                shares = _as_int(sc)

    return reactions, breakdown, comments, shares


def parse_reels_page(
    payload: PayloadInput,
    *,
    diagnostics_dir: Path | None = DEFAULT_DIAGNOSTICS_DIR,
) -> tuple[list[Video], PageInfo]:
    """Parse Reels or Video container payloads into (list[Video], PageInfo)."""
    objs = _ensure_objects(payload)
    page_info = extract_page_info(
        objs,
        prefer_keys=("aggregated_fb_shorts", "video_feed_unit_feed", "all_videos", "videos", "pageItems"),
    )
    videos_by_id: dict[str, Video] = {}

    # 1. ProfileCometAppCollectionReelsRendererPaginationQuery & AppSectionFeed (REELS)
    shorts_deferred = _group_deferred_by_edge(objs, path_contains="aggregated_fb_shorts")
    deferred_by_id = _group_deferred_by_id(objs)
    reel_entries: list[tuple[dict[str, Any], list[dict[str, Any]], bool]] = []
    seen_nodes: set[int] = set()

    for container in find_nodes(objs, required_keys=("aggregated_fb_shorts",)):
        shorts = container.get("aggregated_fb_shorts")
        if not isinstance(shorts, dict):
            continue
        for edge_idx, edge in enumerate(shorts.get("edges") or []):
            if not isinstance(edge, dict):
                continue
            prn = edge.get("profile_reel_node")
            node = prn.get("node") if isinstance(prn, dict) else edge.get("node")
            if isinstance(node, dict):
                seen_nodes.add(id(node))
                chunks = _chunks_for_reel_node(node, shorts_deferred.get(edge_idx, []), deferred_by_id)
                reel_entries.append((node, chunks, True))

    for prn_wrap in find_nodes(objs, required_keys=("profile_reel_node",)):
        prn = prn_wrap.get("profile_reel_node")
        node = prn.get("node") if isinstance(prn, dict) else None
        if isinstance(node, dict) and id(node) not in seen_nodes:
            seen_nodes.add(id(node))
            chunks = _chunks_for_reel_node(node, [], deferred_by_id)
            reel_entries.append((node, chunks, True))

    # 2. FBUnifiedVideoRootWithEntrypointQuery: primary obj[0].data.video.creation_story
    root_creation_chunks = [
        o
        for o in objs[1:]
        if isinstance(o.get("path"), list)
        and len(o["path"]) >= 2
        and o["path"][0] == "video"
        and o["path"][1] == "creation_story"
    ]
    for obj in objs:
        data = obj.get("data")
        if isinstance(data, dict) and isinstance(data.get("video"), dict):
            cs = data["video"].get("creation_story")
            if isinstance(cs, dict) and id(cs) not in seen_nodes:
                seen_nodes.add(id(cs))
                reel_entries.append((cs, root_creation_chunks, True))

    # 3. FBUnifiedVideoContainerQuery / streamed video_feed_unit_feed edges
    feed_deferred = _group_deferred_by_edge(objs, path_contains="video_feed_unit_feed")
    for obj in objs:
        path = obj.get("path")
        data = obj.get("data")
        if (
            isinstance(path, list)
            and "video_feed_unit_feed" in path
            and len(path) >= 4
            and path[-2] == "edges"
            and isinstance(path[-1], int)
            and isinstance(data, dict)
            and isinstance(data.get("node"), dict)
        ):
            edge_idx = path[-1]
            node = data["node"]
            if id(node) not in seen_nodes:
                seen_nodes.add(id(node))
                chunks = [c for c in feed_deferred.get(edge_idx, []) if c is not obj]
                reel_entries.append((node, chunks, True))

    for container in find_nodes(objs, required_keys=("video_feed_unit_feed",)):
        feed = container.get("video_feed_unit_feed")
        if not isinstance(feed, dict):
            continue
        for edge_idx, edge in enumerate(feed.get("edges") or []):
            if not isinstance(edge, dict):
                continue
            node = edge.get("node")
            if isinstance(node, dict) and id(node) not in seen_nodes:
                seen_nodes.add(id(node))
                reel_entries.append((node, feed_deferred.get(edge_idx, []), True))

    for reel_node, extra_chunks, default_is_reel in reel_entries:
        video = _extract_reel_video(reel_node, extra_chunks, default_is_reel=default_is_reel)
        if video is None:
            continue
        existing = videos_by_id.get(video.id)
        if existing is None:
            videos_by_id[video.id] = video
        else:
            videos_by_id[video.id] = _merge_videos(existing, video)

    # 3b. Standalone late FeedbackBar chunks (feedback arriving in a separate GraphQL response)
    if not videos_by_id:
        for obj in objs:
            data = obj.get("data") if isinstance(obj.get("data"), dict) else obj
            if not isinstance(data, dict):
                continue
            has_fb_signal = any(
                k in data for k in ("feedback", "fb_reel_react_button")
            ) or "FeedbackBar" in str(obj.get("label") or "")
            if not has_fb_signal:
                continue
            vid = _as_str((data.get("video") or {}).get("id")) if isinstance(data.get("video"), dict) else None
            post_id = _as_str(data.get("post_id"))
            target_id = vid or post_id
            if not target_id:
                continue
            fb_video = _extract_reel_video(data, [], default_is_reel=True)
            if fb_video is not None and any(
                c is not None for c in (fb_video.reaction_count, fb_video.comment_count, fb_video.share_count)
            ):
                existing = videos_by_id.get(fb_video.id)
                videos_by_id[fb_video.id] = fb_video if existing is None else _merge_videos(existing, fb_video)

    # 4. Fallback for generic standalone Video nodes
    if not videos_by_id:
        for vnode in find_nodes(objs, typename="Video"):
            vid = _as_str(vnode.get("id"))
            if not vid:
                continue
            prog_urls, best_q = _extract_ranked_progressive_urls(vnode)
            permalink = _as_str(vnode.get("permalink_url") or vnode.get("shareable_url"))
            is_reel = bool(permalink and "/reel/" in permalink)
            thumb = _extract_uri((vnode.get("preferred_thumbnail") or {}).get("image")) or _extract_uri(
                vnode.get("thumbnailImage")
            ) or _as_str(vnode.get("first_frame_thumbnail"))
            owner = vnode.get("owner") if isinstance(vnode.get("owner"), dict) else {}
            view_text = _as_str(vnode.get("play_count_reduced"))
            view_count = _as_int(vnode.get("play_count") or vnode.get("video_view_count")) or parse_compact_count(
                view_text
            )
            has_dash, dash_v, dash_a = _detect_dash_info([vnode])
            media_missing_reason: str | None = "dash_only" if (not prog_urls and has_dash) else None
            candidate = Video(
                id=vid,
                is_reel=is_reel,
                title=_extract_text(vnode.get("name")) or _extract_text(vnode.get("title")),
                owner_id=_as_str(owner.get("id")),
                owner_name=_as_str(owner.get("name")),
                owner_url=_as_str(owner.get("url")),
                permalink=permalink,
                created_at=to_utc_datetime(vnode.get("created_time")),
                progressive_url=prog_urls[0] if prog_urls else None,
                progressive_quality=best_q,
                progressive_urls=prog_urls,
                quality_chosen=best_q,
                media_missing_reason=media_missing_reason,
                dash_video_url=dash_v,
                dash_audio_url=dash_a,
                thumbnail_url=thumb,
                duration_ms=_as_int(vnode.get("playable_duration_in_ms")),
                duration_seconds=_as_float(vnode.get("length_in_second")),
                play_count_raw=view_text,
                play_count_approx=view_count,
                view_count=view_count,
                view_count_text=view_text,
                counts_missing_reason="not_in_response",
            )
            existing = videos_by_id.get(vid)
            videos_by_id[vid] = candidate if existing is None else _merge_videos(existing, candidate)

    if not videos_by_id:
        write_zero_item_diagnostic("parse_reels_page", objs, diagnostics_dir=diagnostics_dir)

    return list(videos_by_id.values()), page_info


def _extract_reel_video(
    reel_node: dict[str, Any],
    extra_chunks: list[dict[str, Any]],
    *,
    default_is_reel: bool = True,
) -> Video | None:
    """Build a Video model from a reel/video Story node and its deferred chunks."""
    roots: list[Any] = [reel_node, *extra_chunks]
    video_nodes = find_nodes(roots, typename="Video")
    media_node = video_nodes[0] if video_nodes else {}

    vid = _as_str(media_node.get("id"))
    if not vid and isinstance(reel_node.get("video"), dict):
        vid = _as_str(reel_node["video"].get("id"))
    post_id = _as_str(reel_node.get("post_id"))
    if not post_id:
        for chunk in extra_chunks:
            data = chunk.get("data")
            if isinstance(data, dict) and data.get("post_id"):
                post_id = _as_str(data.get("post_id"))
                break
    if not vid:
        vid = post_id or _as_str(reel_node.get("id"))
    if not vid:
        logger.debug("Skipping reel node without video/post id")
        return None

    owner_id, owner_name, owner_url = _extract_story_owner_full(reel_node, roots)
    if not owner_id and isinstance(media_node.get("owner"), dict):
        owner_id = _as_str(media_node["owner"].get("id"))
    if not owner_name and isinstance(media_node.get("owner"), dict):
        owner_name = _as_str(media_node["owner"].get("name"))
    if not owner_url and isinstance(media_node.get("owner"), dict):
        owner_url = _as_str(media_node["owner"].get("url"))

    prog_urls: list[str] = []
    best_quality: str | None = None
    for vn in video_nodes:
        ranked, q_label = _extract_ranked_progressive_urls(vn)
        for u in ranked:
            if u not in prog_urls:
                prog_urls.append(u)
        if best_quality is None and q_label is not None:
            best_quality = q_label

    permalink = _as_str(media_node.get("permalink_url") or media_node.get("shareable_url"))
    if not permalink:
        for chunk in extra_chunks:
            data = chunk.get("data")
            if isinstance(data, dict) and data.get("url"):
                permalink = _as_str(data.get("url"))
                break

    thumb = (
        _extract_uri((media_node.get("preferred_thumbnail") or {}).get("image"))
        or _extract_uri(media_node.get("thumbnailImage"))
        or _as_str(media_node.get("first_frame_thumbnail"))
        or _extract_uri(media_node.get("image"))
    )

    view_text = _as_str(media_node.get("play_count_reduced"))
    view_count = _as_int(media_node.get("play_count") or media_node.get("video_view_count")) or parse_compact_count(
        view_text
    )

    reaction_count: int | None = None
    comment_count: int | None = None
    share_count: int | None = None
    share_text: str | None = None
    creation_ts = reel_node.get("creation_time") or media_node.get("created_time")

    for d in iter_dicts(roots):
        if creation_ts is None and d.get("creation_time"):
            creation_ts = d.get("creation_time")
        if reaction_count is None:
            for key in ("unified_reactors", "likers", "reaction_count"):
                val = d.get(key)
                if isinstance(val, dict) and "count" in val:
                    reaction_count = _as_int(val.get("count"))
                    break
        if comment_count is None and "total_comment_count" in d:
            comment_count = _as_int(d.get("total_comment_count"))
        if share_text is None and d.get("share_count_reduced") is not None:
            share_text = _as_str(d.get("share_count_reduced"))
            share_count = share_count if share_count is not None else parse_compact_count(share_text)
        if share_count is None and isinstance(d.get("share_count"), dict):
            share_count = _as_int(d["share_count"].get("count"))

    created_at = to_utc_datetime(creation_ts)
    text = _extract_story_message(roots)
    is_reel = default_is_reel or bool(permalink and "/reel/" in permalink)
    has_dash, dash_v, dash_a = _detect_dash_info(video_nodes or roots)
    media_missing_reason: str | None = "dash_only" if (not prog_urls and has_dash) else None
    if reaction_count is None or comment_count is None or share_count is None:
        missing_reason: str | None = "not_in_response"
    else:
        missing_reason = None

    return Video(
        id=vid,
        post_id=post_id,
        is_reel=is_reel,
        owner_id=owner_id,
        owner_name=owner_name,
        owner_url=owner_url,
        permalink=permalink,
        text=text,
        created_at=created_at,
        progressive_url=prog_urls[0] if prog_urls else None,
        progressive_quality=best_quality,
        progressive_urls=prog_urls,
        quality_chosen=best_quality,
        media_missing_reason=media_missing_reason,
        dash_video_url=dash_v,
        dash_audio_url=dash_a,
        thumbnail_url=thumb,
        duration_ms=_as_int(media_node.get("playable_duration_in_ms")),
        duration_seconds=_as_float(media_node.get("length_in_second")),
        play_count_raw=view_text,
        play_count_approx=view_count,
        view_count=view_count,
        view_count_text=view_text,
        reaction_count=reaction_count,
        comment_count=comment_count,
        share_count=share_count,
        share_count_text=share_text,
        counts_missing_reason=missing_reason,
    )


def parse_video_owner(text_or_html: PayloadInput) -> OwnerRef | None:
    """Resolve the primary video/reel author into an OwnerRef from SSR HTML or GraphQL."""
    objs = _ensure_objects(text_or_html)
    if not objs:
        return None

    # 1. Primary FBUnifiedVideoRootWithEntrypointQuery target: video.creation_story + deferred chunks
    root_targets: list[Any] = []
    for obj in objs:
        data = obj.get("data")
        if isinstance(data, dict) and isinstance(data.get("video"), dict):
            cs = data["video"].get("creation_story")
            if isinstance(cs, dict):
                root_targets.append(cs)
        path = obj.get("path")
        if isinstance(path, list) and len(path) >= 2 and path[0] == "video" and path[1] == "creation_story":
            root_targets.append(obj)

    if root_targets:
        owner = _owner_ref_from_roots(root_targets)
        if owner is not None:
            return owner

    # 2. First edge in FBUnifiedVideoContainerQuery (video_feed_unit_feed.edges[0])
    container_targets: list[Any] = []
    for obj in objs:
        path = obj.get("path")
        if isinstance(path, list) and "video_feed_unit_feed" in path and _edge_index_from_path(path) == 0:
            container_targets.append(obj)
    for container in find_nodes(objs, required_keys=("video_feed_unit_feed",)):
        edges = (container.get("video_feed_unit_feed") or {}).get("edges") or []
        if edges and isinstance(edges[0], dict):
            container_targets.append(edges[0])

    if container_targets:
        owner = _owner_ref_from_roots(container_targets)
        if owner is not None:
            return owner

    # 3. General SSR HTML or Story/Reels fallback
    return _owner_ref_from_roots(objs)


def _owner_ref_from_roots(roots: Sequence[Any]) -> OwnerRef | None:
    """Extract the most complete OwnerRef (id + name/url) across candidate nodes."""
    best: OwnerRef | None = None
    best_score = -1

    for node in iter_dicts(roots, exclude_keys=frozenset({"attached_story", "viewer"})):
        candidates: list[dict[str, Any]] = []
        actors = node.get("actors")
        if isinstance(actors, list):
            for actor in actors:
                if isinstance(actor, dict):
                    candidates.append(actor)
        for key in ("owner", "owning_profile"):
            sub = node.get(key)
            if isinstance(sub, dict):
                candidates.append(sub)

        for cand in candidates:
            oid = _as_str(cand.get("id"))
            if not oid:
                continue
            name = _as_str(cand.get("name"))
            url = _as_str(cand.get("url") or cand.get("profile_url"))
            score = 1 + (2 if name else 0) + (3 if url else 0)
            if score > best_score:
                best_score = score
                resolved_url = url or (f"https://www.facebook.com/profile.php?id={oid}" if oid.isdigit() else None)
                best = OwnerRef(id=oid, name=name, url=resolved_url)
                if best_score >= 6:
                    return best

    return best


def parse_photos_page(
    payload: PayloadInput,
    *,
    diagnostics_dir: Path | None = DEFAULT_DIAGNOSTICS_DIR,
) -> tuple[list[Photo], PageInfo]:
    """Parse Photos grid and tile payloads into (list[Photo], PageInfo)."""
    objs = _ensure_objects(payload)
    page_info = extract_page_info(objs, prefer_keys=("pageItems", "profile_tile_sections"))
    photos_by_id: dict[str, Photo] = {}

    default_owner_id: str | None = None
    for node in iter_dicts(objs):
        if node.get("__typename") in ("User", "Page") and node.get("id") and (
            "timeline_nav_app_sections" in node
            or "profile_tile_sections" in node
            or "all_collections" in node
        ):
            default_owner_id = _as_str(node.get("id"))
            break

    for wrapper in find_nodes(
        objs,
        predicate=lambda d: isinstance(d.get("node"), dict) and d["node"].get("__typename") == "Photo",
    ):
        inner = wrapper["node"]
        photo = _photo_from_nodes(inner, wrapper=wrapper, default_owner_id=default_owner_id)
        if photo is not None:
            existing = photos_by_id.get(photo.id)
            photos_by_id[photo.id] = photo if existing is None else _merge_models(existing, photo)

    for photo_node in find_nodes(objs, typename="Photo"):
        photo = _photo_from_nodes(photo_node, wrapper=None, default_owner_id=default_owner_id)
        if photo is not None and photo.id not in photos_by_id:
            photos_by_id[photo.id] = photo

    if not photos_by_id:
        write_zero_item_diagnostic("parse_photos_page", objs, diagnostics_dir=diagnostics_dir)

    return list(photos_by_id.values()), page_info


def _photo_from_nodes(
    photo_node: dict[str, Any],
    *,
    wrapper: dict[str, Any] | None,
    default_owner_id: str | None,
) -> Photo | None:
    raw_id = _as_str(photo_node.get("id"))
    if not raw_id:
        logger.debug("Skipping Photo node without id")
        return None

    viewer_img = photo_node.get("viewer_image")
    photo_img = photo_node.get("photo_image")
    thumb_img = (wrapper or {}).get("image") or photo_node.get("image")

    full_obj = viewer_img if isinstance(viewer_img, dict) else (photo_img if isinstance(photo_img, dict) else None)
    image_url = _extract_uri(full_obj) or _extract_uri(thumb_img)
    thumbnail_url = _extract_uri(thumb_img)

    if not image_url:
        logger.debug("Skipping Photo %s without image URL", raw_id)
        return None

    dims = full_obj if isinstance(full_obj, dict) else (thumb_img if isinstance(thumb_img, dict) else {})
    owner_obj = photo_node.get("owner") if isinstance(photo_node.get("owner"), dict) else {}
    permalink = _as_str((wrapper or {}).get("url") or photo_node.get("url"))
    owner_id = _as_str(owner_obj.get("id")) or default_owner_id
    if not owner_id and permalink:
        pb_match = re.search(r"[?&]set=pb\.(\d+)", permalink)
        if pb_match:
            owner_id = pb_match.group(1)

    return Photo(
        id=raw_id,
        owner_id=owner_id,
        permalink=permalink,
        image_url=image_url,
        thumbnail_url=thumbnail_url,
        width=_as_int(dims.get("width")),
        height=_as_int(dims.get("height")),
        accessibility_caption=_as_str(photo_node.get("accessibility_caption")),
        created_at=to_utc_datetime(photo_node.get("created_time")),
    )


def _merge_posts(base: Post, incoming: Post) -> Post:
    """Merge non-empty Post fields while preserving list items without duplicates."""
    merged_images = list(dict.fromkeys([*base.image_urls, *incoming.image_urls]))
    merged_videos = list(dict.fromkeys([*base.video_urls, *incoming.video_urls]))
    seen_media = {(m.media_type, m.id) for m in base.media}
    merged_media = list(base.media)
    for asset in incoming.media:
        if (asset.media_type, asset.id) not in seen_media:
            seen_media.add((asset.media_type, asset.id))
            merged_media.append(asset)
    merged = _merge_models(base, incoming)
    merged.image_urls = merged_images
    merged.video_urls = merged_videos
    merged.media = merged_media
    if base.reaction_breakdown or incoming.reaction_breakdown:
        merged.reaction_breakdown = {**incoming.reaction_breakdown, **base.reaction_breakdown}
    if base.shared_post is not None and incoming.shared_post is not None:
        merged.shared_post = _merge_models(base.shared_post, incoming.shared_post)
    return merged


def _merge_videos(base: Video, incoming: Video) -> Video:
    """Merge non-empty Video fields and clear counts_missing_reason once counts are filled."""
    merged = _merge_models(base, incoming)
    r, c, s = merged.reaction_count, merged.comment_count, merged.share_count
    if r is not None and c is not None and s is not None:
        return merged.model_copy(update={"counts_missing_reason": None})
    return merged.model_copy(update={"counts_missing_reason": "not_in_response"})


def _merge_models(base: Any, incoming: Any) -> Any:
    """Fill None/empty fields on base from incoming without discarding existing values."""
    updates: dict[str, Any] = {}
    for field_name in type(base).model_fields:
        cur = getattr(base, field_name)
        nxt = getattr(incoming, field_name)
        if cur is None and nxt is not None:
            updates[field_name] = nxt
        elif isinstance(cur, list) and not cur and isinstance(nxt, list) and nxt:
            updates[field_name] = nxt
        elif isinstance(cur, dict) and not cur and isinstance(nxt, dict) and nxt:
            updates[field_name] = nxt
    return base.model_copy(update=updates) if updates else base

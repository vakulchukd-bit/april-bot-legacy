# =====================================================
# APRIL C_WEB_ROOM
# Canonical public-web search contract and source normalizer.
# The hosted OpenAI Responses API performs the actual search; this room owns
# the request contract, routing metadata, and verified-source handoff.
# =====================================================

from __future__ import annotations

import ipaddress
import re
from typing import Any, Dict
from urllib.parse import urlsplit

from blocks.C_ARTIFACT_CONTRACT import create_artifact


WEB_ROOM_VERSION = "2.2"
WEB_SEARCH_INCLUDE = ["web_search_call.action.sources"]
WEB_SEARCH_IMAGE_INCLUDE = ["web_search_call.results"]


def _value(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else (str(value).strip() if value is not None else "")


def is_valid_source_url(value: Any) -> bool:
    """Accept only well-formed absolute public HTTP(S) source URLs."""
    candidate = _text(value)
    if not candidate or len(candidate) > 4096 or any(ch.isspace() or ord(ch) < 32 for ch in candidate):
        return False
    try:
        parsed = urlsplit(candidate)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            return False
        if parsed.username is not None or parsed.password is not None:
            return False
        host = (parsed.hostname or "").rstrip(".").lower()
        if not host or host in {"localhost", "localhost.localdomain"} or host.endswith((".local", ".internal", ".test", ".invalid")):
            return False
        _ = parsed.port  # Raises for malformed/out-of-range ports.
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            ascii_host = host.encode("idna").decode("ascii")
            labels = ascii_host.split(".")
            if len(labels) < 2 or any(
                not label
                or len(label) > 63
                or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?", label)
                for label in labels
            ):
                return False
        else:
            if not address.is_global:
                return False
        return True
    except (TypeError, ValueError, UnicodeError):
        return False


def normalize_sources(items: Any, limit: int = 12) -> list[dict[str, str]]:
    """Normalize source objects from OpenAI without manufacturing URLs."""
    if not isinstance(items, (list, tuple)):
        return []
    normalized: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in items:
        url = _text(_value(item, "url") or _value(item, "uri") or _value(item, "href"))
        url = url.rstrip(".,;:!?)]}")
        if not is_valid_source_url(url):
            continue
        parsed = urlsplit(url)
        identity = f"{parsed.scheme.lower()}://{(parsed.hostname or '').lower()}:{parsed.port or ''}{parsed.path or '/'}?{parsed.query}#{parsed.fragment}"
        if identity in seen:
            continue
        seen.add(identity)
        normalized.append({
            "url": url,
            "href": url,
            "title": _text(_value(item, "title") or _value(item, "name"))[:240] or url,
            "snippet": _text(_value(item, "snippet") or _value(item, "description"))[:500],
        })
        if len(normalized) >= max(1, min(50, int(limit or 12))):
            break
    return normalized


def extract_web_search_sources(response_or_payload: Any) -> tuple[list[dict[str, str]], bool]:
    """Extract only URLs returned in web_search_call sources or URL citations."""
    payload = response_or_payload
    if not isinstance(payload, dict):
        raw_payload = getattr(response_or_payload, "_payload", None)
        if isinstance(raw_payload, dict):
            payload = raw_payload
        else:
            payload = {"output": _value(response_or_payload, "output", [])}
    output = payload.get("output") if isinstance(payload.get("output"), list) else []
    collected: list[dict[str, str]] = []
    performed = False
    for output_item in output:
        if not isinstance(output_item, dict):
            continue
        if output_item.get("type") == "web_search_call":
            performed = True
            action = output_item.get("action") if isinstance(output_item.get("action"), dict) else {}
            sources = action.get("sources") if isinstance(action.get("sources"), list) else []
            collected.extend(sources)
        content = output_item.get("content") if isinstance(output_item.get("content"), list) else []
        for part in content:
            if not isinstance(part, dict):
                continue
            annotations = part.get("annotations") if isinstance(part.get("annotations"), list) else []
            for annotation in annotations:
                if isinstance(annotation, dict) and (
                    annotation.get("type") in {"url_citation", "web_search_result"} or annotation.get("url")
                ):
                    collected.append(annotation)
    return normalize_sources(collected), performed


def normalize_image_results(items: Any, limit: int = 8) -> list[dict[str, str]]:
    """Keep only exact public image/source URLs returned by OpenAI web search."""
    if not isinstance(items, (list, tuple)):
        return []
    normalized: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in items:
        image_url = _text(_value(item, "image_url") or _value(item, "url") or _value(item, "image"))
        source_url = _text(_value(item, "source_website_url") or _value(item, "source_url") or _value(item, "page_url"))
        thumbnail_url = _text(_value(item, "thumbnail_url"))
        if not is_valid_source_url(image_url) or not is_valid_source_url(source_url):
            continue
        identity = image_url.casefold()
        if identity in seen:
            continue
        seen.add(identity)
        caption = _text(_value(item, "caption") or _value(item, "title") or _value(item, "description"))[:300]
        entry = {
            "image_url": image_url,
            "src": image_url,
            "url": image_url,
            "source_website_url": source_url,
            "source_url": source_url,
            "caption": caption,
            "alt": caption or "Web image result",
        }
        if is_valid_source_url(thumbnail_url):
            entry["thumbnail_url"] = thumbnail_url
        normalized.append(entry)
        if len(normalized) >= max(1, min(20, int(limit or 8))):
            break
    return normalized


def extract_web_search_image_results(response_or_payload: Any, limit: int = 8) -> tuple[list[dict[str, str]], bool]:
    """Extract structured image_result objects from Responses web_search_call.results."""
    payload = response_or_payload
    if not isinstance(payload, dict):
        raw_payload = getattr(response_or_payload, "_payload", None)
        if isinstance(raw_payload, dict):
            payload = raw_payload
        else:
            model_dump = getattr(response_or_payload, "model_dump", None)
            if callable(model_dump):
                try:
                    dumped = model_dump()
                except Exception:
                    dumped = None
                payload = dumped if isinstance(dumped, dict) else {"output": _value(response_or_payload, "output", [])}
            else:
                payload = {"output": _value(response_or_payload, "output", [])}
    output = payload.get("output") if isinstance(payload.get("output"), list) else []
    collected: list[Any] = []
    performed = False
    for output_item in output:
        if _text(_value(output_item, "type")) != "web_search_call":
            continue
        performed = True
        results = _value(output_item, "results", [])
        if isinstance(results, list):
            collected.extend(
                item for item in results
                if _text(_value(item, "type")) == "image_result"
            )
    return normalize_image_results(collected, limit=limit), performed


class WebRoom:
    name = "web"
    room_type = "service"
    ROOM_ID = "WEB_ROOM"
    REGISTRY_KEY = "C_WEB_ROOM"
    ARTIFACT_TYPE = "link"

    quality_score = 1.0
    confidence_score = 1.0
    completeness_score = 1.0

    def selection_record(self) -> dict[str, Any]:
        return {
            "room": self.ROOM_ID,
            "room_id": self.ROOM_ID,
            "registry_key": self.REGISTRY_KEY,
            "module": "blocks.C_WEB_ROOM",
            "capabilities": ["web", "links", "retrieval", "verification", "sources"],
            "artifact_type": "link",
            "room_type": "service",
            "is_engine": False,
        }

    def prepare_search(self, query: Any, context: Any = "", display_language: Any = "", include_images: bool = False) -> dict[str, Any]:
        clean_query = _text(query)[:700]
        if not clean_query:
            return {"required": False, "room": self.REGISTRY_KEY, "query": ""}
        return {
            "required": True,
            "room": self.REGISTRY_KEY,
            "provider": "openai_responses_api",
            "tool": "web_search",
            "tool_choice": "required",
            "query": clean_query,
            "context": _text(context)[:900],
            "display_language": _text(display_language)[:24],
            "include_images": bool(include_images),
            "include": list(WEB_SEARCH_INCLUDE) + (list(WEB_SEARCH_IMAGE_INCLUDE) if include_images else []),
            "source_policy": "Only expose exact public URLs returned by web_search_call sources or URL citation annotations.",
        }

    def openai_options(self, contract: dict[str, Any], search_context_size: str = "medium") -> dict[str, Any]:
        if not isinstance(contract, dict) or not contract.get("required") or not _text(contract.get("query")):
            return {}
        size = search_context_size if search_context_size in {"low", "medium", "high"} else "medium"
        include_images = bool(contract.get("include_images"))
        tool: dict[str, Any] = {
            "type": "web_search",
            "external_web_access": True,
            "search_context_size": size,
        }
        include = list(WEB_SEARCH_INCLUDE)
        if include_images:
            # The Responses API returns image_result entries separately from the
            # assistant message. Keep the image search opt-in so ordinary lookups
            # and Free calls retain their existing text-only cost/behavior.
            tool["search_content_types"] = ["text", "image"]
            tool["image_settings"] = {"max_results": 6, "caption": True}
            include.extend(WEB_SEARCH_IMAGE_INCLUDE)
        return {"tools": [tool], "tool_choice": "required", "include": list(dict.fromkeys(include))}

    async def handle(self, user_id, text, context, run):
        """Prepare the canonical OpenAI web-search handoff; never fake a search result."""
        context_data = context if isinstance(context, dict) else {}
        contract = self.prepare_search(
            text,
            context=context_data.get("search_context") or context_data.get("context") or "",
            display_language=context_data.get("display_language") or "",
        )
        if not contract.get("required"):
            return {"type": "web_search_request", "status": "not_required", "source_room": self.REGISTRY_KEY, "data": contract}
        return {"type": "web_search_request", "status": "prepared_for_openai", "source_room": self.REGISTRY_KEY, "data": contract}

    def process(self, task: Dict[str, Any]):
        task_data = task if isinstance(task, dict) else {}
        query = _text(task_data.get("query"))[:700]
        sources = normalize_sources(task_data.get("sources") or [])
        artifact = create_artifact(
            artifact_type=self.ARTIFACT_TYPE,
            room_source=self.REGISTRY_KEY,
            data={
                "domain": "web",
                "query": query,
                "sources": sources,
                "source_count": len(sources),
                "analysis": task_data.get("analysis") if isinstance(task_data.get("analysis"), dict) else {},
                "capabilities": ["search", "verification", "sources", "fact_check", "current_events", "web_navigation"],
            },
        )
        # A link artifact is complete only when OpenAI returned verifiable sources.
        artifact.quality.validation_passed = bool(sources)
        artifact.quality.quality_score = 1.0 if sources else 0.0
        artifact.quality.confidence_score = 1.0 if sources else 0.0
        artifact.quality.completeness_score = 1.0 if sources else 0.0
        return artifact


ROOM = WebRoom()


def prepare_search_contract(query: Any, context: Any = "", display_language: Any = "", include_images: bool = False) -> dict[str, Any]:
    return ROOM.prepare_search(query, context, display_language, include_images=include_images)


def openai_web_search_options(contract: dict[str, Any], search_context_size: str = "medium") -> dict[str, Any]:
    return ROOM.openai_options(contract, search_context_size)


def collect_web_search_sources(response_or_payload: Any) -> tuple[list[dict[str, str]], bool]:
    return extract_web_search_sources(response_or_payload)



def collect_web_search_image_results(response_or_payload: Any, limit: int = 8) -> tuple[list[dict[str, str]], bool]:
    return extract_web_search_image_results(response_or_payload, limit=limit)

# =====================================================
# APRIL C_LINK_ROOM
# =====================================================

from typing import Dict, Any
from urllib.parse import urlsplit
import re

from blocks.C_ARTIFACT_CONTRACT import create_artifact


class LinkRoom:

    name = "link"

    room_type = "visual"

    ROOM_ID = "LINK_ROOM"

    ARTIFACT_TYPE = "link"

    quality_score = 1.0
    confidence_score = 1.0
    completeness_score = 1.0

    # =================================================
    # ROOM EXECUTION
    # =================================================

    async def handle(
        self,
        user_id,
        text,
        context,
        run
    ):

        print("LINK ROOM HANDLE START")

        payload = context.get("link_payload") or context.get("payload") or {}
        url = (
            payload.get("url")
            or payload.get("href")
            or payload.get("uri")
            if isinstance(payload, dict) else str(payload or text)
        )
        title = payload.get("title", "") if isinstance(payload, dict) else ""
        description = payload.get("description", "") if isinstance(payload, dict) else ""
        links = payload.get("links") if isinstance(payload, dict) else None

        artifact = self.process({
            "url": str(url or ""),
            "title": str(title or url or ""),
            "description": str(description or ""),
            "links": links if isinstance(links, list) else [],
            "goal": context.get("goal"),
            "purpose": context.get("purpose"),
        })

        return artifact

    # =================================================
    # WORK ORDER
    # =================================================

    def build_work_order(
        self,
        task: Dict[str, Any]
    ) -> Dict[str, Any]:

        links = task.get("links") if isinstance(task.get("links"), list) else []
        links = [
            dict(item) for item in links
            if isinstance(item, dict) and self.validate_url(item.get("url") or item.get("href"))
        ]
        if not links and self.validate_url(task.get("url")):
            links = [{"url": task.get("url"), "title": task.get("title", ""), "description": task.get("description", "")}]

        return {

            "goal":
                task.get("goal"),

            "purpose":
                task.get("purpose"),

            "url":
                task.get("url", ""),

            "title":
                task.get("title", ""),

            "description":
                task.get("description", ""),

            "links":
                links,
        }

    # =================================================
    # VALIDATION
    # =================================================

    def validate_url(
        self,
        url: str
    ) -> bool:

        candidate = str(url or "").strip().rstrip(".,;:!?)]")
        if not candidate or any(ch.isspace() for ch in candidate):
            return False
        try:
            parsed = urlsplit(candidate)
            if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
                return False
            if parsed.username is not None or parsed.password is not None:
                return False
            host = (parsed.hostname or "").strip().lower()
            if not host or host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
                return False
            _ = parsed.port
            try:
                import ipaddress
                address = ipaddress.ip_address(host)
                return bool(address.is_global)
            except ValueError:
                try:
                    ascii_host = host.encode("idna").decode("ascii")
                except UnicodeError:
                    return False
                labels = ascii_host.split(".")
                if len(labels) < 2 or any(
                    not label or len(label) > 63
                    or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label)
                    for label in labels
                ):
                    return False
                return len(labels[-1]) >= 2
        except (TypeError, ValueError):
            return False

    # =================================================
    # PREVIEW ENGINE
    # =================================================

    def build_preview(
        self,
        url: str
    ) -> Dict:

        return {
            "url": url,
            "preview_ready": self.validate_url(url),
        }

    # =================================================
    # QUALITY ENGINE
    # =================================================

    def calculate_quality(
        self,
        url: str
    ) -> float:

        return 1.0 if self.validate_url(url) else 0.0

    # =================================================
    # ARTIFACT BUILDER
    # =================================================

    def build_artifact(
        self,
        title: str,
        url: str,
        description: str,
        links: list | None = None,
    ):

        artifact = create_artifact(

            artifact_type=
                self.ARTIFACT_TYPE,

            room_source=
                self.ROOM_ID,

            data={

                "title":
                    title,

                "url":
                    url,

                "description": description,

                "links": links or [{"url": url, "title": title, "description": description}],

                "markdown": "\n".join(
                    f"- [{item.get('title') or item.get('url')}]({item.get('url')})"
                    for item in (links or [{"url": url, "title": title, "description": description}])
                    if isinstance(item, dict) and self.validate_url(item.get("url") or item.get("href"))
                ),

                "preview":
                    self.build_preview(
                        url
                    )
            }
        )

        valid = self.validate_url(url)
        artifact.quality.validation_passed = valid
        artifact.quality.quality_score = 1.0 if valid else 0.0
        artifact.quality.confidence_score = 1.0 if valid else 0.0
        artifact.quality.completeness_score = 1.0 if valid else 0.0

        return artifact

    # =================================================
    # MAIN PROCESS
    # =================================================

    def process(
        self,
        task: Dict[str, Any]
    ):

        work_order = self.build_work_order(
            task
        )

        url = work_order.get(
            "url",
            ""
        )

        if not self.validate_url(
            url
        ):

            return None

        return self.build_artifact(

            work_order.get(
                "title",
                ""
            ),

            url,

            work_order.get("description", ""),
            links=work_order.get("links") or [],
        )


ROOM = LinkRoom()
